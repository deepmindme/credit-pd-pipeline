locals {
  # Общий селектор для метрик Managed Kubernetes. Имена метрик и меток взяты из
  # справочника метрик сервиса (service=managed-kubernetes).
  k8s_selector = "folderId=\"${var.folder_id}\", service=\"managed-kubernetes\", cluster_id=\"${var.cluster_id}\""
  app_selector = "${local.k8s_selector}, namespace=\"${var.app_namespace}\""

  # Каждый график: заголовок, запрос, позиция на сетке шириной 24.
  charts = [
    {
      id    = "master-cpu"
      title = "Мастер: загрузка CPU, %"
      query = "\"master.cpu.utilization_percent\"{${local.k8s_selector}}"
      x     = 0
      y     = 0
    },
    {
      id    = "master-memory"
      title = "Мастер: загрузка памяти, %"
      query = "\"master.memory.utilization_percent\"{${local.k8s_selector}}"
      x     = 12
      y     = 0
    },
    {
      id    = "node-memory"
      title = "Узлы: working set памяти, байт"
      query = "\"node.memory.working_set_bytes\"{${local.k8s_selector}, node=\"*\"}"
      x     = 0
      y     = 8
    },
    {
      id    = "app-cpu-limit"
      title = "Приложение: использование лимита CPU, %"
      query = "\"container.cpu.limit_utilization\"{${local.app_selector}, pod=\"*\", container=\"*\"}"
      x     = 12
      y     = 8
    },
    {
      id    = "app-memory-limit"
      title = "Приложение: использование лимита памяти, %"
      query = "\"container.memory.limit_utilization\"{${local.app_selector}, pod=\"*\", container=\"*\"}"
      x     = 0
      y     = 16
    },
    {
      id    = "app-restarts"
      title = "Приложение: перезапуски контейнеров"
      query = "non_negative_derivative(\"container.restart_count\"{${local.app_selector}, pod=\"*\", container=\"*\"})"
      x     = 12
      y     = 16
    },
  ]
}

# Лог-группу Cloud Logging модуль не создаёт: сервис выведен из эксплуатации и
# заменён Monium, а в провайдере 0.248.0 master_logging.log_group_id объявлен
# устаревшим. Логи мастера уходят в Monium каталога (см. модуль kubernetes),
# срок их хранения задаёт сам Monium, а не Terraform.

# Инфраструктурный дашборд: состояние мастера и потребление ресурсов подами
# приложения. Прикладные метрики (латентность, PD, дрифт) смотрим в Grafana.
resource "yandex_monitoring_dashboard" "k8s" {
  count = var.create_dashboard ? 1 : 0

  name        = "${var.name_prefix}-k8s"
  title       = "${var.name_prefix}: кластер Kubernetes"
  description = "Мастер, узлы и поды namespace ${var.app_namespace}"
  labels      = var.labels

  dynamic "widgets" {
    for_each = local.charts
    content {
      chart {
        chart_id       = widgets.value.id
        title          = widgets.value.title
        display_legend = true

        queries {
          target {
            query     = widgets.value.query
            text_mode = true
          }
        }

        visualization_settings {
          type = "VISUALIZATION_TYPE_LINE"
        }
      }

      position {
        x = widgets.value.x
        y = widgets.value.y
        w = 12
        h = 8
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.cluster_id != ""
      error_message = "Для дашборда нужен cluster_id."
    }
  }
}
