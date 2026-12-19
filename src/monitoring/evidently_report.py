"""Мониторинг дрифта данных, concept drift и деградации качества (Evidently).

Задание запускается по расписанию из Airflow (DAG credit_pd_drift_monitoring)
и вручную. Эталон — выборка из train, «новые данные» имитируются на test
сценариями из src/monitoring/scenarios.py:

  baseline      — test как есть: дрифта быть не должно;
  data_drift    — сдвиг портфеля (P(X)): должен поймать DataDriftPreset;
  concept_drift — признаки те же, меняется P(y | X): по признакам дрифта нет,
                  проседает качество (ClassificationPreset, когда есть метки).

Отдельно считается деградация качества по «месяцам»: test делится на окна,
в которых concept drift нарастает, и ROC-AUC каждого окна сравнивается с
порогом (ROC-AUC модели на test минус допуск из params.yaml).

Выход в reports/drift/: HTML-отчёты Evidently по сценариям (артефакты, в git
не кладутся), summary.json, performance_windows.csv и график. С --pushgateway
итоговые числа публикуются в Prometheus (алерты CreditPdDataDrift и
CreditPdPerformanceDecay, дашборд «модель, A/B и дрифт»).

Работает в окружении requirements-monitoring.txt (Evidently 0.7 не
совместим с pandas 3, см. комментарий там).

  python -m src.monitoring.evidently_report --scenarios baseline data_drift concept_drift \
      --performance-windows
  python -m src.monitoring.evidently_report --scenarios data_drift --fail-on-drift
"""

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from evidently import BinaryClassification, DataDefinition, Dataset, Report  # noqa: E402
from evidently.presets import ClassificationPreset, DataDriftPreset  # noqa: E402
from sklearn.metrics import brier_score_loss, f1_score, roc_auc_score  # noqa: E402

from src.config import CATEGORICAL_RAW, RAW_FEATURES, TARGET, load_params, resolve  # noqa: E402
from src.models.predict import load_model  # noqa: E402
from src.monitoring.drift import psi  # noqa: E402
from src.monitoring.scenarios import apply_concept_drift, apply_drift  # noqa: E402

logger = logging.getLogger(__name__)

SCENARIOS = ("baseline", "data_drift", "concept_drift")
NUMERIC = [c for c in RAW_FEATURES if c not in CATEGORICAL_RAW]


def make_scenario(test: pd.DataFrame, name: str, cfg: dict, seed: int) -> pd.DataFrame:
    current = test.sample(n=min(cfg["current_rows"], len(test)), random_state=seed)
    if name == "data_drift":
        return apply_drift(current, seed)
    if name == "concept_drift":
        return apply_concept_drift(current, seed, cfg["concept_strength"])
    return current


def score(model, df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["prediction"] = model.predict_proba(df)
    df["prediction_label"] = (df["prediction"] >= model.threshold).astype(int)
    return df


def data_definition() -> DataDefinition:
    return DataDefinition(
        numerical_columns=NUMERIC + ["prediction"],
        categorical_columns=CATEGORICAL_RAW + [TARGET],
        classification=[
            BinaryClassification(
                target=TARGET, prediction_probas="prediction", prediction_labels="prediction_label"
            )
        ],
    )


def metric_values(snapshot) -> dict:
    """Нужные числа из снимка Evidently: тип метрики лежит в config.type."""
    out = {"drifted_columns": {}}
    for metric in snapshot.dict()["metrics"]:
        kind = metric["config"]["type"].rsplit(":", 1)[-1]
        value = metric["value"]
        if kind == "DriftedColumnsCount":
            out["drift_share"] = float(value["share"])
            out["drifted_count"] = int(value["count"])
        elif kind == "ValueDrift":
            column = metric["config"]["column"]
            out["drifted_columns"][column] = round(float(value), 4)
        elif kind in ("RocAuc", "F1Score", "Precision", "Recall", "Accuracy", "LogLoss"):
            out[kind] = round(float(value), 4) if not isinstance(value, dict) else value
    return out


def run_scenario(name, reference, current, cfg, out_dir: Path) -> dict:
    # Решение о дрифте принимаем только по входным признакам: дрифт скоров
    # и таргета — следствие, их смотрим в отчёте отдельно.
    drift = DataDriftPreset(columns=RAW_FEATURES, drift_share=cfg["drift_share"])
    report = Report([drift, ClassificationPreset()])
    definition = data_definition()
    snapshot = report.run(
        Dataset.from_pandas(current, data_definition=definition),
        Dataset.from_pandas(reference, data_definition=definition),
    )
    snapshot.save_html(str(out_dir / f"{name}.html"))

    values = metric_values(snapshot)
    # Порог дрифта по каждому признаку — 0.1 (умолчание Evidently для этих тестов).
    drifted = sorted(c for c, v in values["drifted_columns"].items() if v >= 0.1)
    return {
        "scenario": name,
        "n_reference": int(len(reference)),
        "n_current": int(len(current)),
        "drift_share": round(values["drift_share"], 4),
        "dataset_drift": bool(values["drift_share"] > cfg["drift_share"]),
        "drifted_features": drifted,
        "target_share_reference": round(float(reference[TARGET].mean()), 4),
        "target_share_current": round(float(current[TARGET].mean()), 4),
        "roc_auc": round(float(roc_auc_score(current[TARGET], current["prediction"])), 4),
        "f1": round(float(f1_score(current[TARGET], current["prediction_label"])), 4),
        "mean_pd": round(float(current["prediction"].mean()), 4),
    }


def performance_windows(model, test, cfg, seed) -> pd.DataFrame:
    """Test делится на равные окна («месяцы»), в каждом следующем concept
    drift сильнее. Так выглядит постепенная деградация, которую должен
    заметить мониторинг качества по мере поступления меток."""
    shuffled = test.sample(frac=1.0, random_state=seed)
    windows = np.array_split(shuffled, len(cfg["window_strengths"]))
    rows = []
    for i, (part, strength) in enumerate(zip(windows, cfg["window_strengths"]), 1):
        drifted = score(model, apply_concept_drift(part, seed + i, strength))
        rows.append(
            {
                "window": f"m{i}",
                "concept_strength": strength,
                "n": len(drifted),
                "default_share": round(float(drifted[TARGET].mean()), 4),
                "roc_auc": round(float(roc_auc_score(drifted[TARGET], drifted["prediction"])), 4),
                "f1": round(float(f1_score(drifted[TARGET], drifted["prediction_label"])), 4),
                "brier": round(float(brier_score_loss(drifted[TARGET], drifted["prediction"])), 4),
            }
        )
    return pd.DataFrame(rows)


def plot_windows(windows: pd.DataFrame, floor: float, path: Path) -> None:
    fig, ax = plt.subplots(figsize=(7, 3.5))
    ax.plot(windows["window"], windows["roc_auc"], marker="o", label="ROC-AUC окна")
    ax.axhline(floor, color="tab:red", linestyle="--", label=f"порог {floor:.3f}")
    ax.set(ylabel="ROC-AUC", title="Качество модели по окнам с нарастающим concept drift")
    ax.legend()
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)


def push_metrics(url: str, summaries: list[dict], windows: pd.DataFrame, floor: float) -> None:
    from prometheus_client import CollectorRegistry, Gauge, push_to_gateway

    registry = CollectorRegistry()
    labels = ["scenario"]
    dataset_drift = Gauge(
        "credit_pd_dataset_drift", "1 — дрифт датасета", labels, registry=registry
    )
    drift_share = Gauge(
        "credit_pd_drift_share", "Доля признаков с дрифтом", labels, registry=registry
    )
    score_psi = Gauge("credit_pd_score_psi", "PSI скоров к эталону", labels, registry=registry)
    for s in summaries:
        dataset_drift.labels(s["scenario"]).set(int(s["dataset_drift"]))
        drift_share.labels(s["scenario"]).set(s["drift_share"])
        score_psi.labels(s["scenario"]).set(s["score_psi"])
    window_auc = Gauge("credit_pd_window_roc_auc", "ROC-AUC окна", ["window"], registry=registry)
    for row in windows.itertuples():
        window_auc.labels(row.window).set(row.roc_auc)
    Gauge("credit_pd_roc_auc_floor", "Минимально допустимый ROC-AUC", registry=registry).set(floor)
    Gauge(
        "credit_pd_drift_last_run_timestamp", "Время последнего запуска", registry=registry
    ).set_to_current_time()
    push_to_gateway(url, job="credit_pd_drift", registry=registry)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS))
    parser.add_argument("--out-dir", type=Path, default=resolve("reports/drift"))
    parser.add_argument(
        "--performance-windows",
        action="store_true",
        help="посчитать качество по окнам с нарастающим concept drift",
    )
    parser.add_argument("--pushgateway", help="адрес Pushgateway, например http://pushgateway:9091")
    parser.add_argument(
        "--fail-on-drift",
        action="store_true",
        help="код возврата 2 при дрифте данных или деградации качества (для Airflow)",
    )
    args = parser.parse_args()

    params = load_params()
    cfg, seed = params["drift"], params["seed"]
    train = pd.read_csv(resolve(params["data"]["processed_dir"]) / "train.csv")
    test = pd.read_csv(resolve(params["data"]["processed_dir"]) / "test.csv")
    model = load_model(resolve("models/model.joblib"))
    profile = json.loads(resolve("models/reference_profile.json").read_text())
    test_auc = json.loads(resolve("reports/metrics.json").read_text())["roc_auc"]
    floor = round(test_auc - cfg["roc_auc_tolerance"], 4)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    reference = score(model, train.sample(n=cfg["reference_rows"], random_state=seed))

    summaries = []
    for name in args.scenarios:
        current = score(model, make_scenario(test, name, cfg, seed))
        summary = run_scenario(name, reference, current, cfg, args.out_dir)
        summary["score_psi"] = round(psi(profile["score"], current["prediction"]), 4)
        summaries.append(summary)
        logger.info(
            "%s: доля признаков с дрифтом %.2f, ROC-AUC %.4f",
            name,
            summary["drift_share"],
            summary["roc_auc"],
        )

    windows = pd.DataFrame(columns=["window", "roc_auc", "below_floor"])
    if args.performance_windows:
        windows = performance_windows(model, test, cfg, seed)
        windows["below_floor"] = windows["roc_auc"] < floor
        windows.to_csv(args.out_dir / "performance_windows.csv", index=False)
        plot_windows(windows, floor, args.out_dir / "performance_windows.png")

    result = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": json.loads(resolve("models/model_meta.json").read_text()).get("experiment"),
        "roc_auc_test": test_auc,
        "roc_auc_floor": floor,
        "scenarios": summaries,
        "performance_decay_windows": windows.loc[windows["below_floor"], "window"].tolist(),
    }
    (args.out_dir / "summary.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if args.performance_windows:
        print(windows.to_string(index=False))

    if args.pushgateway:
        push_metrics(args.pushgateway, summaries, windows, floor)
        logger.info("Метрики отправлены в %s", args.pushgateway)

    problems = any(s["dataset_drift"] for s in summaries) or bool(
        result["performance_decay_windows"]
    )
    if args.fail_on_drift and problems:
        logger.warning("Обнаружен дрифт или деградация качества")
        return 2
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
