output "terraform_service_account_id" {
  description = "ID SA Terraform: для yc iam create-token --impersonate-service-account-id."
  value       = yandex_iam_service_account.terraform.id
}

output "state_bucket" {
  description = "Бакет для state окружений."
  value       = yandex_storage_bucket.state.bucket
}

output "lock_table_name" {
  description = "Таблица блокировок state."
  value       = aws_dynamodb_table.lock.name
}

output "ydb_document_api_endpoint" {
  description = "Эндпоинт Document API базы YDB с таблицей блокировок."
  value       = yandex_ydb_database_serverless.lock.document_api_endpoint
}

output "backend_config" {
  description = "Готовое содержимое backend.hcl для envs/staging и envs/prod."
  value       = <<-EOT
    bucket = "${yandex_storage_bucket.state.bucket}"

    endpoints = {
      s3       = "https://storage.yandexcloud.net"
      dynamodb = "${yandex_ydb_database_serverless.lock.document_api_endpoint}"
    }
  EOT
}

output "state_access_key_id" {
  description = "Идентификатор статического ключа для backend (AWS_ACCESS_KEY_ID)."
  value       = yandex_iam_service_account_static_access_key.terraform.access_key
  sensitive   = true
}

output "state_secret_access_key" {
  description = "Секретная часть статического ключа для backend (AWS_SECRET_ACCESS_KEY)."
  value       = yandex_iam_service_account_static_access_key.terraform.secret_key
  sensitive   = true
}
