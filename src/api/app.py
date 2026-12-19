"""REST API для PD-модели.

Локально: uvicorn src.api.app:app --reload
Документация Swagger: http://127.0.0.1:8000/docs

Настройка через переменные окружения (в Kubernetes — ConfigMap и Secret):
  MODEL_BACKEND=sklearn (по умолчанию) — пайплайн sklearn из MODEL_PATH;
  MODEL_BACKEND=onnx — нейросеть в ONNX Runtime из ONNX_MODEL_PATH;
  API_KEY — если задан, /predict* требуют заголовок X-API-Key;
  LOG_FORMAT=json|text — формат логов (json удобен для Loki);
  METRICS_PORT — порт с метриками Prometheus (в образе 8001; не задан — не поднимается).

ONNX-бэкенд не импортирует ни pandas, ни sklearn: признаки собираются в
numpy-матрицу прямо из pydantic-моделей. За счёт этого образ api-onnx
обходится без тяжёлых зависимостей (см. Dockerfile).
"""

import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response

from src.api import metrics
from src.api.schemas import (
    BatchRequest,
    BatchResponse,
    ClientFeatures,
    HealthResponse,
    PredictionResponse,
)
from src.config import RAW_FEATURES, resolve

logger = logging.getLogger("credit_pd.api")

DEFAULT_MODEL_PATH = resolve("models/model.joblib")


def load_configured_model():
    backend = os.getenv("MODEL_BACKEND", "sklearn")
    if backend == "onnx":
        from src.nn.runtime import DEFAULT_ONNX_PATH, load_onnx_model

        path = Path(os.getenv("ONNX_MODEL_PATH", DEFAULT_ONNX_PATH))
        return load_onnx_model(path), path, backend
    if backend != "sklearn":
        raise ValueError(f"Неизвестный MODEL_BACKEND: {backend}")
    # Импорт здесь, чтобы образу с ONNX не были нужны sklearn и pandas.
    from src.models.predict import load_model

    path = Path(os.getenv("MODEL_PATH", DEFAULT_MODEL_PATH))
    return load_model(path), path, backend


def model_version(model) -> str:
    meta = model.meta
    if not meta:
        return "unknown"
    if "variant" in meta:  # ONNX: mlp_fe-fp32, mlp_fe-int8_dynamic, ...
        return f"{meta.get('experiment')}-{meta['variant']}"
    return f"{meta.get('experiment')}-v{meta.get('registered_version')}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    metrics.setup_logging(os.getenv("LOG_FORMAT", "json"))
    if os.getenv("METRICS_PORT"):
        metrics.start_metrics_server(int(os.environ["METRICS_PORT"]))
    app.state.model, app.state.version = None, None
    try:
        model, model_path, backend = load_configured_model()
    except FileNotFoundError as err:
        # Сервис всё равно поднимается: /health честно покажет, что модели нет,
        # а /predict вернёт 503 вместо падения контейнера.
        logger.error("Файл модели не найден: %s (выполните dvc pull)", err.filename or err)
        metrics.MODEL_LOADED.set(0)
    else:
        app.state.model, app.state.version = model, model_version(model)
        metrics.MODEL_LOADED.set(1)
        metrics.MODEL_INFO.labels(app.state.version, backend).set(1)
        logger.info("Модель %s загружена из %s", app.state.version, model_path)
    yield


app = FastAPI(
    title="Credit Default PD API",
    description="Оценка вероятности дефолта клиента кредитной карты в следующем месяце.",
    version="1.1.0",
    lifespan=lifespan,
)
app.middleware("http")(metrics.metrics_middleware)


def get_model(request: Request):
    model = request.app.state.model
    if model is None:
        raise HTTPException(status_code=503, detail="Модель не загружена")
    return model


def check_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("API_KEY")
    if not expected:
        return
    # compare_digest — сравнение за постоянное время, без утечки по таймингу.
    if x_api_key is None or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий X-API-Key")


def features_matrix(clients: list[ClientFeatures]) -> np.ndarray:
    return np.array(
        [[getattr(c, name) for name in RAW_FEATURES] for c in clients], dtype=np.float32
    )


def predict_proba(model, clients: list[ClientFeatures]) -> np.ndarray:
    if hasattr(model, "predict_features"):  # ONNX: матрица [n, 23] без pandas
        return model.predict_features(features_matrix(clients))
    import pandas as pd

    return model.predict_proba(pd.DataFrame([c.model_dump() for c in clients]))


def score(request: Request, clients: list[ClientFeatures]) -> list[PredictionResponse]:
    model = get_model(request)
    version = request.app.state.version
    proba = np.asarray(predict_proba(model, clients), dtype=float)
    labels = (proba >= model.threshold).astype(int)
    metrics.observe_predictions(version, proba, labels)
    # Отдельная запись на каждое обращение к модели: по ней в Loki считаются
    # объёмы и средняя PD по версиям без доступа к Prometheus.
    logger.info(
        "prediction",
        extra={
            "fields": {
                "request_id": request.state.request_id,
                "model_version": version,
                "n_clients": len(clients),
                "mean_pd": round(float(proba.mean()), 4),
                "n_default": int(labels.sum()),
            }
        },
    )
    return [
        PredictionResponse(
            default_prediction=int(label),
            default_probability=round(float(p), 6),
            threshold=round(model.threshold, 6),
            model_version=version,
        )
        for p, label in zip(proba, labels)
    ]


@app.get("/")
def read_root() -> dict:
    return {"message": "Credit Default Prediction API is alive!", "docs": "/docs"}


@app.get("/health", response_model=HealthResponse)
def health(request: Request, response: Response) -> HealthResponse:
    model = request.app.state.model
    if model is None:
        # 503, чтобы readiness-проба и HEALTHCHECK не считали сервис готовым.
        response.status_code = 503
        return HealthResponse(status="degraded", model_loaded=False)
    return HealthResponse(
        status="ok",
        model_loaded=True,
        model_version=request.app.state.version,
        threshold=model.threshold,
    )


@app.post("/predict", response_model=PredictionResponse, dependencies=[Depends(check_api_key)])
def predict(client: ClientFeatures, request: Request) -> PredictionResponse:
    return score(request, [client])[0]


@app.post("/predict/batch", response_model=BatchResponse, dependencies=[Depends(check_api_key)])
def predict_batch(batch: BatchRequest, request: Request) -> BatchResponse:
    predictions = score(request, batch.clients)
    return BatchResponse(model_version=request.app.state.version, predictions=predictions)
