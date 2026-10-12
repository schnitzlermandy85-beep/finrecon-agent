"""Finite-input probabilistic evaluation; unavailable AUC stays unavailable."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score


def probability_metrics(
    labels: Sequence[float], probabilities: Sequence[float], *, bins: int = 10
) -> dict[str, float | None]:
    """Return binary Brier/log loss/AUC and equal-width ECE."""
    y = np.asarray(labels, dtype=float)
    p = np.asarray(probabilities, dtype=float)
    if y.ndim != 1 or p.ndim != 1 or y.shape != p.shape or not len(y):
        raise ValueError("Metrics require equally sized nonempty one-dimensional inputs")
    if not np.isfinite(y).all() or not np.isfinite(p).all():
        raise ValueError("Metrics reject NaN/Inf")
    if not np.isin(y, [0, 1]).all() or (p < 0).any() or (p > 1).any() or bins < 1:
        raise ValueError("Invalid binary labels/probabilities/bin count")
    indexes = np.minimum((p * bins).astype(int), bins - 1)
    ece = 0.0
    for index in range(bins):
        selected = indexes == index
        if selected.any():
            ece += float(selected.mean() * abs(y[selected].mean() - p[selected].mean()))
    return {
        "brier": float(brier_score_loss(y, p)),
        "log_loss": float(log_loss(y, p, labels=[0, 1])),
        "auc": float(roc_auc_score(y, p)) if len(np.unique(y)) == 2 else None,
        "ece": ece,
    }
