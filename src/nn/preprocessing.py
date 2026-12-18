"""Препроцессинг для нейросети.

Берётся тот же FeatureBuilder и ColumnTransformer, что у моделей sklearn,
но перед масштабированием денежные суммы сжимаются логарифмом. У BILL_AMT и
PAY_AMT очень тяжёлые хвосты: после StandardScaler почти все клиенты попадают
в узкий диапазон около нуля, а единичные выбросы дают значения порядка 20–50.
Деревьям это не мешает, а сети мешает.

Модуль не импортирует torch: он нужен и в API, где torch не установлен.
"""

import numpy as np
import pandas as pd
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer

from src.config import BILL_COLUMNS, PAY_AMT_COLUMNS
from src.features.build_features import DEFAULT_AGE_BINS, FeatureBuilder, feature_columns
from src.models.pipeline import create_preprocessor

MONEY_COLUMNS = ["LIMIT_BAL", *BILL_COLUMNS, *PAY_AMT_COLUMNS]


def signed_log1p(df: pd.DataFrame) -> pd.DataFrame:
    """sign(x)·log(1 + |x|): BILL_AMT бывают отрицательными (переплата)."""
    df = df.copy()
    values = df[MONEY_COLUMNS].to_numpy(dtype=float)
    df[MONEY_COLUMNS] = np.sign(values) * np.log1p(np.abs(values))
    return df


def create_nn_preprocessor(log_amounts: bool = True, age_bins=DEFAULT_AGE_BINS) -> Pipeline:
    numeric, categorical = feature_columns(add_features=True)
    steps = [("features", FeatureBuilder(add_features=True, age_bins=age_bins))]
    if log_amounts:
        steps.append(("log_amounts", FunctionTransformer(signed_log1p)))
    steps.append(("preprocessor", create_preprocessor(numeric, categorical)))
    return Pipeline(steps)


def transform(preprocessor: Pipeline, X: pd.DataFrame) -> np.ndarray:
    """Матрица признаков для сети: float32, как ждёт и PyTorch, и граф ONNX."""
    return np.ascontiguousarray(preprocessor.transform(X), dtype=np.float32)
