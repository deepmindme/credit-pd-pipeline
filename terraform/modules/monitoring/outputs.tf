output "dashboard_id" {
  description = "ID дашборда или null, если он не создавался."
  value       = one(yandex_monitoring_dashboard.k8s[*].id)
}
