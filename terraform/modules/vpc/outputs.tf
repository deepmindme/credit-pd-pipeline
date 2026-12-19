output "network_id" {
  description = "ID сети."
  value       = yandex_vpc_network.this.id
}

output "subnet_ids" {
  description = "ID подсетей по зонам доступности."
  value       = { for zone, s in yandex_vpc_subnet.this : zone => s.id }
}

output "subnet_cidrs" {
  description = "CIDR подсетей по зонам доступности."
  value       = var.subnets
}

output "k8s_main_security_group_id" {
  description = "Общая группа безопасности мастера и узлов."
  value       = yandex_vpc_security_group.k8s_main.id
}

output "k8s_master_security_group_id" {
  description = "Группа безопасности API мастера."
  value       = yandex_vpc_security_group.k8s_master.id
}

output "k8s_nodes_security_group_id" {
  description = "Группа безопасности узлов."
  value       = yandex_vpc_security_group.k8s_nodes.id
}

output "ingress_node_ports" {
  description = "NodePort ingress-контроллера Traefik, открытые из ingress_cidrs; должны совпадать с helm values."
  value = {
    http  = var.ingress_http_node_port
    https = var.ingress_https_node_port
  }
}

output "nat_gateway_id" {
  description = "ID NAT-шлюза."
  value       = yandex_vpc_gateway.nat.id
}
