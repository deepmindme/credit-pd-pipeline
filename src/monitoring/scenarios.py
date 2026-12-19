"""Сценарии «новых данных» для проверки мониторинга.

Реальных потоков заявок у нас нет, поэтому новые данные имитируются на
отложенной выборке. Сценарии различаются тем, что именно меняется:

  data drift    — меняется P(X): портфель другой, связь признаков с дефолтом
                  та же. Ловится сравнением распределений признаков без меток.
  concept drift — P(X) прежнее, меняется P(y | X). По признакам его не видно,
                  только по качеству модели, когда приходят метки.
"""

import numpy as np
import pandas as pd

from src.config import PAY_STATUS_COLUMNS, TARGET


def apply_drift(df: pd.DataFrame, seed: int) -> pd.DataFrame:
    """Data drift, сценарий «ухудшение портфеля»: так могли бы выглядеть
    данные после маркетинговой акции для молодых клиентов в период спада."""
    rng = np.random.default_rng(seed)
    df = df.copy()
    df["AGE"] = np.clip(df["AGE"] - rng.integers(5, 12, len(df)), 21, 100)
    df["LIMIT_BAL"] = np.maximum((df["LIMIT_BAL"] * 0.6).round(-4), 10_000)
    worse = rng.random(len(df)) < 0.35
    for col in PAY_STATUS_COLUMNS:
        df.loc[worse, col] = np.clip(df.loc[worse, col] + 2, -2, 8)
    return df


def apply_concept_drift(df: pd.DataFrame, seed: int, strength: float) -> pd.DataFrame:
    """Concept drift, сценарий «кризис»: признаки клиентов не меняются, но
    часть аккуратных плательщиков (PAY_0 <= 0) уходит в дефолт, а часть
    просрочивших расплачивается (реструктуризация). Главная зависимость,
    которую выучила модель, «просрочка → дефолт», ослабевает.

    strength — доля меток, которые переворачиваются в каждой из двух групп.
    """
    rng = np.random.default_rng(seed)
    df = df.copy()
    clean_payers = (df["PAY_0"] <= 0) & (df[TARGET] == 0)
    late_payers = (df["PAY_0"] > 0) & (df[TARGET] == 1)
    df.loc[clean_payers & (rng.random(len(df)) < strength), TARGET] = 1
    df.loc[late_payers & (rng.random(len(df)) < strength), TARGET] = 0
    return df
