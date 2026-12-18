"""Стадия export_onnx: конвертация MLP в ONNX, проверка и регистрация в MLflow.

  1. В граф собираются препроцессинг (RawFeatureEncoder — признаки, логарифм
     сумм, импутеры, StandardScaler, one-hot с параметрами обученного
     препроцессора sklearn) и сама сеть. У сети BatchNorm вклеен в Linear,
     Dropout убран, на выходе сигмоида (fuse_for_inference).
  2. torch.onnx.export (dynamo) с динамической осью batch: одна и та же
     модель обслуживает и одиночную заявку, и пачку из тысяч клиентов.
  3. В метаданные ONNX-файла пишутся порог, имя эксперимента, вариант модели
     и порядок входных полей, чтобы сервису не нужен был отдельный json.
  4. Проверка src.nn.validate_onnx на test; если она не пройдена, стадия
     падает и дальше по пайплайну модель не идёт.
  5. Модель логируется в run обучения (mlflow.onnx) и регистрируется в Model
     Registry как credit-default-pd-onnx с алиасом challenger: champion пока
     остаётся бустинг, у которого ROC-AUC выше.

Запуск: python -m src.nn.export_onnx
"""

import json
import logging
from pathlib import Path

import mlflow
import onnx
import pandas as pd
import torch
from mlflow.tracking import MlflowClient
from torch import nn

from src.config import RAW_FEATURES, TARGET, load_params, resolve
from src.nn.encoder import RawFeatureEncoder
from src.nn.model import CreditMLP, fuse_for_inference
from src.nn.runtime import NN_DIR
from src.nn.validate_onnx import (
    INPUT_NAME,
    OUTPUT_NAME,
    load_preprocessor,
    load_torch_model,
    validate,
)

logger = logging.getLogger(__name__)

OPSET = 18
REGISTERED_NAME = "credit-default-pd-onnx"


def strip_debug_info(model: onnx.ModelProto) -> None:
    """Dynamo-экспортёр пишет в каждый узел стектрейс Python с абсолютными
    путями к файлам. Это больше половины размера файла и заодно утечка
    структуры локальной машины в артефакт, поэтому перед сохранением чистим."""
    nodes = list(model.graph.node) + [n for f in model.functions for n in f.node]
    for node in nodes:
        del node.metadata_props[:]
        node.doc_string = ""
    model.doc_string = ""


def export_to_onnx(model: CreditMLP, preprocessor, path: Path, metadata: dict) -> onnx.ModelProto:
    full = nn.Sequential(RawFeatureEncoder(preprocessor), fuse_for_inference(model)).eval()
    example = torch.zeros(8, len(RAW_FEATURES))
    batch = torch.export.Dim("batch", min=1)
    program = torch.onnx.export(
        full,
        (example,),
        input_names=[INPUT_NAME],
        output_names=[OUTPUT_NAME],
        dynamic_shapes=({0: batch},),
        opset_version=OPSET,
        dynamo=True,
        external_data=False,
        verbose=False,
    )
    onnx_model = program.model_proto
    strip_debug_info(onnx_model)
    onnx.helper.set_model_props(
        onnx_model, {k: json.dumps(v) for k, v in {**metadata, "inputs": RAW_FEATURES}.items()}
    )
    onnx.save(onnx_model, str(path))
    return onnx_model


def register(onnx_model: onnx.ModelProto, run_id: str, example, report: dict) -> str:
    with mlflow.start_run(run_id=run_id):
        info = mlflow.onnx.log_model(onnx_model, name="onnx_model", input_example=example)
        mlflow.log_metrics(
            {
                "onnx_max_abs_diff": report["max_abs_diff"],
                "onnx_class_agreement": report["class_agreement"],
            }
        )
    version = mlflow.register_model(info.model_uri, REGISTERED_NAME)
    MlflowClient().set_registered_model_alias(REGISTERED_NAME, "challenger", version.version)
    return version.version


def main() -> None:
    params = load_params()
    meta = json.loads((NN_DIR / "nn_meta.json").read_text())
    model = load_torch_model(NN_DIR / "mlp.pt")
    preprocessor = load_preprocessor()
    test = pd.read_csv(resolve(params["data"]["processed_dir"]) / "test.csv")

    onnx_path = NN_DIR / "mlp.onnx"
    onnx_model = export_to_onnx(
        model,
        preprocessor,
        onnx_path,
        {
            "experiment": meta["experiment"],
            "variant": "fp32",
            "threshold": meta["threshold"],
            "mlflow_run_id": meta["mlflow_run_id"],
        },
    )

    report = validate(onnx_path, model, preprocessor, test[RAW_FEATURES], test[TARGET].to_numpy())
    reports_dir = resolve("reports/nn")
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "onnx_validation.json").write_text(json.dumps(report, indent=2))
    if not report["passed"]:
        failed = [name for name, ok in report["checks"].items() if not ok]
        raise SystemExit(f"Конвертация в ONNX не прошла проверку: {failed}")

    mlflow.set_tracking_uri(params["mlflow"]["tracking_uri"])
    example = test[RAW_FEATURES].head(3).to_numpy(dtype="float32")
    version = register(onnx_model, meta["mlflow_run_id"], example, report)
    logger.info(
        "ONNX (opset %d) сохранена в %s: max|Δp| = %.2e, совпадение классов %.4f, "
        "зарегистрирована как %s v%s",
        OPSET,
        onnx_path,
        report["max_abs_diff"],
        report["class_agreement"],
        REGISTERED_NAME,
        version,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("mlflow").setLevel(logging.WARNING)
    main()
