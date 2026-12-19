variable "name_prefix" {
  description = "Префикс имён ресурсов, например credit-pd-staging."
  type        = string
}

variable "folder_id" {
  description = "Каталог, в котором сервисным аккаунтам выдаются роли."
  type        = string
}

variable "labels" {
  description = "Метки, которые вешаются на все ресурсы модуля."
  type        = map(string)
  default     = {}
}

variable "network_id" {
  description = "ID сети, в которой создаётся кластер."
  type        = string
}

variable "subnet_ids" {
  description = "ID подсетей по зонам доступности (выход модуля vpc)."
  type        = map(string)
}

variable "master_zones" {
  description = "Зоны размещения мастера: одна зона — зональный мастер, три — региональный (отказоустойчивый)."
  type        = list(string)

  validation {
    condition     = length(var.master_zones) == 1 || length(var.master_zones) == 3
    error_message = "Мастер бывает зональным (1 зона) или региональным (3 зоны)."
  }
}

variable "master_public_ip" {
  description = "Выдавать ли мастеру публичный адрес. Доступ к нему всё равно ограничен группой безопасности."
  type        = bool
  default     = false
}

variable "master_security_group_ids" {
  description = "Группы безопасности мастера."
  type        = list(string)
}

variable "node_security_group_ids" {
  description = "Группы безопасности узлов."
  type        = list(string)
}

variable "k8s_version" {
  description = "Версия Kubernetes мастера и групп узлов."
  type        = string
  default     = "1.35"

  validation {
    condition     = can(regex("^1\\.[0-9]{2}$", var.k8s_version))
    error_message = "Версия задаётся в виде 1.XX."
  }
}

variable "release_channel" {
  description = "Канал обновлений: RAPID, REGULAR или STABLE."
  type        = string
  default     = "STABLE"

  validation {
    condition     = contains(["RAPID", "REGULAR", "STABLE"], var.release_channel)
    error_message = "Допустимые значения: RAPID, REGULAR, STABLE."
  }
}

variable "cluster_ipv4_range" {
  description = "CIDR подов. Не должен пересекаться с подсетями VPC."
  type        = string
  default     = "10.96.0.0/16"
}

variable "service_ipv4_range" {
  description = "CIDR сервисов. Не должен пересекаться с подсетями VPC."
  type        = string
  default     = "10.112.0.0/16"
}

variable "logs_folder_id" {
  description = "Каталог, в который отправляются логи мастера. По умолчанию — каталог кластера."
  type        = string
  default     = null
}

variable "maintenance_window" {
  description = "Окно обновлений мастера и узлов (UTC)."
  type = object({
    day        = string
    start_time = string
    duration   = string
  })
  default = {
    day        = "saturday"
    start_time = "01:00"
    duration   = "3h"
  }

  validation {
    condition     = contains(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"], var.maintenance_window.day)
    error_message = "day — день недели строчными буквами на английском."
  }
}

variable "kms_deletion_protection" {
  description = "Защита KMS-ключа от удаления. Без ключа секреты кластера не расшифровать."
  type        = bool
  default     = true
}

variable "cpu_node_group" {
  description = "CPU-группа узлов. Автомасштабируемая группа в Yandex Cloud живёт в одной зоне, поэтому создаётся по группе на каждую зону из zones; min/max/initial — на одну группу."
  type = object({
    zones         = list(string)
    platform_id   = optional(string, "standard-v3")
    cores         = number
    memory        = number
    core_fraction = optional(number, 100)
    disk_type     = optional(string, "network-ssd")
    disk_size     = optional(number, 64)
    preemptible   = optional(bool, false)
    min           = number
    max           = number
    initial       = number
  })

  validation {
    condition     = length(var.cpu_node_group.zones) > 0
    error_message = "Нужна хотя бы одна зона для CPU-узлов."
  }

  validation {
    condition = (
      var.cpu_node_group.min >= 1 &&
      var.cpu_node_group.min <= var.cpu_node_group.initial &&
      var.cpu_node_group.initial <= var.cpu_node_group.max
    )
    error_message = "Должно выполняться 1 <= min <= initial <= max."
  }

  validation {
    condition     = contains([5, 20, 50, 100], var.cpu_node_group.core_fraction)
    error_message = "core_fraction: 5, 20, 50 или 100."
  }

  validation {
    condition     = contains(["network-hdd", "network-ssd", "network-ssd-nonreplicated"], var.cpu_node_group.disk_type)
    error_message = "disk_type: network-hdd, network-ssd или network-ssd-nonreplicated."
  }
}

variable "gpu_enabled" {
  description = "Создавать ли GPU-группу узлов. По умолчанию выключена: квота на GPU в облаке нулевая, а узлы дорогие."
  type        = bool
  default     = false
}

variable "gpu_node_group" {
  description = "Параметры GPU-группы. Сочетание платформы, ядер, памяти и числа GPU должно совпадать с одной из конфигураций Compute Cloud."
  type = object({
    zone            = optional(string, "ru-central1-a")
    platform_id     = optional(string, "standard-v3-t4")
    gpus            = optional(number, 1)
    cores           = optional(number, 4)
    memory          = optional(number, 16)
    disk_size       = optional(number, 96)
    size            = optional(number, 1)
    preemptible     = optional(bool, false)
    gpu_environment = optional(string, "runc_drivers_cuda")
  })
  default = {}

  validation {
    condition     = contains(["standard-v3-t4", "standard-v3-t4i", "gpu-standard-v2", "gpu-standard-v3", "gpu-standard-v3i", "gpu-standard-v4"], var.gpu_node_group.platform_id)
    error_message = "Неизвестная GPU-платформа."
  }

  validation {
    condition     = contains(["runc", "runc_drivers_cuda"], var.gpu_node_group.gpu_environment)
    error_message = "gpu_environment: runc (драйверы ставит GPU Operator) или runc_drivers_cuda (драйверы в образе узла)."
  }

  validation {
    condition     = var.gpu_node_group.gpus >= 1 && var.gpu_node_group.size >= 1
    error_message = "Нужен хотя бы один узел и хотя бы один GPU на узел."
  }
}
