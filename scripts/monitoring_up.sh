#!/usr/bin/env bash
# Стек мониторинга в namespace monitoring: kube-prometheus-stack (Prometheus,
# Alertmanager, Grafana, node-exporter, kube-state-metrics), Loki, Alloy,
# Pushgateway, затем дашборды, правила Loki и приёмник алертов (monitoring/).
#
#   scripts/monitoring_up.sh
#   kubectl -n monitoring port-forward svc/kps-grafana 3000:80
#   # логин admin, пароль:
#   kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
set -euo pipefail
cd "$(dirname "$0")/.."

KPS_VERSION=96.9.0
LOKI_VERSION=7.7.0
ALLOY_VERSION=1.17.0
PUSHGATEWAY_VERSION=3.11.2

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
helm repo add grafana https://grafana.github.io/helm-charts >/dev/null
helm repo update prometheus-community grafana >/dev/null

kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
# Собственные ServiceMonitor стека тоже должны пройти селектор namespace.
kubectl label namespace monitoring credit-pd/monitoring=enabled --overwrite
# Пароль Grafana генерируется один раз и в git не попадает.
if ! kubectl -n monitoring get secret grafana-admin >/dev/null 2>&1; then
    kubectl -n monitoring create secret generic grafana-admin \
        --from-literal=admin-user=admin \
        --from-literal=admin-password="$(openssl rand -base64 18)"
fi

helm upgrade --install kps prometheus-community/kube-prometheus-stack -n monitoring \
    --version "$KPS_VERSION" -f monitoring/helm/kube-prometheus-stack.yaml --wait --timeout 10m
helm upgrade --install loki grafana/loki -n monitoring \
    --version "$LOKI_VERSION" -f monitoring/helm/loki.yaml --wait --timeout 10m
helm upgrade --install alloy grafana/alloy -n monitoring \
    --version "$ALLOY_VERSION" -f monitoring/helm/alloy.yaml --wait
helm upgrade --install pushgateway prometheus-community/prometheus-pushgateway -n monitoring \
    --version "$PUSHGATEWAY_VERSION" -f monitoring/helm/pushgateway.yaml --wait

kubectl apply -k monitoring
kubectl -n monitoring get pods
