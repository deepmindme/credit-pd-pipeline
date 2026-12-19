import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from src.api.app import app
from src.api.schemas import EXAMPLE_CLIENT


@pytest.fixture
def client(model_path, monkeypatch):
    monkeypatch.setenv("MODEL_PATH", str(model_path))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client_without_model(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_PATH", str(tmp_path / "missing.joblib"))
    with TestClient(app) as test_client:
        yield test_client


def test_root(client):
    assert client.get("/").status_code == 200


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["model_loaded"] is True
    assert body["model_version"] == "test_model-v1"
    assert 0 < body["threshold"] < 1


def test_predict_returns_class_and_probability(client):
    response = client.post("/predict", json=EXAMPLE_CLIENT)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"default_prediction", "default_probability", "threshold", "model_version"}
    assert 0 <= body["default_probability"] <= 1
    assert body["default_prediction"] == int(body["default_probability"] >= body["threshold"])
    assert body["model_version"] == "test_model-v1"


@pytest.mark.parametrize(
    "field, value",
    [
        ("AGE", 12),
        ("SEX", 5),
        ("PAY_0", 11),
        ("PAY_AMT1", -1),
        ("LIMIT_BAL", 0),
        ("BILL_AMT3", 9_000_000),
        ("AGE", "old"),
    ],
)
def test_invalid_input_is_rejected(client, field, value):
    response = client.post("/predict", json={**EXAMPLE_CLIENT, field: value})
    assert response.status_code == 422


def test_missing_field_is_rejected(client):
    payload = {k: v for k, v in EXAMPLE_CLIENT.items() if k != "PAY_AMT6"}
    assert client.post("/predict", json=payload).status_code == 422


def test_batch_prediction(client):
    late_payer = {**EXAMPLE_CLIENT, "PAY_0": 3, "PAY_2": 3}
    response = client.post("/predict/batch", json={"clients": [EXAMPLE_CLIENT, late_payer]})
    assert response.status_code == 200
    body = response.json()
    assert body["model_version"] == "test_model-v1"
    assert len(body["predictions"]) == 2


def test_empty_batch_is_rejected(client):
    assert client.post("/predict/batch", json={"clients": []}).status_code == 422


def test_service_without_model(client_without_model):
    health = client_without_model.get("/health")
    assert health.status_code == 503
    assert health.json()["model_loaded"] is False
    assert client_without_model.post("/predict", json=EXAMPLE_CLIENT).status_code == 503


def test_metrics_count_predictions(client):
    client.post("/predict", json=EXAMPLE_CLIENT)
    text = generate_latest().decode()
    assert 'pd_predictions_total{model_version="test_model-v1"' in text
    assert 'http_requests_total{handler="/predict",method="POST",status="200"}' in text
    assert "pd_model_loaded 1.0" in text


def test_request_id_is_returned(client):
    response = client.post("/predict", json=EXAMPLE_CLIENT, headers={"X-Request-ID": "abc-1"})
    assert response.headers["X-Request-ID"] == "abc-1"
    assert client.get("/health").headers["X-Request-ID"]


def test_api_key_is_checked(client, monkeypatch):
    monkeypatch.setenv("API_KEY", "secret-key")
    assert client.post("/predict", json=EXAMPLE_CLIENT).status_code == 401
    wrong = client.post("/predict", json=EXAMPLE_CLIENT, headers={"X-API-Key": "nope"})
    assert wrong.status_code == 401
    ok = client.post("/predict", json=EXAMPLE_CLIENT, headers={"X-API-Key": "secret-key"})
    assert ok.status_code == 200
    # Служебные эндпоинты доступны без ключа: их дёргают пробы и Prometheus.
    assert client.get("/health").status_code == 200


def test_metrics_are_not_served_on_public_port(client):
    # Порт 8000 открыт через Traefik; метрики живут на отдельном METRICS_PORT.
    assert client.get("/metrics").status_code == 404


def test_onnx_path_does_not_import_pandas():
    # Образ api-onnx собирается без pandas и sklearn, поэтому модули, через
    # которые проходит ONNX-бэкенд, не должны тянуть их при импорте.
    code = (
        "import sys; import src.api.app, src.nn.runtime; "
        "bad = {'pandas', 'sklearn', 'torch'} & set(sys.modules); "
        "assert not bad, bad"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
