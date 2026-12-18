"""Нейросеть для PD-модели: многослойный перцептрон на PyTorch.

Признаки готовит тот же FeatureBuilder + ColumnTransformer, что и у моделей
sklearn, поэтому сеть сравнивается с бустингом на одинаковом входе. В ONNX
экспортируется только сама сеть: препроцессинг написан на pandas и в граф
не переносится (см. src/nn/runtime.py).
"""

import copy
import math
from dataclasses import dataclass

import numpy as np
import torch
from sklearn.metrics import log_loss, roc_auc_score
from torch import nn
from torch.nn.utils.fusion import fuse_linear_bn_eval


class CreditMLP(nn.Module):
    """Скрытые слои Linear -> BatchNorm -> ReLU -> Dropout, на выходе один логит."""

    def __init__(self, n_features: int, hidden=(128, 64), dropout: float = 0.2):
        super().__init__()
        layers: list[nn.Module] = []
        in_dim = n_features
        for width in hidden:
            layers += [
                nn.Linear(in_dim, width),
                nn.BatchNorm1d(width),
                nn.ReLU(),
                nn.Dropout(dropout),
            ]
            in_dim = width
        layers.append(nn.Linear(in_dim, 1))
        self.net = nn.Sequential(*layers)
        self.n_features = n_features
        self.hidden = tuple(hidden)
        self.dropout = dropout

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x).squeeze(-1)

    def config(self) -> dict:
        return {"n_features": self.n_features, "hidden": list(self.hidden), "dropout": self.dropout}


def fuse_for_inference(model: CreditMLP) -> nn.Sequential:
    """Сеть для экспорта: BatchNorm вклеен в предыдущий Linear, Dropout убран,
    на выходе сигмоида, то есть сразу вероятность дефолта.

    В режиме eval BatchNorm — это просто y = a·x + b по каждому нейрону, его
    можно внести в веса Linear. В графе ONNX остаются только Gemm и Relu.
    """
    model = copy.deepcopy(model).eval()
    layers = list(model.net)
    fused: list[nn.Module] = []
    i = 0
    while i < len(layers):
        layer = layers[i]
        if isinstance(layer, nn.Linear) and i + 1 < len(layers):
            if isinstance(layers[i + 1], nn.BatchNorm1d):
                layer = fuse_linear_bn_eval(layer, layers[i + 1])
                i += 1
        if not isinstance(layer, nn.Dropout):
            fused.append(layer)
        i += 1
    return nn.Sequential(*fused, nn.Flatten(start_dim=0), nn.Sigmoid()).eval()


@dataclass
class TrainConfig:
    hidden: tuple = (128, 64)
    dropout: float = 0.2
    lr: float = 1e-3
    weight_decay: float = 1e-4
    batch_size: int = 256
    max_epochs: int = 200
    patience: int = 15


@torch.no_grad()
def predict_proba(model: nn.Module, X: np.ndarray, batch_size: int = 8192) -> np.ndarray:
    model.eval()
    X = torch.as_tensor(X, dtype=torch.float32)
    logits = torch.cat([model(chunk) for chunk in X.split(batch_size)])
    return torch.sigmoid(logits).numpy()


def fit_mlp(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_val: np.ndarray,
    y_val: np.ndarray,
    cfg: TrainConfig,
    seed: int,
    model: CreditMLP | None = None,
) -> tuple[CreditMLP, list[dict]]:
    """Обучение с ранней остановкой по ROC-AUC на валидации.

    Валидация — часть train, test здесь не участвует. Возвращаются веса лучшей
    эпохи и история обучения (для графика кривых обучения). Если передать
    model, обучение продолжится с её весов (так дообучается сеть после pruning).
    """
    torch.manual_seed(seed)
    if model is None:
        model = CreditMLP(X_train.shape[1], cfg.hidden, cfg.dropout)
    optimizer = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
        optimizer, mode="max", factor=0.5, patience=max(cfg.patience // 3, 1)
    )
    loss_fn = nn.BCEWithLogitsLoss()

    X = torch.as_tensor(X_train, dtype=torch.float32)
    y = torch.as_tensor(y_train, dtype=torch.float32)
    generator = torch.Generator().manual_seed(seed)

    best_auc, best_epoch, best_state = -math.inf, 0, None
    history = []
    for epoch in range(1, cfg.max_epochs + 1):
        model.train()
        train_loss, n_seen = 0.0, 0
        for idx in torch.randperm(len(X), generator=generator).split(cfg.batch_size):
            # BatchNorm не работает на батче из одного объекта.
            if len(idx) < 2:
                continue
            optimizer.zero_grad()
            loss = loss_fn(model(X[idx]), y[idx])
            loss.backward()
            optimizer.step()
            train_loss += loss.item() * len(idx)
            n_seen += len(idx)

        val_proba = predict_proba(model, X_val)
        val_auc = roc_auc_score(y_val, val_proba)
        history.append(
            {
                "epoch": epoch,
                "train_loss": train_loss / n_seen,
                "val_loss": log_loss(y_val, val_proba),
                "val_roc_auc": val_auc,
                "lr": optimizer.param_groups[0]["lr"],
            }
        )
        scheduler.step(val_auc)
        if val_auc > best_auc:
            best_auc, best_epoch = val_auc, epoch
            best_state = copy.deepcopy(model.state_dict())
        elif epoch - best_epoch >= cfg.patience:
            break

    model.load_state_dict(best_state)
    return model.eval(), history
