"""Тесты задания мониторинга дрифта. Evidently живёт в отдельном окружении
(requirements-monitoring.txt), поэтому в основном окружении они пропускаются."""

import pytest

pytest.importorskip("evidently")

import numpy as np  # noqa: E402

from src.config import RAW_FEATURES, TARGET  # noqa: E402
from src.monitoring.evidently_report import performance_windows, run_scenario  # noqa: E402
from src.monitoring.scenarios import apply_concept_drift, apply_drift  # noqa: E402
from tests.conftest import make_raw_frame  # noqa: E402

CFG = {
    "drift_share": 0.3,
    "concept_strength": 0.15,
    "window_strengths": [0.0, 0.1, 0.3],
}


class ScoreByLatePayment:
    """Модель-заглушка: PD растёт с просрочкой, как у настоящей."""

    threshold = 0.3

    def predict_proba(self, X):
        return np.clip(0.15 + 0.12 * X["PAY_0"].clip(lower=0), 0, 1)


def frame(n, seed):
    df = make_raw_frame(n=n, seed=seed).drop(columns="ID")
    return df.rename(columns={"default.payment.next.month": TARGET})


def scored(df):
    model = ScoreByLatePayment()
    df = df.copy()
    df["prediction"] = model.predict_proba(df)
    df["prediction_label"] = (df["prediction"] >= model.threshold).astype(int)
    return df


def test_no_drift_on_same_distribution(tmp_path):
    summary = run_scenario(
        "baseline", scored(frame(1500, 1)), scored(frame(1500, 2)), CFG, tmp_path
    )
    assert summary["dataset_drift"] is False
    assert (tmp_path / "baseline.html").exists()


def test_data_drift_is_detected(tmp_path):
    current = scored(apply_drift(frame(1500, 2), seed=0))
    summary = run_scenario("data_drift", scored(frame(1500, 1)), current, CFG, tmp_path)
    assert summary["dataset_drift"] is True
    assert {"AGE", "LIMIT_BAL"} <= set(summary["drifted_features"])


def test_concept_drift_keeps_features_but_changes_labels():
    df = frame(2000, 3)
    drifted = apply_concept_drift(df, seed=0, strength=0.2)
    assert drifted[RAW_FEATURES].equals(df[RAW_FEATURES])
    assert drifted[TARGET].mean() != df[TARGET].mean()


def test_performance_windows_degrade_with_concept_drift():
    windows = performance_windows(ScoreByLatePayment(), frame(3000, 4), CFG, seed=0)
    assert list(windows["window"]) == ["m1", "m2", "m3"]
    assert windows["roc_auc"].iloc[-1] < windows["roc_auc"].iloc[0]
