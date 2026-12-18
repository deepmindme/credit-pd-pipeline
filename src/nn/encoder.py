"""Препроцессинг нейросети, переписанный на torch для экспорта в граф ONNX.

Бенчмарк показал, что при одиночной заявке препроцессинг sklearn (pandas,
FeatureBuilder, ColumnTransformer) занимает ~4 мс, а сама сеть в ONNX Runtime —
единицы микросекунд. Поэтому все преобразования перенесены в граф: ONNX-модель
принимает 23 исходных поля клиента и сразу отдаёт вероятность дефолта.

RawFeatureEncoder строится по уже обученному препроцессору sklearn и берёт из
него все параметры (медианы, средние, масштабы, категории), то есть ничего не
обучает заново. Совпадение с sklearn проверяется в src/nn/validate_onnx.py.

Ограничение: граф рассчитан на заполненные поля. Пропуск в сырых данных
pandas при агрегации (max, mean) пропускает, а torch распространяет NaN.
В API пропусков быть не может — все 23 поля обязательны в схеме запроса.
"""

import torch
from sklearn.pipeline import Pipeline
from torch import nn

from src.config import BILL_COLUMNS, PAY_AMT_COLUMNS, PAY_STATUS_COLUMNS, RAW_FEATURES
from src.nn.preprocessing import MONEY_COLUMNS


def _const(values) -> torch.Tensor:
    return torch.tensor(list(values), dtype=torch.float32)


class RawFeatureEncoder(nn.Module):
    def __init__(self, preprocessor: Pipeline):
        super().__init__()
        steps = dict(preprocessor.steps)
        self.age_bins = [float(b) for b in steps["features"].age_bins]
        self.log_amounts = "log_amounts" in steps

        transformers = {
            name: (trans, cols) for name, trans, cols in steps["preprocessor"].transformers_
        }
        num_pipe, numeric = transformers["num"]
        cat_pipe, categorical = transformers["cat"]
        scaler = num_pipe.named_steps["scaler"]
        self.register_buffer("median", _const(num_pipe.named_steps["imputer"].statistics_))
        self.register_buffer("mean", _const(scaler.mean_))
        self.register_buffer("scale", _const(scaler.scale_))
        self.register_buffer("money_mask", torch.tensor([c in MONEY_COLUMNS for c in numeric]))

        self.col = {name: i for i, name in enumerate(RAW_FEATURES)}
        # Числовой блок sklearn = исходные числовые поля, затем новые признаки.
        self.raw_numeric_idx = [self.col[c] for c in numeric if c in self.col]
        self.engineered_cols = [c for c in numeric if c not in self.col]
        assert numeric == [RAW_FEATURES[i] for i in self.raw_numeric_idx] + self.engineered_cols

        self.pay_idx = [self.col[c] for c in PAY_STATUS_COLUMNS]
        self.bill_idx = [self.col[c] for c in BILL_COLUMNS]
        self.amt_idx = [self.col[c] for c in PAY_AMT_COLUMNS]

        most_frequent = cat_pipe.named_steps["imputer"].statistics_
        categories = cat_pipe.named_steps["onehot"].categories_
        self.categorical = list(categorical)
        self.most_frequent = {}
        for name, cats, mf in zip(categorical, categories, most_frequent):
            if name == "AGE_BIN":
                # Метки вида '26-30' -> интервал (25, 30], как в pd.cut.
                bounds = [[float(v) for v in label.split("-")] for label in cats]
                self.register_buffer("age_low", _const(b[0] - 1 for b in bounds))
                self.register_buffer("age_high", _const(b[1] for b in bounds))
                self.register_buffer("age_mf", torch.tensor([label == mf for label in cats]))
            else:
                self.register_buffer(f"cats_{name}", _const(cats))
                self.most_frequent[name] = float(mf)

    def engineered(self, x: torch.Tensor) -> dict[str, torch.Tensor]:
        """То же, что add_payment_history_features из build_features.py."""
        pay = x[:, self.pay_idx]
        bills = x[:, self.bill_idx]
        amounts = x[:, self.amt_idx]
        limit = x[:, self.col["LIMIT_BAL"]].clamp(min=1)

        # PAY_AMT1..5 гасят счета BILL_AMT2..6 (см. комментарий в build_features.py).
        paid = amounts[:, :5].sum(dim=1)
        owed = bills[:, 1:].clamp(min=0).sum(dim=1)
        has_debt = owed > 0
        ratio = torch.where(has_debt, paid / torch.where(has_debt, owed, 1.0), 1.0)

        def count(mask):
            return mask.to(x.dtype).sum(dim=1)

        return {
            "PAY_DELAY_MAX": pay.max(dim=1).values.clamp(min=0),
            "PAY_DELAY_COUNT": count(pay > 0),
            "PAY_NO_USE_COUNT": count(pay == -2),
            "PAY_FULL_COUNT": count(pay == -1),
            "UTIL_LAST": bills[:, 0] / limit,
            "UTIL_MEAN": bills.mean(dim=1) / limit,
            "UTIL_MAX": bills.max(dim=1).values / limit,
            "BILL_TREND": (bills[:, 0] - bills[:, 5]) / limit,
            "PAY_TO_BILL_RATIO": ratio.clamp(0, 2),
        }

    def numeric_block(self, x: torch.Tensor) -> torch.Tensor:
        eng = self.engineered(x)
        engineered = torch.stack([eng[c] for c in self.engineered_cols], dim=1)
        values = torch.cat([x[:, self.raw_numeric_idx], engineered], dim=1)
        if self.log_amounts:
            logged = torch.sign(values) * torch.log1p(values.abs())
            values = torch.where(self.money_mask, logged, values)
        values = torch.where(torch.isnan(values), self.median, values)
        return (values - self.mean) / self.scale

    def categorical_value(self, x: torch.Tensor, name: str) -> torch.Tensor:
        v = x[:, self.col[name]]
        # normalize_categories: недокументированные коды -> «другое».
        if name == "EDUCATION":
            v = torch.where((v == 1) | (v == 2) | (v == 3), v, 4.0)
        elif name == "MARRIAGE":
            v = torch.where((v == 1) | (v == 2), v, 3.0)
        return torch.where(torch.isnan(v), self.most_frequent[name], v)

    def age_bin_onehot(self, x: torch.Tensor) -> torch.Tensor:
        """pd.cut(AGE, bins) с включённой правой границей. Возраст вне диапазона
        даёт NaN, и импьютер ставит самую частую группу."""
        age = x[:, self.col["AGE"]].unsqueeze(1)
        in_range = (age > self.age_bins[0]) & (age <= self.age_bins[-1])
        in_bin = (age > self.age_low) & (age <= self.age_high)
        return (in_bin | (~in_range & self.age_mf)).to(x.dtype)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        blocks = [self.numeric_block(x)]
        for name in self.categorical:
            if name == "AGE_BIN":
                blocks.append(self.age_bin_onehot(x))
                continue
            v = self.categorical_value(x, name).unsqueeze(1)
            # handle_unknown="ignore": незнакомый код даёт строку из нулей.
            blocks.append((v == getattr(self, f"cats_{name}")).to(x.dtype))
        return torch.cat(blocks, dim=1)
