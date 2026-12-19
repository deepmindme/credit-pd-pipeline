locals {
  # Роли сервисного аккаунта кластера, которые документация Managed Kubernetes
  # называет обязательными для нашей схемы:
  #   k8s.clusters.agent     — управление ресурсами кластера от имени сервиса;
  #   vpc.publicAdmin        — публичный адрес мастера и внешних балансировщиков;
  #   load-balancer.admin    — сервисы типа LoadBalancer;
  #   logging.writer         — запись логов мастера (документация по обновлению
  #                            кластера по-прежнему требует эту роль).
  # Роль на KMS-ключ выдаётся отдельно, только на этот ключ.
  cluster_sa_roles = toset([
    "k8s.clusters.agent",
    "vpc.publicAdmin",
    "load-balancer.admin",
    "logging.writer",
  ])

  # Узлам нужен только pull образов из Container Registry. Роль выдаётся в модуле
  # storage на конкретный реестр, поэтому здесь ролей на каталог нет.

  cpu_zones = toset(var.cpu_node_group.zones)
}

resource "yandex_iam_service_account" "cluster" {
  name        = "${var.name_prefix}-k8s-cluster"
  description = "Сервисный аккаунт мастера Kubernetes"
  labels      = var.labels
}

resource "yandex_iam_service_account" "nodes" {
  name        = "${var.name_prefix}-k8s-nodes"
  description = "Сервисный аккаунт узлов Kubernetes"
  labels      = var.labels
}

resource "yandex_resourcemanager_folder_iam_member" "cluster" {
  for_each = local.cluster_sa_roles

  folder_id = var.folder_id
  role      = each.value
  member    = "serviceAccount:${yandex_iam_service_account.cluster.id}"
}

# Отдельный ключ для шифрования Secret в etcd. Без него секреты хранятся
# только с шифрованием диска на стороне облака.
resource "yandex_kms_symmetric_key" "k8s" {
  name                = "${var.name_prefix}-k8s-secrets"
  description         = "Шифрование секретов Kubernetes"
  default_algorithm   = "AES_256"
  rotation_period     = "8760h"
  deletion_protection = var.kms_deletion_protection
  labels              = var.labels
}

resource "yandex_kms_symmetric_key_iam_member" "cluster" {
  symmetric_key_id = yandex_kms_symmetric_key.k8s.id
  role             = "kms.keys.encrypterDecrypter"
  member           = "serviceAccount:${yandex_iam_service_account.cluster.id}"
}

resource "yandex_kubernetes_cluster" "this" {
  name                    = "${var.name_prefix}-k8s"
  description             = "Кластер сервиса кредитного скоринга"
  network_id              = var.network_id
  service_account_id      = yandex_iam_service_account.cluster.id
  node_service_account_id = yandex_iam_service_account.nodes.id
  release_channel         = var.release_channel
  cluster_ipv4_ranges     = [var.cluster_ipv4_range]
  service_ipv4_range      = var.service_ipv4_range
  labels                  = var.labels

  # Calico нужен, чтобы в кластере работали NetworkPolicy (изоляция namespace
  # приложения от мониторинга и Airflow).
  network_policy_provider = "CALICO"

  kms_provider {
    key_id = yandex_kms_symmetric_key.k8s.id
  }

  master {
    version            = var.k8s_version
    public_ip          = var.master_public_ip
    security_group_ids = var.master_security_group_ids

    # Одна зона даёт зональный мастер, три — региональный.
    dynamic "master_location" {
      for_each = var.master_zones
      content {
        zone      = master_location.value
        subnet_id = var.subnet_ids[master_location.value]
      }
    }

    maintenance_policy {
      auto_upgrade = true

      maintenance_window {
        day        = var.maintenance_window.day
        start_time = var.maintenance_window.start_time
        duration   = var.maintenance_window.duration
      }
    }

    # Аудит-логи API-сервера нужны для разбора инцидентов (кто и что менял в
    # кластере), события — для отладки деплоя. Указываю каталог, а не лог-группу:
    # log_group_id устарел вместе с Cloud Logging, логи попадают в Monium каталога.
    master_logging {
      enabled                    = true
      folder_id                  = coalesce(var.logs_folder_id, var.folder_id)
      audit_enabled              = true
      events_enabled             = true
      kube_apiserver_enabled     = true
      cluster_autoscaler_enabled = true
    }
  }

  # Без ролей кластер не сможет создать служебные ресурсы, а при удалении
  # роли не должны отзываться раньше, чем удалён кластер.
  depends_on = [
    yandex_resourcemanager_folder_iam_member.cluster,
    yandex_kms_symmetric_key_iam_member.cluster,
  ]
}

resource "yandex_kubernetes_node_group" "cpu" {
  for_each = local.cpu_zones

  cluster_id  = yandex_kubernetes_cluster.this.id
  name        = "${var.name_prefix}-cpu-${trimprefix(each.key, "ru-central1-")}"
  description = "CPU-узлы: API, фронтенд, мониторинг, Airflow"
  version     = var.k8s_version
  labels      = var.labels

  node_labels = {
    "workload" = "cpu"
  }

  instance_template {
    platform_id = var.cpu_node_group.platform_id

    resources {
      cores         = var.cpu_node_group.cores
      memory        = var.cpu_node_group.memory
      core_fraction = var.cpu_node_group.core_fraction
    }

    boot_disk {
      type = var.cpu_node_group.disk_type
      size = var.cpu_node_group.disk_size
    }

    # Публичных адресов у узлов нет: наружу они ходят через NAT-шлюз, SSH не открыт.
    network_interface {
      subnet_ids         = [var.subnet_ids[each.key]]
      security_group_ids = var.node_security_group_ids
      nat                = false
    }

    container_runtime {
      type = "containerd"
    }

    scheduling_policy {
      preemptible = var.cpu_node_group.preemptible
    }

    labels = var.labels
  }

  scale_policy {
    auto_scale {
      min     = var.cpu_node_group.min
      max     = var.cpu_node_group.max
      initial = var.cpu_node_group.initial
    }
  }

  allocation_policy {
    location {
      zone = each.key
    }
  }

  # При обновлении сначала поднимается новый узел, потом выводится старый,
  # чтобы API не терял реплики.
  deploy_policy {
    max_expansion   = 1
    max_unavailable = 0
  }

  maintenance_policy {
    auto_upgrade = true
    auto_repair  = true

    maintenance_window {
      day        = var.maintenance_window.day
      start_time = var.maintenance_window.start_time
      duration   = var.maintenance_window.duration
    }
  }
}

# GPU-группа нужна для инференса challenger-модели (нейросеть в ONNX) и для
# переобучения. Создаётся только по флагу.
resource "yandex_kubernetes_node_group" "gpu" {
  count = var.gpu_enabled ? 1 : 0

  cluster_id  = yandex_kubernetes_cluster.this.id
  name        = "${var.name_prefix}-gpu"
  description = "GPU-узлы для нейросетевой модели"
  version     = var.k8s_version
  labels      = var.labels

  node_labels = {
    "workload"     = "gpu"
    "gpu-platform" = var.gpu_node_group.platform_id
  }

  # Taint не даёт обычным подам занимать дорогие узлы: сюда попадают только
  # поды с соответствующим toleration.
  node_taints = ["nvidia.com/gpu=true:NoSchedule"]

  instance_template {
    platform_id = var.gpu_node_group.platform_id

    resources {
      cores         = var.gpu_node_group.cores
      memory        = var.gpu_node_group.memory
      gpus          = var.gpu_node_group.gpus
      core_fraction = 100
    }

    boot_disk {
      type = "network-ssd"
      size = var.gpu_node_group.disk_size
    }

    network_interface {
      subnet_ids         = [var.subnet_ids[var.gpu_node_group.zone]]
      security_group_ids = var.node_security_group_ids
      nat                = false
    }

    container_runtime {
      type = "containerd"
    }

    # runc_drivers_cuda — образ узла с предустановленными драйверами NVIDIA,
    # GPU Operator в этом случае ставить не нужно.
    gpu_settings {
      gpu_environment = var.gpu_node_group.gpu_environment
    }

    scheduling_policy {
      preemptible = var.gpu_node_group.preemptible
    }

    labels = var.labels
  }

  scale_policy {
    fixed_scale {
      size = var.gpu_node_group.size
    }
  }

  allocation_policy {
    location {
      zone = var.gpu_node_group.zone
    }
  }

  maintenance_policy {
    auto_upgrade = true
    auto_repair  = true

    maintenance_window {
      day        = var.maintenance_window.day
      start_time = var.maintenance_window.start_time
      duration   = var.maintenance_window.duration
    }
  }
}
