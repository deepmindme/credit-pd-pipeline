locals {
  env         = "prod"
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
    "ru-central1-a" = "10.30.0.0/24"
    "ru-central1-b" = "10.31.0.0/24"
    "ru-central1-d" = "10.32.0.0/24"
  }
}

module "monitoring" {
  source = "../../modules/monitoring"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels
  cluster_id  = module.kubernetes.cluster_id
}

# prod: региональный мастер в трёх зонах переживает отказ зоны. CPU-узлы — по
# автомасштабируемой группе в двух зонах, 1..3 узла в каждой, всего 2..6.
module "kubernetes" {
  source = "../../modules/kubernetes"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels

  network_id                = module.vpc.network_id
  subnet_ids                = module.vpc.subnet_ids
  master_zones              = ["ru-central1-a", "ru-central1-b", "ru-central1-d"]
  master_public_ip          = var.master_public_ip
  master_security_group_ids = [module.vpc.k8s_main_security_group_id, module.vpc.k8s_master_security_group_id]
  node_security_group_ids   = [module.vpc.k8s_main_security_group_id, module.vpc.k8s_nodes_security_group_id]

  k8s_version     = var.k8s_version
  release_channel = "STABLE"

  cpu_node_group = {
    zones         = ["ru-central1-a", "ru-central1-b"]
    cores         = 4
    memory        = 16
    core_fraction = 100
    disk_type     = "network-ssd"
    disk_size     = 64
    preemptible   = false
    min           = 1
    max           = 3
    initial       = 1
  }

  # GPU включается флагом gpu_enabled, когда одобрена квота. T4 с 16 ГБ видеопамяти
  # с запасом хватает для инференса небольшой нейросети в ONNX Runtime.
  gpu_enabled = var.gpu_enabled
  gpu_node_group = {
    zone            = "ru-central1-a"
    platform_id     = var.gpu_platform_id
    gpus            = 1
    cores           = 4
    memory          = 16
    size            = 1
    gpu_environment = "runc_drivers_cuda"
  }
}

module "storage" {
  source = "../../modules/storage"

  name_prefix = local.name_prefix
  folder_id   = var.folder_id
  labels      = local.labels

  noncurrent_version_days = 90
  force_destroy           = false
  deletion_protection     = true
  registry_puller_ids     = [module.kubernetes.node_service_account_id]
}
