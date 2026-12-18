"""Стадия optimize: квантизация и pruning ONNX-модели, сравнение до/после.

Варианты (все в models/nn/):
  mlp_int8_dynamic.onnx — динамическая INT8-квантизация: веса хранятся в int8,
      масштаб активаций считается на лету для каждого батча. Калибровка не нужна.
  mlp_int8_static.onnx  — статическая INT8 (формат QDQ): масштабы активаций
      фиксируются заранее по калибровочной выборке из train.
  mlp_pruned.onnx       — структурный pruning: из каждого скрытого слоя
      удаляется доля нейронов с наименьшей важностью, сеть дообучается.
      Нейроны вырезаются физически (матрицы становятся меньше), а не
      зануляются масками: маски torch.nn.utils.prune не уменьшают ни
      файл, ни объём вычислений в плотном Gemm.
  mlp_pruned_int8.onnx  — pruning + динамическая квантизация.

Для каждого варианта считаются размер файла, число параметров, качество на
test и согласие с исходной fp32-моделью. Скорость меряется отдельно
(src/benchmark/inference.py), потому что зависит от железа.

Запуск: python -m src.nn.optimize
"""

import json
import logging
import tempfile
from pathlib import Path

import numpy as np
import onnx
import pandas as pd
import torch
from onnxruntime.quantization import (
    CalibrationDataReader,
    QuantFormat,
    QuantType,
    quantize_dynamic,
    quantize_static,
)
from onnxruntime.quantization.shape_inference import quant_pre_process
from sklearn.model_selection import train_test_split
from torch import nn

from src.config import RAW_FEATURES, TARGET, load_params, resolve
from src.models.metrics import classification_metrics
from src.nn.export_onnx import export_to_onnx
from src.nn.model import CreditMLP, TrainConfig, fit_mlp, predict_proba
from src.nn.preprocessing import transform
from src.nn.runtime import NN_DIR, load_onnx_model
from src.nn.train import f1_optimal_threshold
from src.nn.validate_onnx import load_preprocessor, load_torch_model, validate

logger = logging.getLogger(__name__)

# Квантуются только матричные умножения сети. Арифметика признаков в начале
# графа (деления на лимит, суммы, логарифм) остаётся во float32: в int8 доли
# вроде UTIL_LAST потеряли бы точность без всякого выигрыша в скорости.
QUANTIZED_OPS = ["Gemm", "MatMul"]


class FeatureReader(CalibrationDataReader):
    """Калибровочные батчи для статической квантизации."""

    def __init__(self, features: np.ndarray, input_name: str, batch_size: int = 256):
        self.batches = iter(
            [
                {input_name: features[i : i + batch_size]}
                for i in range(0, len(features), batch_size)
            ]
        )

    def get_next(self):
        return next(self.batches, None)


def copy_metadata(src: Path, dst: Path, **updates) -> None:
    """Квантизаторы ONNX Runtime теряют metadata_props, возвращаем их."""
    meta = {p.key: p.value for p in onnx.load(str(src)).metadata_props}
    meta.update({k: json.dumps(v) for k, v in updates.items()})
    model = onnx.load(str(dst))
    del model.metadata_props[:]
    onnx.helper.set_model_props(model, meta)
    onnx.save(model, str(dst))


def quantize_dynamic_int8(src: Path, dst: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        prepared = Path(tmp) / "prepared.onnx"
        quant_pre_process(str(src), str(prepared), skip_symbolic_shape=True)
        quantize_dynamic(
            str(prepared),
            str(dst),
            weight_type=QuantType.QInt8,
            op_types_to_quantize=QUANTIZED_OPS,
        )
    copy_metadata(src, dst, variant=dst.stem.removeprefix("mlp_"))


def quantize_static_int8(src: Path, dst: Path, calibration: np.ndarray) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        prepared = Path(tmp) / "prepared.onnx"
        quant_pre_process(str(src), str(prepared), skip_symbolic_shape=True)
        input_name = onnx.load(str(prepared)).graph.input[0].name
        quantize_static(
            str(prepared),
            str(dst),
            FeatureReader(calibration, input_name),
            quant_format=QuantFormat.QDQ,
            activation_type=QuantType.QInt8,
            weight_type=QuantType.QInt8,
            per_channel=True,
            op_types_to_quantize=QUANTIZED_OPS,
        )
    copy_metadata(src, dst, variant="int8_static")


def neuron_importance(bn: nn.BatchNorm1d, next_linear: nn.Linear) -> torch.Tensor:
    """Важность нейрона: |γ| из BatchNorm (насколько он вообще «включён») на
    норму его исходящих весов (насколько он влияет на следующий слой)."""
    return bn.weight.detach().abs() * next_linear.weight.detach().norm(dim=0)


def prune_neurons(model: CreditMLP, ratio: float) -> CreditMLP:
    """Новая сеть, в которой из каждого скрытого слоя оставлены
    (1 − ratio) самых важных нейронов вместе с их весами и статистиками BN."""
    linears = [m for m in model.net if isinstance(m, nn.Linear)]
    norms = [m for m in model.net if isinstance(m, nn.BatchNorm1d)]
    keep = []
    for k, bn in enumerate(norms):
        importance = neuron_importance(bn, linears[k + 1])
        n_keep = max(1, round(len(importance) * (1 - ratio)))
        keep.append(torch.argsort(importance, descending=True)[:n_keep].sort().values)

    pruned = CreditMLP(model.n_features, [len(idx) for idx in keep], model.dropout)
    new_linears = [m for m in pruned.net if isinstance(m, nn.Linear)]
    new_norms = [m for m in pruned.net if isinstance(m, nn.BatchNorm1d)]
    with torch.no_grad():
        prev = torch.arange(model.n_features)
        for k, idx in enumerate(keep):
            new_linears[k].weight.copy_(linears[k].weight[idx][:, prev])
            new_linears[k].bias.copy_(linears[k].bias[idx])
            for name in ("weight", "bias", "running_mean", "running_var"):
                getattr(new_norms[k], name).copy_(getattr(norms[k], name)[idx])
            prev = idx
        new_linears[-1].weight.copy_(linears[-1].weight[:, prev])
        new_linears[-1].bias.copy_(linears[-1].bias)
    return pruned.eval()


def prune_and_finetune(original: CreditMLP, ratio: float, data: tuple, params: dict):
    """Pruning + дообучение с уменьшенным шагом: сеть уже близка к оптимуму,
    большой шаг разрушил бы оставшиеся веса. Возвращает сеть и строку отчёта."""
    F_fit, y_fit, F_stop, y_stop, X_test, y_test, preprocessor = data
    opt = params["nn"]["optimize"]
    pruned = prune_neurons(original, ratio)
    auc_before = classification_metrics(y_stop, predict_proba(pruned, F_stop))["roc_auc"]
    cfg = TrainConfig(
        hidden=pruned.hidden,
        dropout=pruned.dropout,
        lr=params["nn"]["lr"] * opt["finetune_lr_factor"],
        weight_decay=params["nn"]["weight_decay"],
        batch_size=params["nn"]["batch_size"],
        max_epochs=opt["finetune_epochs"],
        patience=params["nn"]["patience"],
    )
    pruned, history = fit_mlp(F_fit, y_fit, F_stop, y_stop, cfg, params["seed"], model=pruned)
    test_proba = predict_proba(pruned, transform(preprocessor, X_test))
    test = classification_metrics(y_test, test_proba)
    row = {
        "prune_ratio": ratio,
        "hidden": "x".join(map(str, pruned.hidden)),
        # Как в ONNX после слияния BatchNorm: только веса и смещения Linear.
        "n_params": sum(
            p.numel() for m in pruned.net if isinstance(m, nn.Linear) for p in m.parameters()
        ),
        "val_roc_auc_before_finetune": round(float(auc_before), 4),
        "val_roc_auc": max(h["val_roc_auc"] for h in history),
        "test_roc_auc": test["roc_auc"],
        "test_brier": test["brier"],
        "finetune_epochs": len(history),
    }
    return pruned, row


def n_params(path: Path) -> int:
    """Число весов fp32-графа. У квантованных моделей в initializer'ах есть ещё
    scale и zero_point, поэтому для них считаем по исходной fp32-модели."""
    model = onnx.load(str(path))
    # Только float-тензоры: int64-константы формы для Reshape весами не являются.
    weights = [i for i in model.graph.initializer if i.data_type == onnx.TensorProto.FLOAT]
    return int(sum(np.prod(init.dims) for init in weights))


def describe(
    path: Path,
    source: Path,
    X: pd.DataFrame,
    y: np.ndarray,
    reference: np.ndarray,
    ref_threshold: float,
) -> dict:
    """Размер, качество на test и согласие с исходной fp32-моделью."""
    model = load_onnx_model(path)
    proba = model.predict_proba(X)
    metrics = classification_metrics(y, proba, model.threshold)
    agreement = (proba >= model.threshold) == (reference >= ref_threshold)
    return {
        "variant": model.meta["variant"],
        "file": path.name,
        "size_kb": round(path.stat().st_size / 1024, 1),
        "n_params": n_params(source),
        "roc_auc": metrics["roc_auc"],
        "f1": metrics["f1"],
        "precision": metrics["precision"],
        "recall": metrics["recall"],
        "brier": metrics["brier"],
        "threshold": model.threshold,
        "max_abs_diff_vs_fp32": float(np.max(np.abs(proba - reference))),
        "class_agreement_vs_fp32": float(np.mean(agreement)),
    }


def main() -> None:
    params = load_params()
    opt = params["nn"]["optimize"]
    seed = params["seed"]
    processed_dir = resolve(params["data"]["processed_dir"])
    train = pd.read_csv(processed_dir / "train.csv")
    test = pd.read_csv(processed_dir / "test.csv")
    X_test, y_test = test[RAW_FEATURES], test[TARGET].to_numpy()

    fp32_path = NN_DIR / "mlp.onnx"
    fp32 = load_onnx_model(fp32_path)
    reference = fp32.predict_proba(X_test)
    preprocessor = load_preprocessor()

    # Та же разбивка train, что и при обучении финальной сети в train_nn.
    X_fit, X_stop, y_fit, y_stop = train_test_split(
        train[RAW_FEATURES],
        train[TARGET].to_numpy(),
        test_size=params["nn"]["val_size"],
        stratify=train[TARGET],
        random_state=seed,
    )
    F_fit, F_stop = transform(preprocessor, X_fit), transform(preprocessor, X_stop)

    quantize_dynamic_int8(fp32_path, NN_DIR / "mlp_int8_dynamic.onnx")
    # Граф принимает сырые поля, поэтому и калибровка идёт на сырых полях.
    rng = np.random.default_rng(seed)
    rows = rng.choice(len(X_fit), size=opt["calibration_rows"], replace=False)
    calibration = X_fit.iloc[rows].to_numpy(dtype=np.float32)
    quantize_static_int8(fp32_path, NN_DIR / "mlp_int8_static.onnx", calibration)

    # Перебор доли удаляемых нейронов — для отчёта о компромиссе размер/качество.
    # В продакшен идёт вариант с prune_ratio из params.yaml.
    original = load_torch_model(NN_DIR / "mlp.pt")
    data = (F_fit, y_fit, F_stop, y_stop, X_test, y_test, preprocessor)
    sweep = [prune_and_finetune(original, r, data, params)[1] for r in opt["prune_sweep"]]
    pruned, chosen = prune_and_finetune(original, opt["prune_ratio"], data, params)
    history_len = chosen["finetune_epochs"]
    # После дообучения распределение скоров сдвигается, поэтому порог для
    # прореженной сети подбирается заново по F1, на той же части train,
    # что и ранняя остановка (test не используется).
    pruned_threshold = f1_optimal_threshold(y_stop, predict_proba(pruned, F_stop))
    pruned_path = NN_DIR / "mlp_pruned.onnx"
    metadata = {k: v for k, v in fp32.meta.items() if k != "inputs"}
    export_to_onnx(
        pruned,
        preprocessor,
        pruned_path,
        {**metadata, "variant": "pruned", "threshold": pruned_threshold},
    )
    torch.save(
        {"config": pruned.config(), "state_dict": pruned.state_dict()}, NN_DIR / "mlp_pruned.pt"
    )
    quantize_dynamic_int8(pruned_path, NN_DIR / "mlp_pruned_int8.onnx")

    # Корректность конвертации прореженной сети — так же строго, как у исходной.
    pruned_check = validate(pruned_path, pruned, preprocessor, X_test, y_test)
    if not pruned_check["passed"]:
        raise SystemExit(f"Экспорт прореженной сети не прошёл проверку: {pruned_check['checks']}")

    variants = [
        (fp32_path, fp32_path),
        (NN_DIR / "mlp_int8_dynamic.onnx", fp32_path),
        (NN_DIR / "mlp_int8_static.onnx", fp32_path),
        (pruned_path, pruned_path),
        (NN_DIR / "mlp_pruned_int8.onnx", pruned_path),
    ]
    table = pd.DataFrame(
        [describe(p, src, X_test, y_test, reference, fp32.threshold) for p, src in variants]
    )
    reports_dir = resolve("reports/nn")
    table.round(6).to_csv(reports_dir / "optimization.csv", index=False)
    pd.DataFrame(sweep).round(4).to_csv(reports_dir / "pruning_sweep.csv", index=False)
    summary = {
        "prune_ratio": opt["prune_ratio"],
        "pruned_hidden": list(pruned.hidden),
        "pruned_val_roc_auc_before_finetune": chosen["val_roc_auc_before_finetune"],
        "pruned_finetune_epochs": history_len,
        "variants": {
            row["variant"]: {
                k: (round(v, 4) if isinstance(v, float) else v) for k, v in row.items()
            }
            for row in table.to_dict("records")
        },
    }
    (reports_dir / "optimization.json").write_text(json.dumps(summary, indent=2))
    logger.info("Сравнение вариантов:\n%s", table.round(4).to_string(index=False))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
