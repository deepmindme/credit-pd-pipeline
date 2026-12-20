variable "cloud_id" {
  description = "ID облака Yandex Cloud."
  type        = string
}

variable "folder_id" {
  description = "ID каталога, в котором живут state и все окружения."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]{20}$", var.folder_id))
    error_message = "ID каталога — 20 символов из строчных букв и цифр."
  }
}

variable "project" {
  description = "Короткое имя проекта, префикс ресурсов."
  type        = string
  default     = "credit-pd"
}

variable "terraform_sa_roles" {
  description = "Роли сервисного аккаунта Terraform на каталог. Набор покрывает ресурсы модулей vpc, kubernetes, storage и monitoring и выдачу ролей другим SA."
  type        = list(string)
  default = [
    "vpc.admin",
    # vpc.admin не даёт права ссылаться на NAT-шлюз из таблицы маршрутов:
    # без этой роли apply падает с «Permission denied to use gateway».
    "vpc.gateways.user",
    "k8s.admin",
    "iam.serviceAccounts.admin",
    "kms.admin",
    "storage.admin",
    "container-registry.admin",
    "lockbox.admin",
    "monitoring.editor",
    "resource-manager.admin",
  ]
}

variable "terraform_operators" {
  description = "Кто может выпускать IAM-токены от имени SA Terraform (yc iam create-token --impersonate-service-account-id). Формат: userAccount:<id> или federatedUser:<id>."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.terraform_operators : can(regex("^(userAccount|federatedUser):[a-z0-9]+$", m))])
    error_message = "Ожидается userAccount:<id> или federatedUser:<id>."
  }
}

variable "state_noncurrent_version_days" {
  description = "Сколько дней хранить старые версии state. Они нужны, чтобы откатиться после испорченного apply."
  type        = number
  default     = 90

  validation {
    condition     = var.state_noncurrent_version_days >= 7
    error_message = "Меньше недели хранить версии state рискованно."
  }
}

variable "lock_table_name" {
  description = "Имя таблицы блокировок в YDB. Должно совпадать с dynamodb_table в backend окружений."
  type        = string
  default     = "tfstate-lock"
}
