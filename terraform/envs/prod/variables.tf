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

variable "gpu_enabled" {
  description = "Создать GPU-группу узлов. Перед включением нужно запросить квоту на GPU: по умолчанию она нулевая."
  type        = bool
  default     = false
}

variable "gpu_platform_id" {
  description = "GPU-платформа: standard-v3-t4 (T4, 16 ГБ) или standard-v3-t4i (T4i, 24 ГБ). У обеих минимальная конфигурация 1 GPU, 4 vCPU, 16 ГБ RAM."
  type        = string
  default     = "standard-v3-t4"

  validation {
    condition     = contains(["standard-v3-t4", "standard-v3-t4i"], var.gpu_platform_id)
    error_message = "Поддерживаются standard-v3-t4 и standard-v3-t4i: под них подобраны ядра и память в main.tf."
  }
}

variable "extra_labels" {
  description = "Дополнительные метки ресурсов (например, owner)."
  type        = map(string)
  default     = {}
}
