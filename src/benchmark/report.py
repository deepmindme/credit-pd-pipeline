"""Сводка бенчмарков: графики и таблица для docs/benchmark.md.

Читает reports/benchmark/inference_*.csv, env_*.json и load_test.csv,
сохраняет графики в reports/benchmark/figures/ и сводную таблицу summary.csv.

Запуск: python -m src.benchmark.report
"""

import json
import logging

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from src.config import resolve  # noqa: E402

logger = logging.getLogger(__name__)

BENCH_DIR = resolve("reports/benchmark")
FIG_DIR = BENCH_DIR / "figures"

# Подписи машин: что это за инстанс и сколько у него vCPU.
MACHINES = {
    "mac_m4pro": "Mac M4 Pro (локально)",
    "hf_cpu_basic": "cpu-basic, 2 vCPU",
    "hf_cpu_upgrade": "cpu-upgrade, 8 vCPU",
    "hf_t4": "GPU T4",
    "hf_l4": "GPU L4",
}
MODELS = [
    "sklearn_gb",
    "torch_sklearn_prep",
    "torch_fp32",
    "onnx_fp32",
    "onnx_int8_dynamic",
    "onnx_pruned",
    "onnx_pruned_int8",
]


def load_inference() -> pd.DataFrame:
    frames = []
    for path in sorted(BENCH_DIR.glob("inference_*.csv")):
        df = pd.read_csv(path)
        env = json.loads(
            (
                BENCH_DIR / path.name.replace("inference_", "env_").replace(".csv", ".json")
            ).read_text()
        )
        df["hardware"] = env.get("gpu") or env["cpu"]
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df["threads"] = df["threads"].astype(str)
    df["machine"] = df["tag"].map(MACHINES)
    return df


def single_request_latency(df: pd.DataFrame) -> pd.DataFrame:
    """Задержка одиночной заявки (batch=1, весь путь) при одном потоке на CPU."""
    sel = df[(df["mode"] == "e2e") & (df["batch"] == 1)]
    sel = sel[(sel["device"] == "cuda") | (sel["threads"] == "1")]
    return sel.pivot_table(index="model", columns="machine", values="p50_ms").reindex(MODELS)


def plot_latency(table: pd.DataFrame) -> None:
    fig, ax = plt.subplots(figsize=(9, 4.5))
    table[[m for m in MACHINES.values() if m in table]].plot.barh(ax=ax, logx=True, width=0.8)
    ax.set(
        xlabel="p50, мс (логарифмическая шкала)", ylabel="", title="Одиночная заявка: 23 поля → PD"
    )
    ax.invert_yaxis()
    ax.grid(axis="x", alpha=0.3, which="both")
    ax.legend(fontsize=8, loc="lower right")
    fig.savefig(FIG_DIR / "latency_batch1.png", dpi=120, bbox_inches="tight")
    plt.close(fig)


def plot_throughput(df: pd.DataFrame) -> None:
    sel = df[(df["mode"] == "e2e") & (df["model"] == "onnx_fp32")]
    sel = sel[(sel["device"] == "cuda") | (sel["threads"] == "1")]
    fig, ax = plt.subplots(figsize=(6.5, 4.5))
    for tag, label in MACHINES.items():
        part = sel[sel["tag"] == tag].sort_values("batch")
        if not part.empty:
            ax.plot(part["batch"], part["throughput_rps"], marker="o", label=label)
    ax.set(
        xscale="log",
        yscale="log",
        xlabel="Размер батча",
        ylabel="Клиентов в секунду",
        title="ONNX fp32: пропускная способность",
    )
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8)
    fig.savefig(FIG_DIR / "throughput_onnx.png", dpi=120, bbox_inches="tight")
    plt.close(fig)


def plot_threads(df: pd.DataFrame) -> None:
    """1 поток против потоков по умолчанию на CPU-машинах (батч 2048)."""
    sel = df[(df["mode"] == "model") & (df["batch"] == 2048) & (df["device"] == "cpu")]
    sel = sel[sel["model"].isin(["onnx_fp32", "torch_fp32"])]
    table = sel.pivot_table(index=["machine", "model"], columns="threads", values="p50_ms")
    table = table.rename(columns={"1": "1 поток", "default": "по умолчанию"})
    table.index = [f"{machine} · {model}" for machine, model in table.index]
    table.columns.name = None
    fig, ax = plt.subplots(figsize=(7, 4))
    table.plot.barh(ax=ax)
    ax.set(
        xlabel="p50, мс (батч 2048, только модель)", ylabel="", title="Число потоков в контейнере"
    )
    ax.invert_yaxis()
    ax.grid(axis="x", alpha=0.3)
    fig.savefig(FIG_DIR / "threads.png", dpi=120, bbox_inches="tight")
    plt.close(fig)


def plot_load_test(load: pd.DataFrame) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 3.8))
    for backend, part in load.groupby("backend"):
        part = part.sort_values("cpus")
        ax1.plot(part["cpus"], part["rps"], marker="o", label=backend)
        ax2.plot(part["cpus"], part["p95_ms"], marker="o", label=backend)
    ax1.set(
        xlabel="vCPU (= воркеров uvicorn)",
        ylabel="Запросов в секунду",
        title="Пропускная способность API",
    )
    ax2.set(
        xlabel="vCPU (= воркеров uvicorn)", ylabel="p95, мс", title="Задержка p95 при 32 клиентах"
    )
    ax2.set_ylim(bottom=0)
    for ax in (ax1, ax2):
        ax.set_xticks(sorted(load["cpus"].unique()))
        ax.grid(alpha=0.3, which="both")
        ax.legend()
    fig.savefig(FIG_DIR / "load_test.png", dpi=120, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    df = load_inference()
    latency = single_request_latency(df)
    plot_latency(latency)
    plot_throughput(df)
    plot_threads(df)

    summary = df[(df["mode"] == "e2e") & ((df["device"] == "cuda") | (df["threads"] == "1"))]
    summary = summary.pivot_table(
        index=["model", "batch"], columns="machine", values="p50_ms"
    ).round(3)
    summary.to_csv(BENCH_DIR / "summary_e2e_p50_ms.csv")
    logger.info("Задержка одиночной заявки, мс:\n%s", latency.round(3).to_string())

    load_path = BENCH_DIR / "load_test.csv"
    if load_path.exists():
        plot_load_test(pd.read_csv(load_path))
    logger.info("Графики: %s", FIG_DIR)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    main()
