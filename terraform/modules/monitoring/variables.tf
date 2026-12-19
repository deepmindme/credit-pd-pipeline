variable "name_prefix" {
  description = "Префикс имён ресурсов, например credit-pd-staging."
  type        = string
}

variable "folder_id" {
  description = "ID каталога: нужен в запросах метрик дашборда."
  type        = string
}

variable "labels" {
  description = "Метки, которые вешаются на все ресурсы модуля."
  type        = map(string)
  default     = {}
}

variable "create_dashboard" {
  description = "Создавать ли дашборд в Monium (бывший Yandex Monitoring)."
  type        = bool
  default     = true
}

variable "cluster_id" {
  description = "ID кластера, метрики которого выводятся на дашборд."
  type        = string
  default     = ""
}

variable "app_namespace" {
  description = "Namespace приложения в кластере: по нему фильтруются метрики контейнеров."
  type        = string
  default     = "credit-pd"
}
