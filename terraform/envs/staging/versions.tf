terraform {
  required_version = ">= 1.6.3"

  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "~> 0.268.0"
    }
  }

  # State лежит в Object Storage, блокировка — в таблице YDB через DynamoDB-совместимый
  # Document API. Бакет, таблица и ключ создаются корнем bootstrap.
  # Имя бакета и адрес Document API зависят от каталога, поэтому передаются при init:
  #   terraform init -backend-config=backend.hcl
  # Ключи доступа берутся из AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY.
  #
  # В Terraform 1.11+ параметр dynamodb_table помечен устаревшим в пользу
  # use_lockfile. Yandex Cloud пока документирует только блокировку через YDB,
  # поэтому оставляю её; при init будет предупреждение Deprecated Parameter.
  backend "s3" {
    key    = "staging/terraform.tfstate"
    region = "ru-central1"

    endpoints = {
      s3 = "https://storage.yandexcloud.net"
    }

    dynamodb_table = "tfstate-lock"

    # encrypt не включаю: он просит SSE-S3 (AES256), а state и так шифруется
    # KMS-ключом, который задан в бакете по умолчанию.

    skip_region_validation      = true
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
  }
}

# Аутентификация не хранится в коде: токен берётся из переменной окружения
# YC_TOKEN (например, yc iam create-token --impersonate-service-account-id ...).
provider "yandex" {
  cloud_id  = var.cloud_id
  folder_id = var.folder_id
  zone      = "ru-central1-a"
}
