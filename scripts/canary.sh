#!/usr/bin/env bash
# Canary-выкатка challenger с автоматическим откатом.
#
#   scripts/canary.sh staging
#
# Доля трафика challenger в HTTPRoute поднимается по шагам (STEPS). После
# каждого шага скрипт ждёт PAUSE секунд и спрашивает у Prometheus долю
# ответов 5xx и p95 задержки /predict именно у challenger. Если хоть один
# порог превышен — вес challenger сбрасывается в 0 (откат) и код возврата 1.
# Пройдены все шаги — challenger обслуживает 100 % трафика; дальше его
# делают champion (образ и alias в MLflow), см. docs/drift_and_ab.md.
#
# Переменные: PROM_URL (http://127.0.0.1:9090), STEPS ("10 25 50 100"),
# PAUSE (60), MAX_ERROR_RATIO (0.01), MAX_P95_SECONDS (0.1),
# MIN_REQUESTS (50) — меньше запросов за шаг означает, что проверять нечего.
set -euo pipefail

ENV_NAME="${1:?укажите окружение: staging | prod}"
case "$ENV_NAME" in
    staging) NAMESPACE=credit-pd-staging ;;
    prod) NAMESPACE=credit-pd ;;
    *) echo "Неизвестное окружение $ENV_NAME"; exit 2 ;;
esac
PROM_URL="${PROM_URL:-http://127.0.0.1:9090}"
STEPS="${STEPS:-10 25 50 100}"
PAUSE="${PAUSE:-60}"
MAX_ERROR_RATIO="${MAX_ERROR_RATIO:-0.01}"
MAX_P95_SECONDS="${MAX_P95_SECONDS:-0.1}"
MIN_REQUESTS="${MIN_REQUESTS:-50}"
ROUTE=credit-pd-api
JOB=credit-pd-api-challenger
WINDOW="${PAUSE}s"

set_weight() {
    local challenger="$1" champion=$((100 - $1))
    kubectl -n "$NAMESPACE" patch httproute "$ROUTE" --type=json -p "[
        {\"op\": \"replace\", \"path\": \"/spec/rules/2/backendRefs/0/weight\", \"value\": $champion},
        {\"op\": \"replace\", \"path\": \"/spec/rules/2/backendRefs/1/weight\", \"value\": $challenger}
    ]" >/dev/null
    echo "==> вес: champion $champion / challenger $challenger"
}

# Значение скалярного запроса PromQL (пустой результат -> 0).
prom() {
    curl -sf -G "$PROM_URL/api/v1/query" --data-urlencode "query=$1" | python3 -c '
import json, sys
result = json.load(sys.stdin)["data"]["result"]
value = float(result[0]["value"][1]) if result else 0.0
print("0" if value != value else value)'
}

rollback() {
    echo "==> $1 — откат: challenger получает 0 % трафика"
    set_weight 0
    exit 1
}

SEL="namespace=\"$NAMESPACE\", job=\"$JOB\""
for weight in $STEPS; do
    set_weight "$weight"
    sleep "$PAUSE"
    requests=$(prom "sum(increase(http_requests_total{$SEL, handler=\"/predict\"}[$WINDOW]))")
    errors=$(prom "sum(rate(http_requests_total{$SEL, status=~\"5..\"}[$WINDOW])) / sum(rate(http_requests_total{$SEL}[$WINDOW]))")
    p95=$(prom "histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{$SEL, handler=\"/predict\"}[$WINDOW])))")
    printf '    запросов к challenger: %.0f, доля 5xx: %.4f, p95: %.4f с\n' "$requests" "$errors" "$p95"
    python3 -c "import sys; sys.exit(0 if $requests >= $MIN_REQUESTS else 1)" \
        || rollback "слишком мало запросов ($requests < $MIN_REQUESTS), качество не проверить"
    python3 -c "import sys; sys.exit(0 if $errors <= $MAX_ERROR_RATIO else 1)" \
        || rollback "доля 5xx $errors выше $MAX_ERROR_RATIO"
    python3 -c "import sys; sys.exit(0 if $p95 <= $MAX_P95_SECONDS else 1)" \
        || rollback "p95 $p95 с выше $MAX_P95_SECONDS с"
done
echo "==> canary пройден: challenger обслуживает 100 % трафика"
