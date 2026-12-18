"""Проверка корректности конвертации нейросети в ONNX.

Эталон — то, как модель работает после обучения: препроцессор sklearn плюс
исходная сеть PyTorch (с BatchNorm и Dropout в режиме eval). ONNX-модель
получает сырые 23 поля и сама считает признаки, поэтому проверяется сразу всё:
перенос препроцессинга в граф (src/nn/encoder.py), слияние BatchNorm и экспорт.

Проверки на отложенной выборке:
  - файл проходит onnx.checker, вход [batch, 23] и выход [batch] названы как ожидается;
  - признаки, посчитанные энкодером на torch, совпадают с sklearn (отчёт);
  - максимальное расхождение вероятностей не больше --atol;
  - доля клиентов, у которых совпал класс при рабочем пороге, не ниже --min-agreement;
  - ROC-AUC упал не больше чем на --max-auc-drop;
  - прогноз не зависит от размера батча: строки, поданные по одной, дают то же,
    что и весь test одним батчем (проверка динамической оси batch).

Для fp32-модели допуски по умолчанию почти нулевые: разница только в том, что
pandas считает признаки в float64, а граф — в float32. Квантованные модели
проверяются той же функцией с более мягкими порогами (src/nn/optimize.py).
Код возврата 1, если хоть одна проверка не прошла.

Запуск: python -m src.nn.validate_onnx models/nn/mlp.onnx --report reports/nn/onnx_validation.json
"""

import argparse
import json
import logging
import sys
from pathlib import Path

import joblib
import numpy as np
import onnx
import pandas as pd
import torch
from sklearn.metrics import roc_auc_score

from src.config import RAW_FEATURES, ROOT_DIR, TARGET, load_params, resolve
from src.nn.encoder import RawFeatureEncoder
from src.nn.model import CreditMLP, predict_proba
from src.nn.preprocessing import transform
from src.nn.runtime import NN_DIR, load_onnx_model

logger = logging.getLogger(__name__)

INPUT_NAME = "raw_features"
OUTPUT_NAME = "default_probability"


def load_torch_model(path: str | Path) -> CreditMLP:
    # weights_only=True: из файла читаются только тензоры и простые типы,
    # произвольный код при загрузке не выполняется.
    checkpoint = torch.load(path, weights_only=True)
    model = CreditMLP(**checkpoint["config"])
    model.load_state_dict(checkpoint["state_dict"])
    return model.eval()


def load_preprocessor(path: str | Path = NN_DIR / "preprocessor.joblib"):
    # joblib = pickle: грузим только собственный артефакт стадии train_nn,
    # который версионируется DVC. В сервисе этот файл не нужен.
    return joblib.load(path)


def check_graph(path: Path) -> dict:
    model = onnx.load(str(path))
    onnx.checker.check_model(model, full_check=True)
    (inp,) = model.graph.input
    (out,) = model.graph.output
    in_dims = [d.dim_param or d.dim_value for d in inp.type.tensor_type.shape.dim]
    out_dims = [d.dim_param or d.dim_value for d in out.type.tensor_type.shape.dim]
    return {
        "opset": max(o.version for o in model.opset_import if o.domain in ("", "ai.onnx")),
        "input": {"name": inp.name, "shape": in_dims},
        "output": {"name": out.name, "shape": out_dims},
        "ok": (
            inp.name == INPUT_NAME
            and out.name == OUTPUT_NAME
            and len(in_dims) == 2
            and isinstance(in_dims[0], str)
            and in_dims[1] == len(RAW_FEATURES)
            and len(out_dims) == 1
        ),
    }


def validate(
    onnx_path: Path,
    reference: CreditMLP,
    preprocessor,
    X: pd.DataFrame,
    y: np.ndarray,
    atol: float = 1e-5,
    min_agreement: float = 1.0,
    max_auc_drop: float = 1e-4,
    n_single: int = 256,
) -> dict:
    """Сравнение ONNX-модели с эталоном (sklearn-препроцессинг + PyTorch)."""
    candidate = load_onnx_model(onnx_path)
    raw = X[RAW_FEATURES].to_numpy(dtype=np.float32)
    features = transform(preprocessor, X[RAW_FEATURES])
    threshold = candidate.threshold

    graph = check_graph(onnx_path)
    with torch.no_grad():
        encoded = RawFeatureEncoder(preprocessor)(torch.from_numpy(raw)).numpy()
    ref = predict_proba(reference, features)
    got = candidate.predict_features(raw)

    diff = np.abs(ref.astype(np.float64) - got.astype(np.float64))
    agreement = float(np.mean((ref >= threshold) == (got >= threshold)))
    auc_ref, auc_got = roc_auc_score(y, ref), roc_auc_score(y, got)
    single = np.concatenate([candidate.predict_features(row[None, :]) for row in raw[:n_single]])
    batch_diff = float(np.max(np.abs(single - got[:n_single])))

    checks = {
        "graph": graph["ok"],
        "max_abs_diff": bool(diff.max() <= atol),
        "class_agreement": agreement >= min_agreement,
        "roc_auc_drop": bool(auc_ref - auc_got <= max_auc_drop),
        # Батч из одной строки и большой батч считаются разными ядрами, поэтому
        # допускаем расхождение порядка машинной точности float32.
        "batch_invariance": batch_diff <= max(atol, 1e-6),
    }
    onnx_path = Path(onnx_path).resolve()
    return {
        "model": (
            str(onnx_path.relative_to(ROOT_DIR))
            if onnx_path.is_relative_to(ROOT_DIR)
            else str(onnx_path)
        ),
        "variant": candidate.meta.get("variant"),
        "graph": graph,
        "n_rows": int(len(y)),
        "features_max_abs_diff": float(np.max(np.abs(encoded - features))),
        "max_abs_diff": float(diff.max()),
        "mean_abs_diff": float(diff.mean()),
        "class_agreement": agreement,
        "roc_auc_reference": float(auc_ref),
        "roc_auc_onnx": float(auc_got),
        "batch_invariance_max_diff": batch_diff,
        "tolerances": {"atol": atol, "min_agreement": min_agreement, "max_auc_drop": max_auc_drop},
        "checks": checks,
        "passed": all(checks.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("onnx_path", type=Path)
    parser.add_argument("--reference", type=Path, default=NN_DIR / "mlp.pt")
    parser.add_argument("--preprocessor", type=Path, default=NN_DIR / "preprocessor.joblib")
    parser.add_argument("--data", type=Path, help="CSV с признаками и таргетом (по умолчанию test)")
    parser.add_argument("--atol", type=float, default=1e-5)
    parser.add_argument("--min-agreement", type=float, default=1.0)
    parser.add_argument("--max-auc-drop", type=float, default=1e-4)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    params = load_params()
    data_path = args.data or resolve(params["data"]["processed_dir"]) / "test.csv"
    df = pd.read_csv(data_path)
    report = validate(
        args.onnx_path,
        load_torch_model(args.reference),
        load_preprocessor(args.preprocessor),
        df[RAW_FEATURES],
        df[TARGET].to_numpy(),
        atol=args.atol,
        min_agreement=args.min_agreement,
        max_auc_drop=args.max_auc_drop,
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text)
    print(text)
    if not report["passed"]:
        failed = [name for name, ok in report["checks"].items() if not ok]
        logger.error("Проверка не пройдена: %s", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
