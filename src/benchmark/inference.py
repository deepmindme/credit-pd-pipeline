"""Бенчмарк инференса: бустинг sklearn, сеть в PyTorch и в ONNX Runtime.

Для каждой модели и размера батча меряется задержка одного вызова
(p50/p95/p99) и пропускная способность (клиентов в секунду) в двух режимах:
  model — только модель на готовой матрице признаков;
  e2e   — от сырого DataFrame с 23 полями до вероятности, вместе с
          препроцессингом sklearn. Именно так работает API.

Модели:
  sklearn_gb       — текущий champion (GradientBoosting в sklearn Pipeline);
  torch_sklearn_prep — сеть PyTorch с препроцессингом sklearn, как она
                     работала сразу после обучения (до переноса признаков в граф);
  torch_fp32       — исходная сеть PyTorch (eager, с BatchNorm) с энкодером
                     признаков на torch — то же вычисление, что в ONNX;
  onnx_fp32        — та же модель в ONNX Runtime;
  onnx_int8_dynamic, onnx_int8_static, onnx_pruned, onnx_pruned_int8 —
                     варианты из стадии optimize.
Для моделей с препроцессингом внутри (torch_fp32, onnx_*) режим model —
это numpy-массив из 23 сырых полей, для sklearn — уже готовые признаки.
На GPU (--device cuda) запускаются только fp32-варианты: INT8-ядра
MatMulInteger в CUDA Execution Provider не реализованы, и ONNX Runtime молча
выполнял бы их на CPU.

Результат: reports/benchmark/inference_<tag>.csv и env_<tag>.json (железо и версии).

Запуск:
  python -m src.benchmark.inference --tag mac_m4pro --threads 1
  python -m src.benchmark.inference --tag colab_t4 --device cuda
"""

import argparse
import json
import logging
import os
import platform
import subprocess
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np
import onnxruntime as ort
import pandas as pd
import sklearn
import torch
from torch import nn

from src.config import RAW_FEATURES, load_params, resolve
from src.models.predict import load_model
from src.nn.encoder import RawFeatureEncoder
from src.nn.preprocessing import transform
from src.nn.runtime import NN_DIR, load_onnx_model
from src.nn.validate_onnx import load_preprocessor, load_torch_model

logger = logging.getLogger(__name__)

OUT_DIR = resolve("reports/benchmark")
ONNX_VARIANTS = {
    "onnx_fp32": "mlp.onnx",
    "onnx_int8_dynamic": "mlp_int8_dynamic.onnx",
    "onnx_int8_static": "mlp_int8_static.onnx",
    "onnx_pruned": "mlp_pruned.onnx",
    "onnx_pruned_int8": "mlp_pruned_int8.onnx",
}


@dataclass
class Candidate:
    name: str
    model_fn: Callable[[np.ndarray], np.ndarray]
    e2e_fn: Callable[[pd.DataFrame], np.ndarray]
    prepare: Callable[[pd.DataFrame], np.ndarray]


def cpu_name() -> str:
    if platform.system() == "Darwin":
        out = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True
        )
        return out.stdout.strip()
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def environment(device: str, threads: int) -> dict:
    env = {
        "cpu": cpu_name(),
        "logical_cores": os.cpu_count(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "device": device,
        "threads": threads or "default",
        "torch": torch.__version__,
        "onnxruntime": ort.__version__,
        "ort_providers": ort.get_available_providers(),
        "sklearn": sklearn.__version__,
    }
    if device == "cuda":
        env["gpu"] = torch.cuda.get_device_name(0)
    return env


def sklearn_candidate() -> Candidate:
    loaded = load_model(resolve("models/model.joblib"))
    pipeline = loaded.model.estimator_  # TunedThresholdClassifierCV -> Pipeline
    preprocess, classifier = pipeline[:-1], pipeline[-1]
    return Candidate(
        name="sklearn_gb",
        model_fn=lambda F: classifier.predict_proba(F)[:, 1],
        e2e_fn=loaded.predict_proba,
        prepare=preprocess.transform,
    )


def raw_array(X: pd.DataFrame) -> np.ndarray:
    return X[RAW_FEATURES].to_numpy(dtype=np.float32)


def torch_candidates(device: str) -> list[Candidate]:
    preprocessor = load_preprocessor()
    mlp = load_torch_model(NN_DIR / "mlp.pt").to(device)
    full = nn.Sequential(RawFeatureEncoder(preprocessor), mlp).to(device).eval()

    def runner(module):
        @torch.no_grad()
        def run(features: np.ndarray) -> np.ndarray:
            # Копирование на GPU и обратно входит в замер: в сервисе без него никак.
            x = torch.from_numpy(features).to(device)
            return torch.sigmoid(module(x)).cpu().numpy()

        return run

    run_mlp, run_full = runner(mlp), runner(full)
    return [
        Candidate(
            name="torch_sklearn_prep",
            model_fn=run_mlp,
            e2e_fn=lambda X: run_mlp(transform(preprocessor, X)),
            prepare=lambda X: transform(preprocessor, X),
        ),
        Candidate(
            name="torch_fp32",
            model_fn=run_full,
            e2e_fn=lambda X: run_full(raw_array(X)),
            prepare=raw_array,
        ),
    ]


def onnx_candidate(name: str, filename: str, device: str, threads: int | None) -> Candidate:
    providers = ["CPUExecutionProvider"]
    if device == "cuda":
        # onnxruntime-gpu из pip берёт CUDA/cuDNN из пакетов nvidia-*, которые
        # ставятся вместе с torch; preload_dlls подгружает их заранее.
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    model = load_onnx_model(NN_DIR / filename, threads=threads, providers=providers)
    if device == "cuda" and model.session.get_providers()[0] != "CUDAExecutionProvider":
        raise RuntimeError(
            "CUDAExecutionProvider не загрузился (причина — в логе ONNX Runtime выше): "
            "нужны onnxruntime-gpu и совместимые CUDA/cuDNN, например onnxruntime-gpu[cuda,cudnn]"
        )
    return Candidate(
        name=name,
        model_fn=model.predict_features,
        e2e_fn=model.predict_proba,
        prepare=raw_array,
    )


def time_calls(fn, arg, warmup: int, min_iters: int, min_seconds: float, max_iters: int):
    for _ in range(warmup):
        fn(arg)
    timings = []
    started = time.perf_counter()
    while len(timings) < max_iters:
        t0 = time.perf_counter_ns()
        fn(arg)
        timings.append(time.perf_counter_ns() - t0)
        if len(timings) >= min_iters and time.perf_counter() - started >= min_seconds:
            break
    return np.array(timings) / 1e6  # мс


def run(args) -> pd.DataFrame:
    threads = args.threads or None
    if threads:
        torch.set_num_threads(threads)
    params = load_params()
    test = pd.read_csv(resolve(params["data"]["processed_dir"]) / "test.csv")[RAW_FEATURES]

    candidates = torch_candidates(args.device)
    gpu_safe = {"onnx_fp32", "onnx_pruned"}
    for name, filename in ONNX_VARIANTS.items():
        if args.device == "cpu" or name in gpu_safe:
            candidates.append(onnx_candidate(name, filename, args.device, threads))
    if args.device == "cpu":
        candidates.insert(0, sklearn_candidate())

    rng = np.random.default_rng(42)
    rows = []
    for batch in args.batches:
        X = test.iloc[rng.choice(len(test), size=batch, replace=batch > len(test))]
        X = X.reset_index(drop=True)
        for cand in candidates:
            features = cand.prepare(X)
            for mode, fn, arg in (("model", cand.model_fn, features), ("e2e", cand.e2e_fn, X)):
                ms = time_calls(
                    fn, arg, args.warmup, args.min_iters, args.min_seconds, args.max_iters
                )
                rows.append(
                    {
                        "tag": args.tag,
                        "device": args.device,
                        "threads": args.threads or "default",
                        "model": cand.name,
                        "mode": mode,
                        "batch": batch,
                        "iters": len(ms),
                        "p50_ms": np.percentile(ms, 50),
                        "p95_ms": np.percentile(ms, 95),
                        "p99_ms": np.percentile(ms, 99),
                        "mean_ms": ms.mean(),
                        "throughput_rps": batch / (ms.mean() / 1e3),
                    }
                )
                logger.info(
                    "%-18s %-5s batch=%-5d p50=%8.3f мс p95=%8.3f мс %10.0f клиентов/с",
                    cand.name,
                    mode,
                    batch,
                    rows[-1]["p50_ms"],
                    rows[-1]["p95_ms"],
                    rows[-1]["throughput_rps"],
                )
    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tag", required=True, help="метка машины, например mac_m4pro")
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--threads", type=int, default=0, help="0 — по умолчанию библиотеки")
    parser.add_argument("--batches", type=int, nargs="+", default=[1, 32, 256, 2048])
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--min-iters", type=int, default=50)
    parser.add_argument("--min-seconds", type=float, default=1.0)
    parser.add_argument("--max-iters", type=int, default=3000)
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = environment(args.device, args.threads)
    logger.info("Окружение: %s", env)
    results = run(args)
    suffix = args.tag if not args.threads else f"{args.tag}_t{args.threads}"
    results.round(4).to_csv(OUT_DIR / f"inference_{suffix}.csv", index=False)
    (OUT_DIR / f"env_{suffix}.json").write_text(json.dumps(env, indent=2, ensure_ascii=False))
    logger.info("Сохранено: %s", OUT_DIR / f"inference_{suffix}.csv")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
