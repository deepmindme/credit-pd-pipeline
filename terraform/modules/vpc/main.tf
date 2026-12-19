locals {
  # Диапазоны, из которых приходят проверки состояния сетевого балансировщика
  # Yandex Cloud. Без них балансировщик считает узлы недоступными.
  healthcheck_cidrs = ["198.18.235.0/24", "198.18.248.0/24"]

  # Частные диапазоны: из них облако проверяет доступность узлов по ICMP.
  private_cidrs = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]

  subnet_cidrs = values(var.subnets)

  # Если nodeport_cidrs не задан, NodePort доступен только изнутри VPC.
  nodeport_cidrs = length(var.nodeport_cidrs) > 0 ? var.nodeport_cidrs : local.subnet_cidrs
}

resource "yandex_vpc_network" "this" {
  name        = "${var.name_prefix}-net"
  description = "Сеть кластера Kubernetes и сервисов скоринга"
  labels      = var.labels
}

# Группа безопасности по умолчанию в новой сети разрешает весь трафик внутри себя
# и любой исходящий. Её получает любой ресурс без явных групп, поэтому оставляю
# её пустой: всё, что нужно кластеру, описано в группах ниже.
resource "yandex_vpc_default_security_group" "this" {
  network_id  = yandex_vpc_network.this.id
  description = "Пустая группа по умолчанию: трафик разрешается только явными группами"
  labels      = var.labels
}

# Узлы создаются без публичных адресов, а образы из GHCR и пакеты всё равно нужно
# скачивать. NAT-шлюз даёт выход в интернет, не открывая узлы снаружи.
resource "yandex_vpc_gateway" "nat" {
  name   = "${var.name_prefix}-nat"
  labels = var.labels

  shared_egress_gateway {}
}

resource "yandex_vpc_route_table" "nat" {
  name       = "${var.name_prefix}-rt-nat"
  network_id = yandex_vpc_network.this.id
  labels     = var.labels

  static_route {
    destination_prefix = "0.0.0.0/0"
    gateway_id         = yandex_vpc_gateway.nat.id
  }
}

resource "yandex_vpc_subnet" "this" {
  for_each = var.subnets

  name           = "${var.name_prefix}-${each.key}"
  zone           = each.key
  network_id     = yandex_vpc_network.this.id
  v4_cidr_blocks = [each.value]
  route_table_id = yandex_vpc_route_table.nat.id
  labels         = var.labels
}

# Общая группа для мастера и узлов: служебный трафик между ними и проверки
# состояния. Структура правил взята из рекомендаций документации Managed Kubernetes.
resource "yandex_vpc_security_group" "k8s_main" {
  name        = "${var.name_prefix}-k8s-main"
  description = "Служебный трафик мастера и узлов, проверки балансировщика"
  network_id  = yandex_vpc_network.this.id
  labels      = var.labels

  ingress {
    description    = "Проверки состояния сетевого балансировщика"
    protocol       = "TCP"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = local.healthcheck_cidrs
  }

  ingress {
    description       = "Трафик между мастером и узлами внутри группы"
    protocol          = "ANY"
    from_port         = 0
    to_port           = 65535
    predefined_target = "self_security_group"
  }

  ingress {
    description    = "ICMP из частных подсетей: проверка доступности узлов"
    protocol       = "ICMP"
    v4_cidr_blocks = local.private_cidrs
  }

  egress {
    description       = "Трафик между мастером и узлами внутри группы"
    protocol          = "ANY"
    from_port         = 0
    to_port           = 65535
    predefined_target = "self_security_group"
  }

  # С Calico мастер ходит к подам напрямую (admission webhooks, kubectl exec/logs через
  # прокси), поэтому ему нужен исходящий трафик в CIDR подов.
  egress {
    description    = "Мастер к подам (webhooks)"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = [var.cluster_ipv4_range]
  }
}

# Доступ к API мастера только с перечисленных адресов, а не из всего интернета.
resource "yandex_vpc_security_group" "k8s_master" {
  name        = "${var.name_prefix}-k8s-master"
  description = "Доступ к API Kubernetes"
  network_id  = yandex_vpc_network.this.id
  labels      = var.labels

  ingress {
    description    = "API Kubernetes (kubectl, CI)"
    protocol       = "TCP"
    port           = 443
    v4_cidr_blocks = var.allowed_cidrs
  }

  ingress {
    description    = "API Kubernetes, альтернативный порт"
    protocol       = "TCP"
    port           = 6443
    v4_cidr_blocks = var.allowed_cidrs
  }

  egress {
    description    = "Мастер к metrics-server"
    protocol       = "TCP"
    port           = 4443
    v4_cidr_blocks = [var.cluster_ipv4_range]
  }

  # NTP-серверы внешние, поэтому назначение 0.0.0.0/0, но только UDP/123.
  egress {
    description    = "Синхронизация времени (NTP)"
    protocol       = "UDP"
    port           = 123
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "yandex_vpc_security_group" "k8s_nodes" {
  name        = "${var.name_prefix}-k8s-nodes"
  description = "Трафик подов и сервисов, NodePort, вход Traefik, выход через NAT"
  network_id  = yandex_vpc_network.this.id
  labels      = var.labels

  ingress {
    description    = "Трафик между подами и сервисами"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = [var.cluster_ipv4_range, var.service_ipv4_range]
  }

  ingress {
    description    = "NodePort-сервисы, кроме портов Traefik"
    protocol       = "TCP"
    from_port      = 30000
    to_port        = 32767
    v4_cidr_blocks = local.nodeport_cidrs
  }

  # Вход в кластер — ingress-контроллер Traefik за сетевым балансировщиком
  # (Service типа LoadBalancer). NLB не терминирует соединения и сохраняет IP
  # клиента, поэтому
  # трафик приходит на NodePort контроллера с адресов из интернета. Открываются
  # только два зафиксированных порта контроллера, остальной диапазон NodePort
  # закрыт правилом выше.
  ingress {
    description    = "Traefik HTTP через NLB"
    protocol       = "TCP"
    port           = var.ingress_http_node_port
    v4_cidr_blocks = var.ingress_cidrs
  }

  ingress {
    description    = "Traefik HTTPS через NLB"
    protocol       = "TCP"
    port           = var.ingress_https_node_port
    v4_cidr_blocks = var.ingress_cidrs
  }

  # Проверки NLB уже разрешены в k8s-main; здесь они продублированы явно, чтобы
  # правила входа ingress-контроллера были видны в одном месте.
  ingress {
    description    = "Проверки состояния NLB на HTTP-порт Traefik"
    protocol       = "TCP"
    port           = var.ingress_http_node_port
    v4_cidr_blocks = local.healthcheck_cidrs
  }

  ingress {
    description    = "Проверки состояния NLB на HTTPS-порт Traefik"
    protocol       = "TCP"
    port           = var.ingress_https_node_port
    v4_cidr_blocks = local.healthcheck_cidrs
  }

  # Узлам нужен выход наружу: образы из GHCR и Container Registry, бакеты Object
  # Storage, API облака. Публичных адресов у узлов нет, трафик идёт через NAT.
  egress {
    description    = "Исходящий трафик узлов через NAT"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = ["0.0.0.0/0"]
  }

  # Ссылки на другие переменные в validation появились только в Terraform 1.9,
  # поэтому проверка сделана предусловием.
  lifecycle {
    precondition {
      condition     = var.ingress_http_node_port != var.ingress_https_node_port
      error_message = "NodePort HTTP и HTTPS для Traefik должны различаться."
    }
  }
}
