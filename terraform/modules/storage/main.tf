locals {
  # dvc   — remote DVC: сырые и подготовленные данные, обученные модели;
  # mlflow — артефакты экспериментов MLflow (метрики хранятся в БД трекинг-сервера).
  buckets = {
    dvc    = "${var.name_prefix}-dvc-${var.folder_id}"
    mlflow = "${var.name_prefix}-mlflow-${var.folder_id}"
  }

  app_member = "serviceAccount:${yandex_iam_service_account.app.id}"
}

resource "yandex_kms_symmetric_key" "storage" {
  name                = "${var.name_prefix}-storage"
  description         = "Шифрование бакетов с данными и моделями"
  default_algorithm   = "AES_256"
  rotation_period     = "8760h"
  deletion_protection = var.deletion_protection
  labels              = var.labels
}

resource "yandex_storage_bucket" "this" {
  for_each = local.buckets

  bucket = each.value
  # Terraform работает по IAM-токену SA, а в этом режиме каталог бакета нужно
  # указывать явно (см. bootstrap).
  folder_id     = var.folder_id
  force_destroy = var.force_destroy
  max_size      = var.bucket_max_size_gb > 0 ? var.bucket_max_size_gb * 1024 * 1024 * 1024 : null
  tags          = merge(var.labels, { purpose = each.key })

  # Ни чтения, ни листинга для анонимных пользователей: данные клиентов банка
  # (пусть и обезличенные) наружу не отдаются.
  anonymous_access_flags {
    read        = false
    list        = false
    config_read = false
  }

  # Версионирование страхует от перезаписи файлов DVC и артефактов моделей.
  versioning {
    enabled = true
  }

  server_side_encryption_configuration {
    rule {
      apply_server_side_encryption_by_default {
        kms_master_key_id = yandex_kms_symmetric_key.storage.id
        sse_algorithm     = "aws:kms"
      }
    }
  }

  lifecycle_rule {
    id      = "cleanup-old-versions"
    enabled = true

    noncurrent_version_expiration {
      days = var.noncurrent_version_days
    }

    abort_incomplete_multipart_upload_days = 7
  }
}

# Сервисный аккаунт приложения: им пользуются DVC в CI, MLflow и задачи Airflow.
# Доступ выдаётся только на свои бакеты и свой ключ, а не на весь каталог.
resource "yandex_iam_service_account" "app" {
  name        = "${var.name_prefix}-app"
  description = "Доступ приложения к бакетам DVC и MLflow"
  labels      = var.labels
}

resource "yandex_storage_bucket_iam_binding" "app" {
  for_each = yandex_storage_bucket.this

  bucket  = each.value.bucket
  role    = "storage.editor"
  members = [local.app_member]
}

# Без этой роли SA не сможет читать и писать объекты, зашифрованные ключом бакета.
resource "yandex_kms_symmetric_key_iam_member" "app" {
  symmetric_key_id = yandex_kms_symmetric_key.storage.id
  role             = "kms.keys.encrypterDecrypter"
  member           = local.app_member
}

# DVC и MLflow работают через S3 API, поэтому нужен статический ключ. Его секретная
# часть сразу пишется в Lockbox и не попадает в state; в кластер её доставляет
# External Secrets Operator.
resource "yandex_lockbox_secret" "app_s3" {
  name                = "${var.name_prefix}-app-s3-key"
  description         = "Статический ключ SA приложения для S3 API"
  kms_key_id          = yandex_kms_symmetric_key.storage.id
  deletion_protection = var.deletion_protection
  labels              = var.labels
}

resource "yandex_iam_service_account_static_access_key" "app" {
  service_account_id = yandex_iam_service_account.app.id
  description        = "S3 API для DVC и MLflow"

  output_to_lockbox {
    secret_id            = yandex_lockbox_secret.app_s3.id
    entry_for_access_key = "AWS_ACCESS_KEY_ID"
    entry_for_secret_key = "AWS_SECRET_ACCESS_KEY"
  }
}

resource "yandex_container_registry" "this" {
  name   = "${var.name_prefix}-registry"
  labels = var.labels
}

# iam_binding авторитетен для роли на реестре: список участников задаётся только
# здесь, вручную добавленные доступы Terraform уберёт.
resource "yandex_container_registry_iam_binding" "puller" {
  count = length(var.registry_puller_ids) > 0 ? 1 : 0

  registry_id = yandex_container_registry.this.id
  role        = "container-registry.images.puller"
  members     = [for id in var.registry_puller_ids : "serviceAccount:${id}"]
}

resource "yandex_container_registry_iam_binding" "pusher" {
  count = length(var.registry_pusher_ids) > 0 ? 1 : 0

  registry_id = yandex_container_registry.this.id
  role        = "container-registry.images.pusher"
  members     = [for id in var.registry_pusher_ids : "serviceAccount:${id}"]
}
