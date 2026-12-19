"""Тесты quality gate и продвижения моделей (src/models/registry.py).

MLflow работает на временном sqlite, модели — маленькие логистические
регрессии на синтетических данных из conftest.
"""

import json

import mlflow
import numpy as np
import pytest
import skops.io
from mlflow.tracking import MlflowClient
from sklearn.linear_model import LogisticRegression

from src.config import RAW_FEATURES, RAW_TARGET, TARGET
from src.models import registry
from src.models.registry import GateConfig
from tests.conftest import make_raw_frame

NAME = "credit-default-pd"


@pytest.fixture
def client(tmp_path):
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path / 'mlflow.db'}")
    experiment_id = mlflow.create_experiment(
        "registry-test", artifact_location=(tmp_path / "artifacts").as_uri()
    )
    mlflow.set_experiment(experiment_id=experiment_id)
    yield MlflowClient()
    mlflow.set_tracking_uri(previous)


@pytest.fixture(scope="module")
def data():
    df = make_raw_frame(n=800, seed=7).rename(columns={RAW_TARGET: TARGET})
    return df.iloc[:600], df.iloc[600:]


def register(client, model, roc_auc: float, champion: bool = False) -> str:
    """Версия в реестре так же, как её создаёт стадия train."""
    with mlflow.start_run():
        mlflow.log_metric("test_roc_auc", roc_auc)
        info = mlflow.sklearn.log_model(
            model,
            name="model",
            skops_trusted_types=skops.io.get_untrusted_types(data=skops.io.dumps(model)),
        )
    version = str(mlflow.register_model(info.model_uri, NAME).version)
    if champion:
        client.set_registered_model_alias(NAME, registry.CHAMPION, version)
    return version


def fit(train, shuffle_labels: bool = False) -> LogisticRegression:
    y = train[TARGET].to_numpy()
    if shuffle_labels:
        y = np.random.default_rng(0).permutation(y)
    return LogisticRegression(max_iter=1000).fit(train[RAW_FEATURES], y)


def test_gate_allows_small_drop_within_tolerance():
    cfg = GateConfig(tolerance=0.005, min_roc_auc=0.75)
    result = registry.evaluate_gate({"roc_auc": 0.776}, {"roc_auc": 0.779}, cfg)
    assert result["decision"] == "promote"
    assert [c["name"] for c in result["checks"]] == ["min_roc_auc", "not_worse_than_champion"]


def test_gate_rejects_worse_than_champion_and_below_floor():
    cfg = GateConfig(tolerance=0.005, min_roc_auc=0.75)
    worse = registry.evaluate_gate({"roc_auc": 0.770}, {"roc_auc": 0.779}, cfg)
    assert worse["decision"] == "reject"
    assert not worse["checks"][1]["passed"]

    # Без champion (первое обучение) действует только абсолютный минимум.
    low = registry.evaluate_gate({"roc_auc": 0.70}, None, cfg)
    assert low["decision"] == "reject"
    assert len(low["checks"]) == 1
    assert registry.evaluate_gate({"roc_auc": 0.76}, None, cfg)["decision"] == "promote"


def test_snapshot_without_and_with_champion(client, data):
    assert registry.snapshot(client, NAME)["version"] is None

    version = register(client, fit(data[0]), roc_auc=0.78, champion=True)
    snap = registry.snapshot(client, NAME)
    assert snap["version"] == version
    assert snap["roc_auc"] == pytest.approx(0.78)


def test_gate_unchanged_when_dvc_did_not_retrain(client, data):
    version = register(client, fit(data[0]), roc_auc=0.78, champion=True)
    baseline = registry.snapshot(client, NAME)
    result = registry.run_gate(
        client,
        NAME,
        baseline,
        {"model": "m", "roc_auc": 0.78},
        {"registered_version": version},
        data[1],
        GateConfig(),
    )
    assert result["decision"] == "unchanged"
    assert registry.promote(client, NAME, result)["action"] == "none"


def test_gate_rescores_champion_on_current_test(client, data):
    """Кандидат с перемешанными метками должен проиграть champion, причём
    ROC-AUC champion берётся не из старого run, а пересчитывается на test."""
    train, test = data
    register(client, fit(train), roc_auc=0.99, champion=True)
    baseline = registry.snapshot(client, NAME)
    candidate = register(client, fit(train, shuffle_labels=True), roc_auc=0.5, champion=True)

    result = registry.run_gate(
        client,
        NAME,
        baseline,
        {"model": "shuffled", "roc_auc": 0.5},
        {"registered_version": candidate},
        test,
        GateConfig(tolerance=0.005, min_roc_auc=0.0),
    )
    assert result["decision"] == "reject"
    assert result["champion"]["roc_auc_at_training"] == pytest.approx(0.99)
    assert 0.6 < result["champion"]["roc_auc"] < 0.99
    with pytest.raises(ValueError):
        registry.promote(client, NAME, result)


def test_promote_moves_aliases_and_tags_version(client, data):
    old = register(client, fit(data[0]), roc_auc=0.78, champion=True)
    baseline = registry.snapshot(client, NAME)
    new = register(client, fit(data[0]), roc_auc=0.78, champion=True)
    gate = registry.evaluate_gate(
        {"version": new, "roc_auc": 0.78}, {"version": old, "roc_auc": 0.78}, GateConfig(0.005, 0)
    )

    result = registry.promote(client, NAME, gate)
    assert result == {"action": "promoted", "champion": new, "previous": old}
    assert str(client.get_model_version_by_alias(NAME, "champion").version) == new
    assert str(client.get_model_version_by_alias(NAME, "previous").version) == baseline["version"]
    assert client.get_model_version(NAME, new).tags["quality_gate"] == "passed"


def test_restore_returns_champion_after_failed_gate(client, data):
    old = register(client, fit(data[0]), roc_auc=0.78, champion=True)
    baseline = registry.snapshot(client, NAME)
    # Стадия train регистрирует кандидата и сразу ставит ему champion.
    new = register(client, fit(data[0], shuffle_labels=True), roc_auc=0.5, champion=True)

    result = registry.restore(client, NAME, baseline)
    assert result == {"action": "restored", "champion": old, "rejected": new}
    assert str(client.get_model_version_by_alias(NAME, "champion").version) == old
    assert client.get_model_version(NAME, new).tags["quality_gate"] == "rejected"
    # Повторный вызов (ретрай задачи) ничего не ломает.
    assert registry.restore(client, NAME, baseline)["action"] == "none"


def test_restore_removes_alias_when_there_was_no_champion(client, data):
    baseline = registry.snapshot(client, NAME)
    register(client, fit(data[0]), roc_auc=0.5, champion=True)
    registry.restore(client, NAME, baseline)
    assert registry.alias_version(client, NAME, "champion") is None


def test_rollback_and_rolled_back_version_is_not_promoted_again(client, data):
    train, test = data
    old = register(client, fit(train), roc_auc=0.78, champion=True)
    baseline = registry.snapshot(client, NAME)
    new = register(client, fit(train), roc_auc=0.78, champion=True)
    registry.promote(
        client,
        NAME,
        {
            "decision": "promote",
            "candidate": {"version": new, "roc_auc": 0.78},
            "champion": baseline,
        },
    )

    result = registry.rollback(client, NAME)
    assert result == {"action": "rolled_back", "champion": old, "demoted": new}
    assert registry.alias_version(client, NAME, "previous") is None
    with pytest.raises(ValueError):
        registry.rollback(client, NAME)

    gate = registry.run_gate(
        client,
        NAME,
        registry.snapshot(client, NAME),
        {"model": "m", "roc_auc": 0.99},
        {"registered_version": new},
        test,
        GateConfig(),
    )
    assert gate["decision"] == "reject"


def test_cli_gate_exit_code_and_json(client, data, tmp_path, monkeypatch, capsys):
    train, test = data
    register(client, fit(train), roc_auc=0.78, champion=True)
    candidate = register(client, fit(train, shuffle_labels=True), roc_auc=0.5)

    params = {
        "mlflow": {"tracking_uri": mlflow.get_tracking_uri(), "registered_model_name": NAME},
        "data": {"processed_dir": str(tmp_path)},
    }
    monkeypatch.setattr(registry, "load_params", lambda: params)
    test.to_csv(tmp_path / "test.csv", index=False)
    (tmp_path / "metrics.json").write_text(json.dumps({"model": "m", "roc_auc": 0.5}))
    (tmp_path / "meta.json").write_text(json.dumps({"registered_version": candidate}))

    assert registry.main(["snapshot", "--output", str(tmp_path / "baseline.json")]) == 0
    code = registry.main(
        [
            "gate",
            "--baseline",
            str(tmp_path / "baseline.json"),
            "--metrics",
            str(tmp_path / "metrics.json"),
            "--meta",
            str(tmp_path / "meta.json"),
            "--output",
            str(tmp_path / "gate.json"),
        ]
    )
    assert code == 1
    last_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last_line)["decision"] == "reject"
    assert json.loads((tmp_path / "gate.json").read_text())["decision"] == "reject"
