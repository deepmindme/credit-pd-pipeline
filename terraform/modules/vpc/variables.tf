variable "name_prefix" {
  description = "Префикс имён ресурсов, например credit-pd-staging."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,40}$", var.name_prefix))
    error_message = "Префикс: строчные латинские буквы, цифры и дефис, не длиннее 41 символа."
  }
}

variable "labels" {
  description = "Метки, которые вешаются на все ресурсы модуля."
  type        = map(string)
  default     = {}
}

variable "subnets" {
  description = "CIDR подсети для каждой зоны доступности. Ключ — зона."
  type        = map(string)
  default = {
    "ru-central1-a" = "10.10.0.0/24"
    "ru-central1-b" = "10.11.0.0/24"
    "ru-central1-d" = "10.12.0.0/24"
  }

  validation {
    condition = alltrue([
      for zone, cidr in var.subnets :
      contains(["ru-central1-a", "ru-central1-b", "ru-central1-d"], zone) && can(cidrhost(cidr, 0))
    ])
    error_message = "Допустимые зоны: ru-central1-a, ru-central1-b, ru-central1-d; значения должны быть корректными CIDR."
  }
}

variable "cluster_ipv4_range" {
  description = "CIDR подов кластера. Нужен здесь, чтобы открыть трафик между подами и от мастера к подам."
  type        = string
  default     = "10.96.0.0/16"

  validation {
    condition     = can(cidrhost(var.cluster_ipv4_range, 0))
    error_message = "cluster_ipv4_range должен быть корректным CIDR."
  }
}

variable "service_ipv4_range" {
  description = "CIDR сервисов (ClusterIP) кластера."
  type        = string
  default     = "10.112.0.0/16"

  validation {
    condition     = can(cidrhost(var.service_ipv4_range, 0))
    error_message = "service_ipv4_range должен быть корректным CIDR."
  }
}

variable "allowed_cidrs" {
  description = "Адреса, с которых разрешён доступ к API Kubernetes (443 и 6443). Обычно это /32 администратора и адреса раннеров CI."
  type        = list(string)

  validation {
    condition     = length(var.allowed_cidrs) > 0 && alltrue([for c in var.allowed_cidrs : can(cidrhost(c, 0))])
    error_message = "Нужен хотя бы один корректный CIDR."
  }

  validation {
    condition     = !contains(var.allowed_cidrs, "0.0.0.0/0")
    error_message = "Открывать API кластера на весь интернет нельзя, укажите конкретные адреса."
  }
}

variable "nodeport_cidrs" {
  description = "Откуда разрешены обращения к NodePort (30000-32767). По умолчанию только из подсетей VPC. Порты Traefik открываются отдельно, через ingress_cidrs."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.nodeport_cidrs : can(cidrhost(c, 0))])
    error_message = "Все элементы nodeport_cidrs должны быть корректными CIDR."
  }
}

# По умолчанию весь интернет: сервис скоринга публичный, а NLB передаёт на узлы
# исходные адреса клиентов, так что сузить список можно только до известных клиентов.
variable "ingress_cidrs" {
  description = "Откуда разрешён доступ к NodePort Traefik (HTTP и HTTPS) через сетевой балансировщик."
  type        = list(string)
  default     = ["0.0.0.0/0"]

  validation {
    condition     = length(var.ingress_cidrs) > 0 && alltrue([for c in var.ingress_cidrs : can(cidrhost(c, 0))])
    error_message = "Нужен хотя бы один корректный CIDR."
  }
}

variable "ingress_http_node_port" {
  description = "NodePort HTTP ingress-контроллера Traefik (ports.web.nodePort в helm values Traefik)."
  type        = number
  default     = 30080

  validation {
    condition     = var.ingress_http_node_port >= 30000 && var.ingress_http_node_port <= 32767
    error_message = "NodePort должен лежать в диапазоне 30000-32767."
  }
}

variable "ingress_https_node_port" {
  description = "NodePort HTTPS ingress-контроллера Traefik (ports.websecure.nodePort в helm values Traefik)."
  type        = number
  default     = 30443

  validation {
    condition     = var.ingress_https_node_port >= 30000 && var.ingress_https_node_port <= 32767
    error_message = "NodePort должен лежать в диапазоне 30000-32767."
  }
}
