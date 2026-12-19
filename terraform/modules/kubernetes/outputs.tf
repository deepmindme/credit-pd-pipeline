output "cluster_id" {
  description = "ID кластера Kubernetes."
  value       = yandex_kubernetes_cluster.this.id
}

output "cluster_name" {
  description = "Имя кластера."
  value       = yandex_kubernetes_cluster.this.name
}

output "external_v4_endpoint" {
  description = "Внешний адрес API (пустой, если у мастера нет публичного IP)."
  value       = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
}

output "internal_v4_endpoint" {
  description = "Внутренний адрес API."
  value       = yandex_kubernetes_cluster.this.master[0].internal_v4_endpoint
}

output "cluster_ca_certificate" {
  description = "CA-сертификат кластера для kubeconfig."
  value       = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
}

output "cluster_service_account_id" {
  description = "Сервисный аккаунт мастера."
  value       = yandex_iam_service_account.cluster.id
}

output "node_service_account_id" {
  description = "Сервисный аккаунт узлов (ему выдаётся pull из Container Registry)."
  value       = yandex_iam_service_account.nodes.id
}

output "kms_key_id" {
  description = "KMS-ключ шифрования секретов Kubernetes."
  value       = yandex_kms_symmetric_key.k8s.id
}

output "cpu_node_group_ids" {
  description = "ID CPU-групп узлов по зонам."
  value       = { for zone, ng in yandex_kubernetes_node_group.cpu : zone => ng.id }
}

output "gpu_node_group_id" {
  description = "ID GPU-группы узлов или null, если она выключена."
  value       = one(yandex_kubernetes_node_group.gpu[*].id)
}
