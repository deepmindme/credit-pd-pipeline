terraform {
  required_version = ">= 1.6.3"

  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "~> 0.268.0"
    }
    # Таблицу блокировок в YDB можно создать только через DynamoDB-совместимый
    # Document API, а у провайдера yandex для документных таблиц ресурса нет.
    # Поэтому используется провайдер aws, нацеленный на эндпоинт YDB; Yandex
    # Cloud документирует этот способ для ветки 5.x.
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.100"
    }
  }

  # State bootstrap остаётся локальным: удалённого хранилища ещё нет, его создаёт
  # как раз этот корень. Файл terraform.tfstate содержит секретный ключ и в git
  # не попадает.
}

# Bootstrap запускает человек с правами admin на каталог; токен берётся из YC_TOKEN.
provider "yandex" {
  cloud_id  = var.cloud_id
  folder_id = var.folder_id
  zone      = "ru-central1-a"
}

provider "aws" {
  region     = "ru-central1"
  access_key = yandex_iam_service_account_static_access_key.terraform.access_key
  secret_key = yandex_iam_service_account_static_access_key.terraform.secret_key

  endpoints {
    dynamodb = yandex_ydb_database_serverless.lock.document_api_endpoint
  }

  skip_region_validation      = true
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}
