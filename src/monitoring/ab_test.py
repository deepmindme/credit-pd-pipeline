"""Анализ A/B-теста champion (sklearn) и challenger (ONNX).

В продакшене трафик делит Traefik (HTTPRoute с весами, взвешенный
round-robin), а метки дефолта приходят через месяц. Здесь эксперимент
воспроизводится на отложенной выборке: заявки идут в случайном порядке,
каждая отправляется в одну из веток по тем же весам, затем по каждой ветке
считаются качество и бизнес-метрики, а разница оценивается bootstrap-
интервалом.

Решение — non-inferiority: challenger можно продвигать, если с 95 %
уверенностью он не хуже champion больше чем на допустимую величину:
  ROC-AUC:  нижняя граница CI (challenger − champion) > −AUC_MARGIN;
  bad rate: верхняя граница CI (challenger − champion) < BAD_RATE_MARGIN,
где bad rate — доля дефолтов среди одобренных заявок (главная метрика
риска для банка).

  python -m src.monitoring.ab_test --challenger-share 0.5
"""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

from src.config import TARGET, load_params, resolve

AUC_MARGIN = 0.01
BAD_RATE_MARGIN = 0.01


def assign_arms(n: int, challenger_share: float, seed: int) -> np.ndarray:
    """Взвешенный round-robin по случайному порядку поступления заявок.

    Возвращает массив меток 'champion'/'challenger' длины n. Как и в Traefik,
    доли выдерживаются точно, а случайность даёт порядок заявок.
    """
    order = np.random.default_rng(seed).permutation(n)
    k = round(n * challenger_share)
    arms = np.array(["champion"] * n, dtype=object)
    # Равномерно рассыпаем k позиций challenger по потоку.
    positions = np.floor(np.arange(k) * n / max(k, 1)).astype(int)
    arms[order[positions]] = "challenger"
    return arms


def arm_metrics(y: np.ndarray, proba: np.ndarray, threshold: float) -> dict:
    approved = proba < threshold
    return {
        "n": int(len(y)),
        "roc_auc": float(roc_auc_score(y, proba)),
        "approval_rate": float(approved.mean()),
        "bad_rate": float(y[approved].mean()) if approved.any() else float("nan"),
        "mean_pd": float(proba.mean()),
        "default_share": float(y.mean()),
    }


def bootstrap_diff(a: dict, b: dict, metric: str, n_boot: int, seed: int) -> tuple[float, float]:
    """95 % CI разницы метрики (b − a) по независимым бутстрэп-выборкам веток.

    a и b — словари с массивами y, proba и порогом threshold.
    """
    rng = np.random.default_rng(seed)
    diffs = []
    for _ in range(n_boot):
        values = []
        for arm in (a, b):
            idx = rng.integers(0, len(arm["y"]), len(arm["y"]))
            values.append(arm_metrics(arm["y"][idx], arm["proba"][idx], arm["threshold"])[metric])
        diffs.append(values[1] - values[0])
    low, high = np.nanpercentile(diffs, [2.5, 97.5])
    return float(low), float(high)


def decide(auc_ci: tuple[float, float], bad_rate_ci: tuple[float, float]) -> str:
    if auc_ci[0] > -AUC_MARGIN and bad_rate_ci[1] < BAD_RATE_MARGIN:
        return "challenger не хуже champion (non-inferiority выполнено)"
    return "недостаточно данных или challenger хуже: оставить champion"


def run(
    test: pd.DataFrame,
    champion,
    challenger,
    share: float,
    n_boot: int,
    seed: int,
    n_splits: int = 200,
) -> dict:
    y = test[TARGET].to_numpy()
    scores = {
        "champion": np.asarray(champion.predict_proba(test), dtype=float),
        "challenger": np.asarray(challenger.predict_proba(test), dtype=float),
    }
    thresholds = {"champion": champion.threshold, "challenger": challenger.threshold}
    arms = assign_arms(len(test), share, seed)

    data = {
        name: {
            "y": y[arms == name],
            "proba": scores[name][arms == name],
            "threshold": thresholds[name],
        }
        for name in ("champion", "challenger")
    }
    result = {
        "challenger_share": share,
        "n_bootstrap": n_boot,
        "arms": {name: arm_metrics(d["y"], d["proba"], d["threshold"]) for name, d in data.items()},
    }
    auc_ci = bootstrap_diff(data["champion"], data["challenger"], "roc_auc", n_boot, seed)
    bad_ci = bootstrap_diff(data["champion"], data["challenger"], "bad_rate", n_boot, seed + 1)
    result["diff_ci95"] = {"roc_auc": auc_ci, "bad_rate": bad_ci}
    result["decision"] = decide(auc_ci, bad_ci)

    # Насколько результат одного A/B зависит от того, какие заявки попали в
    # ветки: повторяем деление с другими seed. Разброс разницы ROC-AUC
    # показывает, какой эффект на таком объёме вообще различим.
    diffs = []
    for s in range(n_splits):
        a = assign_arms(len(test), share, seed + 1000 + s)
        diffs.append(
            roc_auc_score(y[a == "challenger"], scores["challenger"][a == "challenger"])
            - roc_auc_score(y[a == "champion"], scores["champion"][a == "champion"])
        )
    result["split_variability"] = {
        "n_splits": n_splits,
        "auc_diff_mean": float(np.mean(diffs)),
        "auc_diff_sd": float(np.std(diffs)),
    }

    # Для сравнения: обе модели на всей выборке (парное сравнение). В живом
    # A/B так нельзя — каждая заявка получает ответ одной модели, — но это
    # показывает, какую разницу A/B на таком объёме вообще способен увидеть.
    result["paired_full_test"] = {
        name: arm_metrics(y, scores[name], thresholds[name]) for name in ("champion", "challenger")
    }
    return result


def to_markdown(result: dict) -> str:
    rows = [
        "| Ветка | n | ROC-AUC | Одобрено | Bad rate | Средняя PD |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, m in result["arms"].items():
        rows.append(
            f"| {name} | {m['n']} | {m['roc_auc']:.4f} | {m['approval_rate']:.1%} "
            f"| {m['bad_rate']:.1%} | {m['mean_pd']:.3f} |"
        )
    auc, bad = result["diff_ci95"]["roc_auc"], result["diff_ci95"]["bad_rate"]
    rows.append("")
    rows.append(f"95 % CI разницы ROC-AUC (challenger − champion): [{auc[0]:+.4f}; {auc[1]:+.4f}]")
    rows.append(f"95 % CI разницы bad rate: [{bad[0]:+.2%}; {bad[1]:+.2%}]")
    rows.append(f"Решение: {result['decision']}")
    sv = result["split_variability"]
    rows.append(
        f"Разброс разницы ROC-AUC по {sv['n_splits']} разбиениям: среднее "
        f"{sv['auc_diff_mean']:+.4f}, стандартное отклонение {sv['auc_diff_sd']:.4f}"
    )
    return "\n".join(rows) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--challenger-share", type=float, default=0.5)
    parser.add_argument("--n-boot", type=int, default=2000)
    parser.add_argument("--out-dir", type=Path, default=resolve("reports/ab"))
    args = parser.parse_args()

    from src.models.predict import load_model
    from src.nn.runtime import load_onnx_model

    params = load_params()
    test = pd.read_csv(resolve(params["data"]["processed_dir"]) / "test.csv")
    result = run(
        test,
        load_model(resolve("models/model.joblib")),
        load_onnx_model(resolve("models/nn/mlp.onnx")),
        args.challenger_share,
        args.n_boot,
        params["seed"],
    )
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "ab_report.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    (args.out_dir / "ab_report.md").write_text(to_markdown(result))
    print(to_markdown(result))


if __name__ == "__main__":
    main()
