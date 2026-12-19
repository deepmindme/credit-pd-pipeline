"""Инференс нейросети через ONNX Runtime.

Граф ONNX содержит и препроцессинг (src/nn/encoder.py), и сеть: на вход
подаются 23 исходных поля клиента, на выходе вероятность дефолта. Поэтому
здесь не нужны ни torch, ни sklearn, ни pickle-файлы — модуль используется
в API и в бенчмарках с минимальными зависимостями.

Порог, имя эксперимента и вариант модели (fp32, int8, ...) записаны в
метаданные ONNX-файла при экспорте, так что файл модели самодостаточен.

pandas импортируется только внутри методов для DataFrame (бенчмарки,
скрипты): API работает через predict_features, и образу api-onnx pandas
не нужен.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import onnxruntime as ort

from src.config import RAW_FEATURES, resolve

if TYPE_CHECKING:
    import pandas as pd

NN_DIR = resolve("models/nn")
DEFAULT_ONNX_PATH = NN_DIR / "mlp.onnx"


def make_session(
    path: str | Path, threads: int | None = None, providers: list[str] | None = None
) -> ort.InferenceSession:
    options = ort.SessionOptions()
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    if threads is not None:
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
    return ort.InferenceSession(
        str(path), sess_options=options, providers=providers or ["CPUExecutionProvider"]
    )


def read_metadata(session: ort.InferenceSession) -> dict:
    props = session.get_modelmeta().custom_metadata_map
    return {k: json.loads(v) for k, v in props.items()}


@dataclass
class OnnxPDModel:
    """Тот же интерфейс, что у LoadedModel из src/models/predict.py."""

    session: ort.InferenceSession
    threshold: float
    meta: dict

    def predict_features(self, raw: np.ndarray) -> np.ndarray:
        """Прогон матрицы [n, 23] в порядке RAW_FEATURES (float32)."""
        return self.session.run(None, {self.session.get_inputs()[0].name: raw})[0]

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        return self.predict_features(X[RAW_FEATURES].to_numpy(dtype=np.float32))

    def predict(self, X: pd.DataFrame) -> pd.DataFrame:
        import pandas as pd

        proba = self.predict_proba(X)
        return pd.DataFrame(
            {
                "default_probability": proba,
                "default_prediction": (proba >= self.threshold).astype(int),
            },
            index=X.index,
        )


def load_onnx_model(
    path: str | Path = DEFAULT_ONNX_PATH,
    threads: int | None = None,
    providers: list[str] | None = None,
) -> OnnxPDModel:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(2, "No such file", str(path))
    if threads is None and os.getenv("ORT_THREADS"):
        threads = int(os.environ["ORT_THREADS"])
    session = make_session(path, threads, providers)
    meta = read_metadata(session)
    return OnnxPDModel(session=session, threshold=float(meta["threshold"]), meta=meta)
