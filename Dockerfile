# syntax=docker/dockerfile:1.7
#
# Многостадийная сборка всех Python-компонентов системы. Целевые образы:
#   api-onnx    — challenger: нейросеть в ONNX Runtime, без pandas/sklearn/torch;
#   api-sklearn — champion: пайплайн sklearn (GradientBoosting);
#   trainer     — окружение для переобучения (dvc repro), его запускает Airflow.
#
#   docker build --target api-onnx    -t credit-pd-api:onnx .
#   docker build --target api-sklearn -t credit-pd-api:sklearn .
#
# Модели в контекст сборки не копируются (models/ в .dockerignore): стадия
# models скачивает через DVC ровно те версии, что зафиксированы в dvc.lock.
# Так образ однозначно связан с коммитом, а не с тем, что лежит на диске.
# Без доступа к remote (или до публикации ветки dvc-storage) можно отдать
# локальный кэш DVC как отдельный контекст:
#   docker build --build-context dvc-cache=.dvc/cache --target api-onnx .

ARG PYTHON_IMAGE=python:3.11-slim

# Пустая стадия-заглушка: --build-context dvc-cache=... подменяет её.
FROM scratch AS dvc-cache

# --- Модели из DVC -----------------------------------------------------------
FROM ${PYTHON_IMAGE} AS models
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install dvc==3.67.1
WORKDIR /repo
COPY .dvc/config .dvc/config
COPY dvc.yaml dvc.lock params.yaml ./
# Внутри сборки нет .git, поэтому DVC работает в режиме без SCM.
RUN --mount=type=bind,from=dvc-cache,target=/mnt/dvc-cache \
    dvc config --local core.no_scm true \
    && if [ -d /mnt/dvc-cache/files ]; then \
         dvc remote add --local --force build-cache /mnt/dvc-cache \
         && dvc config --local core.remote build-cache; \
       fi \
    && dvc pull \
         models/model.joblib models/model_meta.json \
         models/nn/mlp.onnx models/nn/mlp_int8_dynamic.onnx

# --- Зависимости (виртуальные окружения копируются в финальные образы) -------
FROM ${PYTHON_IMAGE} AS deps-onnx
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
COPY requirements-serving.txt .
RUN /opt/venv/bin/pip install -r requirements-serving.txt

FROM deps-onnx AS deps-sklearn
COPY requirements-api.txt .
RUN /opt/venv/bin/pip install -r requirements-api.txt

# pip и setuptools в рантайме не нужны (≈28 МБ), удаляем их из копий venv.
FROM deps-onnx AS venv-onnx
RUN /opt/venv/bin/pip uninstall -y -q pip setuptools

FROM deps-sklearn AS venv-sklearn
RUN /opt/venv/bin/pip uninstall -y -q pip setuptools

# --- Общая основа для сервисов -----------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    LOG_FORMAT=json \
    METRICS_PORT=8001
# Фиксированный UID: в Kubernetes securityContext требует runAsNonRoot.
RUN useradd --create-home --uid 10001 appuser
# pip, setuptools и wheel базового образа в рантайме не нужны, а trivy
# находит в них уязвимости (wheel, вендоренный в setuptools jaraco.context).
RUN python -m pip uninstall -y -q pip setuptools wheel
WORKDIR /app
COPY params.yaml .
COPY src/__init__.py src/config.py src/
COPY src/api/ src/api/
# 8000 — API (наружу через Traefik), 8001 — метрики Prometheus (только внутри кластера).
EXPOSE 8000 8001
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
# Access-лог uvicorn выключен: каждую строку пишет middleware в JSON.
# Keep-alive дольше, чем Traefik держит простаивающее соединение с бэкендом
# (90 с): с умолчанием uvicorn в 5 с Traefik иногда отправлял запрос в уже
# закрываемое соединение и отдавал 502 (10 из 123 837 под нагрузкой в облаке).
CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", \
     "--timeout-keep-alive", "100"]

FROM runtime AS api-onnx
COPY --from=venv-onnx /opt/venv /opt/venv
COPY src/nn/__init__.py src/nn/runtime.py src/nn/
COPY --from=models /repo/models/nn/mlp.onnx /repo/models/nn/mlp_int8_dynamic.onnx models/nn/
# ORT по умолчанию создаёт потоки по числу ядер хоста, а не лимита пода;
# на одном vCPU это замедляло инференс примерно вчетверо (docs/benchmark.md).
ENV MODEL_BACKEND=onnx \
    ONNX_MODEL_PATH=/app/models/nn/mlp.onnx \
    ORT_THREADS=1
USER 10001

FROM runtime AS api-sklearn
COPY --from=venv-sklearn /opt/venv /opt/venv
# Пайплайн sklearn при распаковке ссылается на классы из src.features и src.models.
COPY src/features/ src/features/
COPY src/models/ src/models/
COPY --from=models /repo/models/model.joblib /repo/models/model_meta.json models/
ENV MODEL_BACKEND=sklearn \
    MODEL_PATH=/app/models/model.joblib
USER 10001

# --- Мониторинг дрифта -------------------------------------------------------
# Отдельное окружение: Evidently 0.7 несовместим с pandas 3 (requirements-monitoring.txt).
# Данные и модели монтируются или скачиваются при запуске задания (Airflow).
FROM ${PYTHON_IMAGE} AS drift-monitor
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 MPLCONFIGDIR=/tmp
WORKDIR /repo
COPY requirements-monitoring.txt .
# Как и в рантайме API, после установки убираем pip, setuptools и wheel.
RUN pip install -r requirements-monitoring.txt dvc==3.67.1 \
    && python -m pip uninstall -y -q pip setuptools wheel
RUN useradd --create-home --uid 10001 monitor
COPY --chown=10001 . .
USER 10001
RUN dvc config --local core.no_scm true
ENTRYPOINT ["python", "-m", "src.monitoring.evidently_report"]

# --- Переобучение ------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS trainer
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MLFLOW_DISABLE_AGENT_HINT=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /repo
COPY requirements-serving.txt requirements-api.txt requirements.txt ./
# CPU-сборка torch отдельной командой и только из индекса PyTorch
# (почему не --extra-index-url — см. requirements.txt).
RUN pip install --no-deps --index-url https://download.pytorch.org/whl/cpu \
        "$(grep '^torch==' requirements.txt)" \
    && pip install -r requirements.txt \
    && python -m pip uninstall -y -q pip setuptools wheel
RUN useradd --create-home --uid 10001 trainer
COPY --chown=10001 . .
USER 10001
RUN dvc config --local core.no_scm true
# Данные и модели подтягиваются при запуске (dvc pull), см. airflow/dags.
CMD ["dvc", "repro"]
