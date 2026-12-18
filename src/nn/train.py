"""Стадия train_nn: нейросеть (MLP) на тех же признаках, что и модели sklearn.

  1. Перебор конфигураций из params.yaml (nn.grid) на 5 фолдах train. Внутри
     каждого фолда 15% его train-части уходит под раннюю остановку, а ROC-AUC
     считается на held-out фолде, который сеть не видела ни при обучении, ни
     при выборе эпохи.
  2. Порог классификации — максимум F1 по out-of-fold прогнозам лучшей
     конфигурации (аналог TunedThresholdClassifierCV из train.py).
  3. Финальная сеть обучается на train (85%, остальное — ранняя остановка),
     метрики на test логируются в MLflow как эксперимент mlp_fe.

Результаты: models/nn/{preprocessor.joblib, mlp.pt, nn_meta.json},
reports/nn/{metrics.json, cv_results.csv, learning_curve.png}.

Запуск: python -m src.nn.train
"""

import itertools
import json
import logging
import time
from datetime import datetime, timezone

import joblib
import matplotlib.pyplot as plt
import mlflow
import numpy as np
import pandas as pd
import torch
from sklearn.metrics import precision_recall_curve, roc_auc_score
from sklearn.model_selection import StratifiedKFold, train_test_split

from src.config import RAW_FEATURES, TARGET, load_params, resolve
from src.models.metrics import (
    classification_metrics,
    plot_confusion_matrix,
    plot_pr_curve,
    plot_roc_curve,
)
from src.nn.model import TrainConfig, fit_mlp, predict_proba
from src.nn.preprocessing import create_nn_preprocessor, transform

logger = logging.getLogger(__name__)

NN_DIR = resolve("models/nn")
REPORTS_DIR = resolve("reports/nn")
EXPERIMENT_NAME = "mlp_fe"


def grid_configs(grid: dict) -> list[dict]:
    keys = list(grid)
    return [dict(zip(keys, values)) for values in itertools.product(*grid.values())]


def train_config(params: dict, candidate: dict) -> TrainConfig:
    nn_cfg = params["nn"]
    return TrainConfig(
        hidden=tuple(candidate["hidden"]),
        dropout=candidate["dropout"],
        lr=nn_cfg["lr"],
        weight_decay=nn_cfg["weight_decay"],
        batch_size=nn_cfg["batch_size"],
        max_epochs=nn_cfg["max_epochs"],
        patience=nn_cfg["patience"],
    )


def fit_with_early_stopping(X: pd.DataFrame, y: np.ndarray, candidate: dict, params: dict):
    """Препроцессинг + сеть на X, ранняя остановка по отрезанной части X."""
    seed = params["seed"]
    X_fit, X_stop, y_fit, y_stop = train_test_split(
        X, y, test_size=params["nn"]["val_size"], stratify=y, random_state=seed
    )
    preprocessor = create_nn_preprocessor(
        candidate["log_amounts"], params["features"]["age_bins"]
    ).fit(X_fit)
    model, history = fit_mlp(
        transform(preprocessor, X_fit),
        y_fit,
        transform(preprocessor, X_stop),
        y_stop,
        train_config(params, candidate),
        seed,
    )
    return preprocessor, model, history


def cross_validate(candidate: dict, X: pd.DataFrame, y: np.ndarray, params: dict) -> dict:
    cv = StratifiedKFold(
        n_splits=params["nn"]["cv_folds"], shuffle=True, random_state=params["seed"]
    )
    oof = np.zeros(len(y))
    scores, epochs = [], []
    for train_idx, test_idx in cv.split(X, y):
        preprocessor, model, history = fit_with_early_stopping(
            X.iloc[train_idx], y[train_idx], candidate, params
        )
        oof[test_idx] = predict_proba(model, transform(preprocessor, X.iloc[test_idx]))
        scores.append(roc_auc_score(y[test_idx], oof[test_idx]))
        epochs.append(int(np.argmax([h["val_roc_auc"] for h in history])) + 1)
    return {
        "cv_roc_auc_mean": float(np.mean(scores)),
        "cv_roc_auc_std": float(np.std(scores)),
        "best_epoch_mean": float(np.mean(epochs)),
        "oof": oof,
    }


def f1_optimal_threshold(y_true, y_proba) -> float:
    precision, recall, thresholds = precision_recall_curve(y_true, y_proba)
    f1 = 2 * precision * recall / np.clip(precision + recall, 1e-12, None)
    # Последняя точка кривой (precision=1, recall=0) порога не имеет.
    return float(thresholds[np.argmax(f1[:-1])])


def plot_learning_curve(history: list[dict], path) -> None:
    h = pd.DataFrame(history)
    best = h.loc[h["val_roc_auc"].idxmax(), "epoch"]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 3.8))
    ax1.plot(h["epoch"], h["train_loss"], label="train")
    ax1.plot(h["epoch"], h["val_loss"], label="валидация")
    ax1.set(xlabel="Эпоха", ylabel="Log loss", title="Функция потерь")
    ax1.legend()
    ax2.plot(h["epoch"], h["val_roc_auc"], color="tab:green")
    ax2.set(xlabel="Эпоха", ylabel="ROC-AUC", title="ROC-AUC на валидации")
    for ax in (ax1, ax2):
        ax.axvline(best, ls="--", color="grey", label=f"лучшая эпоха ({best})")
        ax.grid(alpha=0.3)
    ax2.legend(loc="lower right")
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    params = load_params()
    seed = params["seed"]
    torch.manual_seed(seed)
    processed_dir = resolve(params["data"]["processed_dir"])
    train = pd.read_csv(processed_dir / "train.csv")
    test = pd.read_csv(processed_dir / "test.csv")
    X_train, y_train = train[RAW_FEATURES], train[TARGET].to_numpy()
    X_test, y_test = test[RAW_FEATURES], test[TARGET].to_numpy()

    mlflow.set_tracking_uri(params["mlflow"]["tracking_uri"])
    mlflow.set_experiment(params["mlflow"]["experiment_name"])
    NN_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    with mlflow.start_run(run_name=EXPERIMENT_NAME) as run:
        mlflow.set_tags(
            {
                "model_family": "CreditMLP",
                "feature_set": "engineered",
                "search_type": "grid",
                "mlflow.note.content": "MLP на PyTorch + feature engineering",
            }
        )
        started = time.perf_counter()
        results = []
        for candidate in grid_configs(params["nn"]["grid"]):
            res = cross_validate(candidate, X_train, y_train, params)
            results.append({**candidate, **res})
            with mlflow.start_run(run_name=f"{EXPERIMENT_NAME}-cand", nested=True):
                mlflow.log_params(candidate)
                mlflow.log_metrics({k: v for k, v in res.items() if k != "oof"})
            logger.info(
                "%s: CV ROC-AUC %.4f ± %.4f, лучшая эпоха ~%.0f",
                candidate,
                res["cv_roc_auc_mean"],
                res["cv_roc_auc_std"],
                res["best_epoch_mean"],
            )

        best = max(results, key=lambda r: r["cv_roc_auc_mean"])
        best_params = {k: best[k] for k in params["nn"]["grid"]}
        threshold = f1_optimal_threshold(y_train, best["oof"])

        preprocessor, model, history = fit_with_early_stopping(
            X_train, y_train, best_params, params
        )
        fit_time = time.perf_counter() - started

        proba = predict_proba(model, transform(preprocessor, X_test))
        test_metrics = classification_metrics(y_test, proba, threshold)
        default_metrics = classification_metrics(y_test, proba, 0.5)
        best_epoch = int(np.argmax([h["val_roc_auc"] for h in history])) + 1

        mlflow.log_params(
            {
                **best_params,
                "experiment": EXPERIMENT_NAME,
                "n_candidates": len(results),
                "cv_folds": params["nn"]["cv_folds"],
                "seed": seed,
                "decision_threshold": round(threshold, 4),
                "n_features": model.n_features,
                "best_epoch": best_epoch,
                **{k: params["nn"][k] for k in ("lr", "weight_decay", "batch_size", "patience")},
            }
        )
        mlflow.log_metrics(
            {
                "cv_roc_auc_mean": best["cv_roc_auc_mean"],
                "cv_roc_auc_std": best["cv_roc_auc_std"],
                "fit_time_sec": fit_time,
                **{f"test_{k}": v for k, v in test_metrics.items() if k != "threshold"},
                **{f"test_{k}_at_0.5": default_metrics[k] for k in ("precision", "recall", "f1")},
            }
        )
        for h in history:
            mlflow.log_metrics(
                {
                    "train_loss": h["train_loss"],
                    "val_loss": h["val_loss"],
                    "val_roc_auc": h["val_roc_auc"],
                },
                step=h["epoch"],
            )

        cv_table = pd.DataFrame([{k: v for k, v in r.items() if k != "oof"} for r in results])
        cv_table = cv_table.sort_values("cv_roc_auc_mean", ascending=False)
        cv_table.round(4).to_csv(REPORTS_DIR / "cv_results.csv", index=False)
        plot_learning_curve(history, REPORTS_DIR / "learning_curve.png")
        figures = REPORTS_DIR / "figures"
        plot_roc_curve(y_test, proba, f"ROC — {EXPERIMENT_NAME}", figures / "roc_curve.png")
        plot_pr_curve(y_test, proba, threshold, figures / "pr_curve.png")
        plot_confusion_matrix(y_test, proba, threshold, figures / "confusion_matrix.png")
        mlflow.log_artifacts(str(REPORTS_DIR), artifact_path="evaluation")

        joblib.dump(preprocessor, NN_DIR / "preprocessor.joblib")
        # Только тензоры и простые типы: загружается через torch.load(weights_only=True).
        torch.save({"config": model.config(), "state_dict": model.state_dict()}, NN_DIR / "mlp.pt")
        mlflow.log_artifact(str(NN_DIR / "mlp.pt"), artifact_path="model")
        mlflow.log_artifact(str(NN_DIR / "preprocessor.joblib"), artifact_path="model")

    meta = {
        "experiment": EXPERIMENT_NAME,
        "mlflow_run_id": run.info.run_id,
        "threshold": threshold,
        "cv_roc_auc_mean": best["cv_roc_auc_mean"],
        "cv_roc_auc_std": best["cv_roc_auc_std"],
        "best_params": best_params,
        "model_config": model.config(),
        "best_epoch": best_epoch,
        "features": RAW_FEATURES,
        "torch_version": torch.__version__,
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (NN_DIR / "nn_meta.json").write_text(json.dumps(meta, indent=2))
    metrics = {"model": EXPERIMENT_NAME, **{k: round(v, 4) for k, v in test_metrics.items()}}
    (REPORTS_DIR / "metrics.json").write_text(json.dumps(metrics, indent=2))

    logger.info(
        "Лучшая конфигурация %s: CV ROC-AUC %.4f ± %.4f; test ROC-AUC %.4f, F1 %.4f (порог %.3f)",
        best_params,
        best["cv_roc_auc_mean"],
        best["cv_roc_auc_std"],
        test_metrics["roc_auc"],
        test_metrics["f1"],
        threshold,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("mlflow").setLevel(logging.WARNING)
    main()
