variable "cloud_id" {
  description = "ID облака Yandex Cloud."
  type        = string
}

variable "folder_id" {
  description = "ID каталога, в котором создаётся окружение."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]{20}$", var.folder_id))
    error_message = "ID каталога — 20 символов из строчных букв и цифр."
  }
}

variable "project" {
  description = "Короткое имя проекта, первая часть префикса ресурсов."
  type        = string
  default     = "credit-pd"
}

variable "allowed_cidrs" {
  description = "Адреса, с которых доступен API Kubernetes (свой /32, адреса раннеров CI)."
  type        = list(string)
}

variable "master_public_ip" {
  description = "Публичный адрес мастера. Для учебного стенда без VPN нужен, чтобы ходить kubectl с ноутбука и из CI."
  type        = bool
  default     = true
}

variable "k8s_version" {
  description = "Версия Kubernetes."
  type        = string
  default     = "1.35"
}

variable "extra_labels" {
  description = "Дополнительные метки ресурсов (например, owner)."
  type        = map(string)
  default     = {}
}
