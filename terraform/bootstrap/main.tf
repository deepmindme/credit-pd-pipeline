locals {
  name_prefix = var.project

  labels = {
    project    = var.project
    env        = "shared"
    managed_by = "terraform"
  }

  terraform_member = "serviceAccount:${yandex_iam_service_account.terraform.id}"
}

# Сервисный аккаунт, от имени которого применяются окружения staging и prod.
# Личная учётка нужна только для этого корня.
resource "yandex_iam_service_account" "terraform" {
  name        = "${local.name_prefix}-terraform"
  description = "Применение Terraform-конфигурации окружений"
  labels      = local.labels
}

resource "yandex_resourcemanager_folder_iam_member" "terraform" {
  for_each = toset(var.terraform_sa_roles)

  folder_id = var.folder_id
  role      = each.value
  member    = local.terraform_member
}

# Вместо долгоживущего авторизованного ключа SA оператор получает короткий
# IAM-токен через impersonation; в state и на диске ключа SA нет.
resource "yandex_iam_service_account_iam_member" "token_creator" {
  for_each = toset(var.terraform_operators)

  service_account_id = yandex_iam_service_account.terraform.id
  role               = "iam.serviceAccounts.tokenCreator"
  member             = each.value
}

# Статический ключ нужен backend s3: он работает только через S3 API и Document API.
resource "yandex_iam_service_account_static_access_key" "terraform" {
  service_account_id = yandex_iam_service_account.terraform.id
  description        = "Доступ backend s3 к бакету state и таблице блокировок"
}

resource "yandex_kms_symmetric_key" "state" {
  name                = "${local.name_prefix}-tfstate"
  description         = "Шифрование бакета с Terraform state"
  default_algorithm   = "AES_256"
  rotation_period     = "8760h"
  deletion_protection = true
  labels              = local.labels
}

resource "yandex_kms_symmetric_key_iam_member" "terraform_state" {
  symmetric_key_id = yandex_kms_symmetric_key.state.id
  role             = "kms.keys.encrypterDecrypter"
  member           = local.terraform_member
}

# В state окружений лежат идентификаторы и сертификаты кластера, поэтому бакет
# закрыт от анонимного доступа, зашифрован KMS и хранит версии.
resource "yandex_storage_bucket" "state" {
  bucket = "${local.name_prefix}-tfstate-${var.folder_id}"
  # При работе по IAM-токену (а не статическому ключу) каталог бакета провайдер
  # из своих настроек не берёт: без folder_id API отвечает 400 BadRequest.
  folder_id     = var.folder_id
  force_destroy = false
  tags          = local.labels

  anonymous_access_flags {
    read        = false
    list        = false
    config_read = false
  }

  versioning {
    enabled = true
  }

  server_side_encryption_configuration {
    rule {
      apply_server_side_encryption_by_default {
        kms_master_key_id = yandex_kms_symmetric_key.state.id
        sse_algorithm     = "aws:kms"
      }
    }
  }

  lifecycle_rule {
    id      = "expire-old-state-versions"
    enabled = true

    noncurrent_version_expiration {
      days = var.state_noncurrent_version_days
    }

    abort_incomplete_multipart_upload_days = 1
  }
}

# Доступ SA Terraform к бакету state задаётся на сам бакет; роль storage.admin на
# каталог нужна ему уже для бакетов окружений.
resource "yandex_storage_bucket_iam_binding" "state" {
  bucket  = yandex_storage_bucket.state.bucket
  role    = "storage.editor"
  members = [local.terraform_member]
}

# Serverless YDB для блокировок: платится только за запросы, а их единицы в день.
resource "yandex_ydb_database_serverless" "lock" {
  name                = "${local.name_prefix}-tfstate-lock"
  location_id         = "ru-central1"
  deletion_protection = true
  labels              = local.labels

  serverless_database {
    storage_size_limit = 1
  }
}

resource "yandex_ydb_database_iam_member" "terraform_lock" {
  database_id = yandex_ydb_database_serverless.lock.id
  role        = "ydb.editor"
  member      = local.terraform_member

  # Права в IAM применяются не мгновенно; без паузы создание таблицы ниже
  # иногда падает с AccessDenied.
  sleep_after = 30
}

# Схема таблицы фиксирована backend s3: строковый ключ партиционирования LockID.
# Проверки trivy для DynamoDB здесь неприменимы: это таблица YDB за
# Document API, PITR и ключи AWS KMS он не поддерживает. К тому же в таблице
# хранятся только записи о блокировках, без содержимого state.
#trivy:ignore:AVD-AWS-0024
#trivy:ignore:AVD-AWS-0025
resource "aws_dynamodb_table" "lock" {
  name         = var.lock_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "LockID"

  attribute {
    name = "LockID"
    type = "S"
  }

  depends_on = [yandex_ydb_database_iam_member.terraform_lock]
}
