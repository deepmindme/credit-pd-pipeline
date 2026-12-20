import numpy as np
import onnx
import pytest
import torch
from fastapi.testclient import TestClient

from src.api.app import app
from src.api.schemas import EXAMPLE_CLIENT
from src.config import RAW_FEATURES, RAW_TARGET, load_params
from src.nn.encoder import RawFeatureEncoder
from src.nn.export_onnx import export_to_onnx
from src.nn.model import CreditMLP, TrainConfig, fit_mlp, fuse_for_inference, predict_proba
from src.nn.optimize import prune_neurons, quantize_dynamic_int8
from src.nn.preprocessing import create_nn_preprocessor, transform
from src.nn.runtime import load_onnx_model
from src.nn.train import f1_optimal_threshold, grid_configs
from src.nn.validate_onnx import validate
from tests.conftest import make_raw_frame

THRESHOLD = 0.3


@pytest.fixture(scope="module")
def data():
    df = make_raw_frame(n=800, seed=3)
    return df[RAW_FEATURES], df[RAW_TARGET].to_numpy()


@pytest.fixture(scope="module")
def trained(data):
    """Маленькая сеть, обученная тем же кодом, что и в стадии train_nn."""
    X, y = data
    preprocessor = create_nn_preprocessor(log_amounts=True).fit(X[:600])
    # Данных мало, поэтому шаг больше, чем в params.yaml, иначе сеть не успевает
    # выучить даже простую зависимость от PAY_0.
    cfg = TrainConfig(hidden=(16, 8), dropout=0.1, lr=0.01, max_epochs=40, patience=10)
    model, history = fit_mlp(
        transform(preprocessor, X[:600]),
        y[:600],
        transform(preprocessor, X[600:]),
        y[600:],
        cfg,
        seed=0,
    )
    return preprocessor, model, history


@pytest.fixture(scope="module")
def onnx_path(trained, tmp_path_factory):
    preprocessor, model, _ = trained
    path = tmp_path_factory.mktemp("onnx") / "mlp.onnx"
    meta = {"experiment": "test_mlp", "variant": "fp32", "threshold": THRESHOLD}
    export_to_onnx(model, preprocessor, path, meta)
    return path


def test_fused_network_matches_original(trained):
    _, model, _ = trained
    x = torch.randn(50, model.n_features)
    with torch.no_grad():
        expected = torch.sigmoid(model(x))
        got = fuse_for_inference(model)(x)
    assert got.shape == (50,)
    assert torch.allclose(expected, got, atol=1e-6)


def test_training_learns_signal(trained):
    _, _, history = trained
    assert max(h["val_roc_auc"] for h in history) > 0.6


def test_encoder_matches_sklearn_including_edge_cases(trained, data):
    preprocessor, _, _ = trained
    X = data[0].copy()
    # Незнакомые и недокументированные коды, возраст вне бинов, нулевой долг.
    X.iloc[0, X.columns.get_loc("EDUCATION")] = 6
    X.iloc[1, X.columns.get_loc("MARRIAGE")] = 0
    X.iloc[2, X.columns.get_loc("SEX")] = 3
    X.iloc[3, X.columns.get_loc("AGE")] = 19
    X.iloc[4, X.columns.get_loc("AGE")] = 101
    X.iloc[5, X.columns.get_loc("AGE")] = 25
    X.loc[X.index[6], ["BILL_AMT2", "BILL_AMT3", "BILL_AMT4", "BILL_AMT5", "BILL_AMT6"]] = 0

    expected = transform(preprocessor, X)
    with torch.no_grad():
        got = RawFeatureEncoder(preprocessor)(torch.from_numpy(X.to_numpy(np.float32))).numpy()
    assert got.shape == expected.shape
    np.testing.assert_allclose(got, expected, atol=1e-5)


def test_onnx_conversion_passes_validation(trained, onnx_path, data):
    preprocessor, model, _ = trained
    X, y = data
    report = validate(onnx_path, model, preprocessor, X, y)
    assert report["passed"], report["checks"]
    assert report["graph"]["input"] == {"name": "raw_features", "shape": ["batch", 23]}
    assert report["max_abs_diff"] < 1e-5


def test_validation_catches_broken_conversion(trained, onnx_path, data):
    """Если ONNX-модель не соответствует эталону, проверка должна упасть."""
    preprocessor, model, _ = trained
    X, y = data
    other = CreditMLP(model.n_features, model.hidden, model.dropout).eval()
    report = validate(onnx_path, other, preprocessor, X, y)
    assert not report["passed"]
    assert not report["checks"]["max_abs_diff"]


def test_onnx_file_has_no_local_paths(onnx_path):
    """Стектрейсы экспортёра с путями машины не должны попадать в артефакт."""
    model = onnx.load(str(onnx_path))
    assert all(len(node.metadata_props) == 0 for node in model.graph.node)
    assert b"site-packages" not in onnx_path.read_bytes()


def test_onnx_model_reads_threshold_from_metadata(onnx_path, data):
    model = load_onnx_model(onnx_path)
    assert model.threshold == THRESHOLD
    assert model.meta["inputs"] == RAW_FEATURES
    result = model.predict(data[0].head(5))
    assert list(result.columns) == ["default_probability", "default_prediction"]
    assert result["default_probability"].between(0, 1).all()


def test_dynamic_quantization(trained, onnx_path, data, tmp_path):
    preprocessor, model, _ = trained
    X, y = data
    dst = tmp_path / "mlp_int8_dynamic.onnx"
    quantize_dynamic_int8(onnx_path, dst)

    ops = {node.op_type for node in onnx.load(str(dst)).graph.node}
    assert "MatMulInteger" in ops and "Gemm" not in ops
    assert dst.stat().st_size < onnx_path.stat().st_size
    quantized = load_onnx_model(dst)
    assert quantized.meta["variant"] == "int8_dynamic"
    assert quantized.threshold == THRESHOLD
    report = validate(
        dst, model, preprocessor, X, y, atol=0.05, min_agreement=0.95, max_auc_drop=0.01
    )
    # При динамической квантизации масштаб активаций считается по всему входному
    # батчу, поэтому ответ на одну строку и на большой батч расходится. На x86
    # это заметно, на ARM расхождение нулевое, так что проверку batch_invariance
    # к этому варианту не применяем.
    checks = {k: v for k, v in report["checks"].items() if k != "batch_invariance"}
    assert all(checks.values()), checks


def test_pruning_without_removal_keeps_predictions(trained):
    _, model, _ = trained
    x = torch.randn(30, model.n_features).numpy()
    same = prune_neurons(model, ratio=0.0)
    np.testing.assert_allclose(predict_proba(same, x), predict_proba(model, x), atol=1e-6)


def test_pruning_shrinks_hidden_layers(trained):
    _, model, _ = trained
    pruned = prune_neurons(model, ratio=0.5)
    assert pruned.hidden == (8, 4)
    assert predict_proba(pruned, np.zeros((3, model.n_features), np.float32)).shape == (3,)


def test_f1_optimal_threshold():
    y = np.array([0, 0, 0, 1, 1])
    proba = np.array([0.1, 0.2, 0.35, 0.4, 0.9])
    assert f1_optimal_threshold(y, proba) == pytest.approx(0.4)


def test_grid_from_params():
    configs = grid_configs(load_params()["nn"]["grid"])
    assert len(configs) == 12
    assert {"log_amounts", "hidden", "dropout"} == set(configs[0])


def test_api_with_onnx_backend(onnx_path, monkeypatch):
    monkeypatch.setenv("MODEL_BACKEND", "onnx")
    monkeypatch.setenv("ONNX_MODEL_PATH", str(onnx_path))
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["model_version"] == "test_mlp-fp32"
        assert health["threshold"] == THRESHOLD
        body = client.post("/predict", json=EXAMPLE_CLIENT).json()
        assert 0 <= body["default_probability"] <= 1
        batch = {"clients": [EXAMPLE_CLIENT, {**EXAMPLE_CLIENT, "PAY_0": 3}]}
        assert len(client.post("/predict/batch", json=batch).json()["predictions"]) == 2


def test_api_onnx_backend_without_model(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_BACKEND", "onnx")
    monkeypatch.setenv("ONNX_MODEL_PATH", str(tmp_path / "missing.onnx"))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 503


def test_api_rejects_unknown_backend(monkeypatch):
    monkeypatch.setenv("MODEL_BACKEND", "tensorflow")
    with pytest.raises(ValueError, match="MODEL_BACKEND"):
        with TestClient(app):
            pass
