output "bucket_names" {
  description = "Имена бакетов: dvc и mlflow."
  value       = { for k, b in yandex_storage_bucket.this : k => b.bucket }
}

output "dvc_remote_url" {
  description = "Адрес remote для dvc remote add (endpointurl: https://storage.yandexcloud.net)."
  value       = "s3://${yandex_storage_bucket.this["dvc"].bucket}"
}

output "mlflow_artifact_root" {
  description = "Значение --default-artifact-root для трекинг-сервера MLflow."
  value       = "s3://${yandex_storage_bucket.this["mlflow"].bucket}"
}

output "kms_key_id" {
  description = "KMS-ключ шифрования бакетов."
  value       = yandex_kms_symmetric_key.storage.id
}

output "app_service_account_id" {
  description = "Сервисный аккаунт приложения."
  value       = yandex_iam_service_account.app.id
}

output "app_static_key_lockbox_secret_id" {
  description = "Секрет Lockbox со статическим ключом SA приложения (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY)."
  value       = yandex_lockbox_secret.app_s3.id
}

output "registry_id" {
  description = "ID Container Registry."
  value       = yandex_container_registry.this.id
}

output "registry_url" {
  description = "Префикс для тегов образов."
  value       = "cr.yandex/${yandex_container_registry.this.id}"
}
