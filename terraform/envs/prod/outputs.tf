output "cluster_id" {
  description = "ID кластера."
  value       = module.kubernetes.cluster_id
}

output "cluster_external_endpoint" {
  description = "Внешний адрес API Kubernetes."
  value       = module.kubernetes.external_v4_endpoint
}

output "kubeconfig_command" {
  description = "Команда для получения kubeconfig."
  value       = "yc managed-kubernetes cluster get-credentials --id ${module.kubernetes.cluster_id} --external"
}

output "ingress_node_ports" {
  description = "NodePort Traefik, открытые в группе узлов (ports.web/websecure.nodePort в helm values Traefik)."
  value       = module.vpc.ingress_node_ports
}

output "registry_url" {
  description = "Префикс образов в Container Registry."
  value       = module.storage.registry_url
}

output "bucket_names" {
  description = "Бакеты DVC и MLflow."
  value       = module.storage.bucket_names
}

output "dvc_remote_url" {
  description = "URL для dvc remote add."
  value       = module.storage.dvc_remote_url
}

output "mlflow_artifact_root" {
  description = "Корень артефактов MLflow."
  value       = module.storage.mlflow_artifact_root
}

output "app_static_key_lockbox_secret_id" {
  description = "Секрет Lockbox с ключом S3 для приложения."
  value       = module.storage.app_static_key_lockbox_secret_id
}

output "dashboard_id" {
  description = "Дашборд кластера."
  value       = module.monitoring.dashboard_id
}

output "gpu_node_group_id" {
  description = "GPU-группа узлов (null, если gpu_enabled = false)."
  value       = module.kubernetes.gpu_node_group_id
}
