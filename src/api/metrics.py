"""Метрики Prometheus и структурные логи API.

Метрики отдаются на /metrics и собираются Prometheus (ServiceMonitor в
Kubernetes, static_configs в локальном docker compose). Технические метрики
(запросы, ошибки, задержка) нужны для алертов по SLO, модельные (распределение
PD, доля отказов) — чтобы видеть сдвиг скоров между версиями модели и во
времени, не дожидаясь офлайн-отчёта о дрифте.

Счётчики живут в памяти процесса, поэтому в Kubernetes под запускает один
воркер uvicorn, а масштабирование идёт числом реплик (HPA).
"""

import json
import logging
import time
import uuid

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.requests import Request
from starlette.responses import Response

REQUESTS = Counter(
    "http_requests_total",
    "HTTP-запросы к API",
    ["method", "handler", "status"],
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "Время обработки запроса",
    ["method", "handler"],
    # ONNX отвечает за доли миллисекунды, бустинг — за единицы, батч — дольше.
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5),
)
IN_PROGRESS = Gauge("http_requests_in_progress", "Запросы в обработке")

PREDICTIONS = Counter(
    "pd_predictions_total",
    "Число оценённых клиентов по версии модели и решению",
    ["model_version", "prediction"],
)
SCORES = Histogram(
    "pd_score",
    "Распределение предсказанной PD",
    ["model_version"],
    buckets=tuple(round(0.05 * i, 2) for i in range(1, 20)),
)
MODEL_INFO = Gauge(
    "pd_model_info",
    "Загруженная модель (значение всегда 1, информация в метках)",
    ["model_version", "backend"],
)
MODEL_LOADED = Gauge("pd_model_loaded", "1, если модель загружена")

# Служебные эндпоинты не логируем построчно: их дёргают пробы и Prometheus.
QUIET_PATHS = {"/metrics", "/health"}

access_log = logging.getLogger("credit_pd.access")


class JsonFormatter(logging.Formatter):
    """Одна JSON-строка на запись: Loki/Alloy разбирает поля без регулярок."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(getattr(record, "fields", {}))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(fmt: str = "json") -> None:
    handler = logging.StreamHandler()
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("credit_pd")
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    root.propagate = False


def route_template(request: Request) -> str:
    # Шаблон маршрута, а не сырой путь: иначе случайные URL от сканеров
    # раздули бы число временных рядов.
    route = request.scope.get("route")
    return getattr(route, "path", "other")


async def metrics_middleware(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    request.state.request_id = request_id
    start = time.perf_counter()
    IN_PROGRESS.inc()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
    finally:
        IN_PROGRESS.dec()
        elapsed = time.perf_counter() - start
        handler = route_template(request)
        if handler != "/metrics":
            REQUESTS.labels(request.method, handler, str(status)).inc()
            LATENCY.labels(request.method, handler).observe(elapsed)
        if request.url.path not in QUIET_PATHS:
            level = logging.ERROR if status >= 500 else logging.INFO
            access_log.log(
                level,
                "request",
                extra={
                    "fields": {
                        "request_id": request_id,
                        "method": request.method,
                        "path": handler,
                        "status": status,
                        "latency_ms": round(elapsed * 1000, 3),
                    }
                },
            )
    response.headers["X-Request-ID"] = request_id
    return response


def observe_predictions(model_version: str, probabilities, predictions) -> None:
    for proba, pred in zip(probabilities, predictions):
        SCORES.labels(model_version).observe(float(proba))
        PREDICTIONS.labels(model_version, str(int(pred))).inc()


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
