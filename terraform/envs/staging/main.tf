locals {
  env         = "staging"
  name_prefix = "${var.project}-${local.env}"

  labels = merge(var.extra_labels, {
    project    = var.project
    env        = local.env
    managed_by = "terraform"
  })
}

module "vpc" {
  source = "../../modules/vpc"

  name_prefix   = local.name_prefix
  labels        = local.labels
  allowed_cidrs = var.allowed_cidrs

  subnets = {
    "ru-central1-a" = "10.20.0.0/24"
    "ru-central1-b" = "10.21.0.0/24"
    "ru-central1-d" = "10.22.0.0/24"
  }
}

module "monitoring" {
  source = "../../modules/monitoring"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels
  cluster_id  = module.kubernetes.cluster_id
}

# staging — минимальный стенд для проверки деплоя: зональный мастер, одна
# CPU-группа на прерываемых ВМ, GPU нет.
module "kubernetes" {
  source = "../../modules/kubernetes"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels

  network_id                = module.vpc.network_id
  subnet_ids                = module.vpc.subnet_ids
  master_zones              = ["ru-central1-a"]
  master_public_ip          = var.master_public_ip
  master_security_group_ids = [module.vpc.k8s_main_security_group_id, module.vpc.k8s_master_security_group_id]
  node_security_group_ids   = [module.vpc.k8s_main_security_group_id, module.vpc.k8s_nodes_security_group_id]

  k8s_version     = var.k8s_version
  release_channel = "REGULAR"

  # На staging ключ можно пересоздавать вместе с кластером.
  kms_deletion_protection = false

  cpu_node_group = {
    zones         = ["ru-central1-a"]
    cores         = 4
    memory        = 8
    core_fraction = 50
    disk_type     = "network-hdd"
    disk_size     = 64
    preemptible   = true
    min           = 1
    max           = 2
    initial       = 1
  }

  gpu_enabled = false
}

module "storage" {
  source = "../../modules/storage"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels

  noncurrent_version_days = 14
  force_destroy           = true
  deletion_protection     = false
  registry_puller_ids     = [module.kubernetes.node_service_account_id]
}
