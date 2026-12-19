variable "name_prefix" {
  description = "Префикс имён ресурсов, например credit-pd-staging."
  type        = string
}

variable "folder_id" {
  description = "ID каталога. Добавляется в имена бакетов, потому что они уникальны во всём Object Storage."
  type        = string
}

variable "labels" {
  description = "Метки, которые вешаются на все ресурсы модуля."
  type        = map(string)
  default     = {}
}

variable "noncurrent_version_days" {
  description = "Через сколько дней удалять старые версии объектов. Версии нужны для отката данных и моделей, но копятся и стоят денег."
  type        = number
  default     = 30

  validation {
    condition     = var.noncurrent_version_days >= 1 && var.noncurrent_version_days <= 3650
    error_message = "Значение от 1 до 3650 дней."
  }
}

variable "bucket_max_size_gb" {
  description = "Максимальный размер каждого бакета в ГБ, 0 — без ограничения. Защита от случайной заливки лишнего."
  type        = number
  default     = 0

  validation {
    condition     = var.bucket_max_size_gb >= 0
    error_message = "Размер не может быть отрицательным."
  }
}

variable "force_destroy" {
  description = "Разрешить удаление непустых бакетов. Для prod должно быть false."
  type        = bool
  default     = false
}

variable "deletion_protection" {
  description = "Защита KMS-ключа бакетов и секрета Lockbox от удаления."
  type        = bool
  default     = true
}

variable "registry_puller_ids" {
  description = "Сервисные аккаунты, которым разрешён pull из Container Registry (обычно SA узлов кластера)."
  type        = list(string)
  default     = []
}

variable "registry_pusher_ids" {
  description = "Сервисные аккаунты, которым разрешён push в Container Registry (например, SA для CI)."
  type        = list(string)
  default     = []
}
