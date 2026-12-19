#!/usr/bin/env bash
# Локальный стенд в kind: кластер из трёх узлов, Gateway API, Traefik,
# metrics-server, сборка образов и деплой overlay staging.
#
#   scripts/kind_up.sh            # поднять всё
#   scripts/kind_up.sh --down     # удалить кластер
#
# Тот же сценарий выполняет CI в job deploy-staging. Нужны docker, kind,
# kubectl и helm. Приложение доступно на http://127.0.0.1:8080:
#   curl -H 'Host: api.staging.credit-pd.local' http://127.0.0.1:8080/health
set -euo pipefail

CLUSTER=credit-pd
TAG="${TAG:-local}"
REGISTRY=ghcr.io/deepmindme/credit-pd-pipeline
GATEWAY_API_VERSION=v1.7.1
TRAEFIK_CHART_VERSION=43.3.1
METRICS_SERVER_CHART_VERSION=3.14.0

cd "$(dirname "$0")/.."

if [[ "${1:-}" == "--down" ]]; then
    kind delete cluster --name "$CLUSTER"
    exit 0
fi

if ! grep -qx "$CLUSTER" <<< "$(kind get clusters)"; then
    kind create cluster --config k8s/kind/cluster.yaml
fi

echo "==> CRD Gateway API $GATEWAY_API_VERSION"
kubectl apply --server-side -f \
    "https://github.com/kubernetes-sigs/gateway-api/releases/download/$GATEWAY_API_VERSION/standard-install.yaml"

echo "==> Traefik и metrics-server"
helm repo add traefik https://traefik.github.io/charts >/dev/null
helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ >/dev/null
helm repo update traefik metrics-server >/dev/null
# В kind нет облачного балансировщика: Service типа NodePort, порты
# 30080/30443 проброшены на хост в k8s/kind/cluster.yaml.
helm upgrade --install traefik traefik/traefik -n traefik --create-namespace \
    --version "$TRAEFIK_CHART_VERSION" -f k8s/platform/traefik-values.yaml \
    --set service.spec.type=NodePort --set deployment.replicas=1 --wait
# У kubelet в kind самоподписанный сертификат, поэтому флаг только здесь.
helm upgrade --install metrics-server metrics-server/metrics-server -n kube-system \
    --version "$METRICS_SERVER_CHART_VERSION" --set 'args={--kubelet-insecure-tls}' --wait

echo "==> Сборка образов (модели из локального кэша DVC)"
docker build --build-context dvc-cache=.dvc/cache --target api-sklearn -t "$REGISTRY/api-sklearn:$TAG" .
docker build --build-context dvc-cache=.dvc/cache --target api-onnx -t "$REGISTRY/api-onnx:$TAG" .
docker build -t "$REGISTRY/frontend:$TAG" frontend/
kind load docker-image --name "$CLUSTER" \
    "$REGISTRY/api-sklearn:$TAG" "$REGISTRY/api-onnx:$TAG" "$REGISTRY/frontend:$TAG"

API_KEY="${API_KEY:-local-dev-key}" FRONTEND_PASSWORD="${FRONTEND_PASSWORD:-local-dev-password}" \
    scripts/deploy.sh staging "$TAG"
