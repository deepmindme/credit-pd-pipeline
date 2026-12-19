#!/usr/bin/env bash
# Деплой приложения в Kubernetes с проверкой и автоматическим откатом.
#
#   scripts/deploy.sh staging <tag>      # tag — тег образов в GHCR (SHA коммита)
#
# Шаги: собрать overlay с нужным тегом -> kubectl apply -> дождаться
# rollout всех Deployment -> smoke-тест через Traefik (обе модели) ->
# при любой ошибке kubectl rollout undo и код возврата 1.
#
# Переменные окружения:
#   API_KEY       — ключ API; если задан, из него создаётся secrets.env overlay;
#   FRONTEND_USER / FRONTEND_PASSWORD — учётка basicAuth фронтенда; если заданы,
#                   из них создаётся frontend-users.htpasswd overlay;
#   INGRESS_URL   — адрес Traefik (по умолчанию http://127.0.0.1:8080, kind);
#   ROLLOUT_TIMEOUT — сколько ждать rollout каждого Deployment (180s).
set -euo pipefail

ENV_NAME="${1:?укажите окружение: staging | prod}"
TAG="${2:?укажите тег образов}"
INGRESS_URL="${INGRESS_URL:-http://127.0.0.1:8080}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-180s}"

cd "$(dirname "$0")/.."
OVERLAY="k8s/overlays/$ENV_NAME"
[[ -d "$OVERLAY" ]] || { echo "Нет overlay $OVERLAY"; exit 2; }

case "$ENV_NAME" in
    staging) NAMESPACE=credit-pd-staging; API_HOST=api.staging.credit-pd.local ;;
    prod) NAMESPACE=credit-pd; API_HOST=api.credit-pd.example.com ;;
esac
DEPLOYMENTS=(credit-pd-api credit-pd-api-challenger credit-pd-frontend)

# Манифесты копируются во временный каталог, тег подставляется в копию:
# рабочая копия репозитория не меняется.
WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT
cp -R k8s "$WORKDIR/"
if [[ -n "${API_KEY:-}" ]]; then
    printf 'API_KEY=%s\n' "$API_KEY" > "$WORKDIR/$OVERLAY/secrets.env"
fi
if [[ -n "${FRONTEND_PASSWORD:-}" ]]; then
    # APR1 (MD5-crypt) из openssl понимает Traefik; htpasswd в раннере CI нет.
    printf '%s:%s\n' "${FRONTEND_USER:-officer}" "$(openssl passwd -apr1 "$FRONTEND_PASSWORD")" \
        > "$WORKDIR/$OVERLAY/frontend-users.htpasswd"
fi
for f in secrets.env frontend-users.htpasswd; do
    [[ -f "$WORKDIR/$OVERLAY/$f" ]] || {
        echo "Нет $OVERLAY/$f (или задайте API_KEY / FRONTEND_PASSWORD)"; exit 2;
    }
done
sed -i.orig "s/newTag: latest/newTag: $TAG/" "$WORKDIR/$OVERLAY/kustomization.yaml"
API_KEY_VALUE="$(sed -n 's/^API_KEY=//p' "$WORKDIR/$OVERLAY/secrets.env")"

rollback() {
    echo "==> Ошибка, откатываю Deployment в $NAMESPACE"
    for d in "${DEPLOYMENTS[@]}"; do
        kubectl -n "$NAMESPACE" rollout undo "deployment/$d" || true
    done
    for d in "${DEPLOYMENTS[@]}"; do
        kubectl -n "$NAMESPACE" rollout status "deployment/$d" --timeout="$ROLLOUT_TIMEOUT" || true
    done
    kubectl -n "$NAMESPACE" get pods -o wide || true
    exit 1
}

echo "==> Применяю $OVERLAY с тегом $TAG"
kubectl apply -k "$WORKDIR/$OVERLAY"

echo "==> Жду rollout"
for d in "${DEPLOYMENTS[@]}"; do
    kubectl -n "$NAMESPACE" rollout status "deployment/$d" --timeout="$ROLLOUT_TIMEOUT" || rollback
done

echo "==> Smoke-тест через $INGRESS_URL (Host: $API_HOST)"
smoke() {
    local model="$1" body
    body=$(curl -sf --retry 5 --retry-delay 2 --retry-all-errors \
        -H "Host: $API_HOST" -H "X-Model: $model" -H "X-API-Key: $API_KEY_VALUE" \
        -H "Content-Type: application/json" \
        -d @scripts/sample_request.json "$INGRESS_URL/predict") || return 1
    echo "  $model: $body"
    python3 - "$body" <<'EOF'
import json, sys
body = json.loads(sys.argv[1])
assert body["default_prediction"] in (0, 1)
assert 0 <= body["default_probability"] <= 1
EOF
}
smoke champion || rollback
smoke challenger || rollback

echo "==> Готово: $ENV_NAME, образы :$TAG"
kubectl -n "$NAMESPACE" get deploy,hpa,httproute,ingress
