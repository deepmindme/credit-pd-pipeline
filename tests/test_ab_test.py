from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.config import TARGET
from src.monitoring.ab_test import assign_arms, bootstrap_diff, decide, run


def test_assign_arms_keeps_exact_share():
    arms = assign_arms(1000, 0.1, seed=0)
    assert (arms == "challenger").sum() == 100
    # Порядок случайный: challenger не идёт одним блоком в начале или конце.
    positions = np.flatnonzero(arms == "challenger")
    assert positions.min() < 200 and positions.max() > 800


def test_bootstrap_ci_covers_zero_for_identical_arms():
    rng = np.random.default_rng(0)
    y = rng.integers(0, 2, 600)
    proba = np.clip(y * 0.3 + rng.random(600) * 0.7, 0, 1)
    arm = {"y": y, "proba": proba, "threshold": 0.5}
    low, high = bootstrap_diff(arm, arm, "roc_auc", n_boot=200, seed=1)
    assert low < 0 < high


def test_decision_rule():
    assert decide((-0.005, 0.02), (-0.01, 0.005)).startswith("challenger не хуже")
    assert decide((-0.03, 0.0), (-0.01, 0.005)).startswith("недостаточно")
    assert decide((-0.005, 0.02), (0.0, 0.03)).startswith("недостаточно")


@dataclass
class FakeModel:
    noise: float
    threshold: float = 0.5

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        rng = np.random.default_rng(int(self.noise * 100))
        signal = X[TARGET].to_numpy() * 0.5
        return np.clip(signal + rng.random(len(X)) * self.noise, 0, 1)


def test_run_reports_both_arms_and_paired_metrics():
    rng = np.random.default_rng(3)
    test = pd.DataFrame({TARGET: rng.integers(0, 2, 800)})
    result = run(test, FakeModel(0.6), FakeModel(0.9), share=0.5, n_boot=50, seed=0, n_splits=5)
    assert set(result["arms"]) == {"champion", "challenger"}
    assert result["arms"]["champion"]["n"] + result["arms"]["challenger"]["n"] == 800
    # Шумный challenger на всей выборке должен быть хуже.
    paired = result["paired_full_test"]
    assert paired["challenger"]["roc_auc"] < paired["champion"]["roc_auc"]
    assert result["split_variability"]["n_splits"] == 5
