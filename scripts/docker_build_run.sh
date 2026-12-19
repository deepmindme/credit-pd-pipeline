#!/usr/bin/env bash
# Сборка Docker-образа, запуск контейнера и проверка, что API отвечает.
#
#   ./scripts/docker_build_run.sh          # собрать, запустить, проверить
#   ./scripts/docker_build_run.sh --stop   # остановить и удалить контейнер
set -euo pipefail

# Целевая стадия Dockerfile: api-sklearn (champion) или api-onnx (challenger).
TARGET="${TARGET:-api-sklearn}"
IMAGE="${IMAGE:-credit-pd-api:${TARGET#api-}}"
CONTAINER="${CONTAINER:-credit-pd-api}"
PORT="${PORT:-8000}"
URL="http://127.0.0.1:${PORT}"

cd "$(dirname "$0")/.."

if [[ "${1:-}" == "--stop" ]]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 && echo "Контейнер $CONTAINER удалён"
    exit 0
fi

# Модели образ берёт через DVC сам (стадия models). Если локальный кэш DVC
# есть, отдаём его сборке, чтобы не зависеть от сети и от того, опубликована
# ли уже ветка dvc-storage.
BUILD_ARGS=(--target "$TARGET" -t "$IMAGE")
if [[ -d .dvc/cache/files ]]; then
    BUILD_ARGS+=(--build-context dvc-cache=.dvc/cache)
fi

echo "==> Сборка образа $IMAGE (стадия $TARGET)"
docker build "${BUILD_ARGS[@]}" .

echo "==> Запуск контейнера $CONTAINER на порту $PORT"
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker run -d --name "$CONTAINER" -p "${PORT}:8000" "$IMAGE" >/dev/null

echo -n "==> Жду готовности API"
for _ in $(seq 1 30); do
    if curl -sf "$URL/health" >/dev/null; then
        echo " — готово"
        break
    fi
    echo -n "."
    sleep 1
done

curl -sf "$URL/health" || { echo; echo "API не поднялся, логи:"; docker logs "$CONTAINER"; exit 1; }
echo

echo "==> Пробный запрос к /predict"
curl -sf -X POST "$URL/predict" \
    -H "Content-Type: application/json" \
    -d @scripts/sample_request.json
echo
echo
echo "Swagger UI: $URL/docs"
echo "Остановить: ./scripts/docker_build_run.sh --stop"
