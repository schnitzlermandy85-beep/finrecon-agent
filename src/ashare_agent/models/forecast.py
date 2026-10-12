"""Purged chronological stacking and a genuinely separate calibration period."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from numpy.typing import NDArray
from sklearn.linear_model import LogisticRegression

from .features import MARKET_FEATURES, QUANT_FEATURES, build_features, make_labels
from .metrics import probability_metrics


class ModelUnavailableError(RuntimeError):
    """No fitted/calibrated model; never substitute a synthetic 0.5 score."""


class InsufficientSamplesError(ValueError):
    """A chronological stage has too few mature, finite examples/classes."""


@dataclass(frozen=True)
class TemporalWindows:
    """Half-open train/fusion/calibration/test intervals, in session dates."""

    train_start: date | str
    fusion_start: date | str
    calibration_start: date | str
    test_start: date | str
    test_end: date | str

    def timestamps(self) -> tuple[pd.Timestamp, ...]:
        values = tuple(pd.Timestamp(value) for value in asdict(self).values())
        if any(value.tz is not None or value != value.normalize() for value in values):
            raise ValueError("Windows must be timezone-free session dates")
        if any(left >= right for left, right in zip(values, values[1:], strict=False)):
            raise ValueError("Windows must be strictly chronological")
        return values


@dataclass(frozen=True)
class FoldMetadata:
    fold: int
    prediction_start: str
    prediction_end_exclusive: str
    train_rows: int
    prediction_rows: int
    train_max_date: str
    train_max_label_end: str
    prediction_min_date: str
    prediction_max_date: str


@dataclass
class WalkForwardResult:
    predictions: pd.DataFrame
    metadata: dict[str, object]
    model: CalibratedForecast


def _matrix(frame: pd.DataFrame, columns: tuple[str, ...]) -> NDArray[np.float64]:
    return np.asarray(frame[list(columns)].to_numpy(dtype=float), dtype=np.float64)


def _probabilities(
    model: LGBMClassifier | LogisticRegression, values: NDArray[np.float64]
) -> NDArray[np.float64]:
    result = np.asarray(model.predict_proba(values), dtype=np.float64)[:, 1]
    if not np.isfinite(result).all() or (result < 0).any() or (result > 1).any():
        raise ModelUnavailableError("Backend returned invalid probabilities")
    return result


def _logit(values: NDArray[np.float64]) -> NDArray[np.float64]:
    bounded = np.clip(values, 1e-7, 1 - 1e-7)
    return np.asarray(np.log(bounded / (1 - bounded)), dtype=np.float64)


def _fusion_matrix(
    frame: pd.DataFrame, quant: NDArray[np.float64], graph_columns: tuple[str, ...]
) -> NDArray[np.float64]:
    return np.column_stack([_logit(quant), _matrix(frame, MARKET_FEATURES + graph_columns)])


def _check_samples(frame: pd.DataFrame, stage: str, minimum: int) -> None:
    if len(frame) < minimum or frame["label"].nunique() < 2:
        raise InsufficientSamplesError(f"{stage}: need >= {minimum} rows and both label classes")


def _base(seed: int, n_estimators: int) -> LGBMClassifier:
    return LGBMClassifier(
        n_estimators=n_estimators,
        max_depth=4,
        num_leaves=15,
        min_child_samples=10,
        learning_rate=0.05,
        random_state=seed,
        verbosity=-1,
        n_jobs=1,
        deterministic=True,
        force_col_wise=True,
    )


class CalibratedForecast:
    """Frozen base + OOF-trained fusion + independent Platt calibrator."""

    def __init__(self) -> None:
        self.base_model: LGBMClassifier | None = None
        self.fusion_model: LogisticRegression | None = None
        self.calibrator: LogisticRegression | None = None
        self.quant_calibrator: LogisticRegression | None = None
        self.graph_columns: tuple[str, ...] = ()
        self.fundamental_columns: tuple[str, ...] = ()
        self.horizon = 0
        self.threshold = 0.0
        self.prediction_start: pd.Timestamp | None = None
        self.metadata: dict[str, object] = {}

    def predict(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Predict all rows with causal features; warmup/missing graphs ABSTAIN.

        Pass historical context (>=21 sessions), not just the desired final row.
        Labels are never required or read for inference.
        """
        if (
            self.base_model is None
            or self.fusion_model is None
            or self.calibrator is None
            or self.quant_calibrator is None
        ):
            raise ModelUnavailableError("Forecast model is not fitted and calibrated")
        features = build_features(frame)
        missing = set(self.graph_columns + self.fundamental_columns) - set(features.columns)
        if missing:
            raise ValueError(f"Missing graph features: {sorted(missing)}")
        all_columns = (
            QUANT_FEATURES + self.fundamental_columns + MARKET_FEATURES + self.graph_columns
        )
        valid = np.isfinite(_matrix(features, all_columns)).all(axis=1)
        if self.prediction_start is not None:
            valid &= (features["date"] >= self.prediction_start).to_numpy()
        result = features[["date", "asset_id"]].copy()
        result["p_quant"] = np.nan
        result["p_quant_calibrated"] = np.nan
        result["p_final"] = np.nan
        result["decision_basis"] = "evidence_fusion" if self.graph_columns else "quantitative"
        result["status"] = "ABSTAIN"
        result["reason"] = "insufficient_history_or_nonfinite_features"
        if self.prediction_start is not None:
            result.loc[features["date"] < self.prediction_start, "reason"] = "predates_model_cutoff"
        if valid.any():
            selected = features.loc[valid]
            quant = _probabilities(
                self.base_model, _matrix(selected, QUANT_FEATURES + self.fundamental_columns)
            )
            fused = _probabilities(
                self.fusion_model, _fusion_matrix(selected, quant, self.graph_columns)
            )
            final = _probabilities(self.calibrator, _logit(fused).reshape(-1, 1))
            quant_calibrated = _probabilities(self.quant_calibrator, _logit(quant).reshape(-1, 1))
            result.loc[valid, "p_quant"] = quant
            result.loc[valid, "p_quant_calibrated"] = quant_calibrated
            result.loc[valid, "p_final"] = final
            result.loc[valid, "status"] = "OK"
            result.loc[valid, "reason"] = ""
        return result

    def save(self, path: str | Path) -> None:
        """Persist a fitted object; joblib files are executable trusted artifacts."""
        if self.calibrator is None or self.quant_calibrator is None:
            raise ModelUnavailableError("Cannot persist an unfitted model")
        joblib.dump(self, Path(path))

    @classmethod
    def load(cls, path: str | Path, *, trusted: bool = False) -> CalibratedForecast:
        """Only deserialize artifacts the caller explicitly marks trusted."""
        if not trusted:
            raise ValueError("joblib requires trusted=True; never load untrusted files")
        model: object = joblib.load(Path(path))
        if not isinstance(model, cls) or model.calibrator is None or model.quant_calibrator is None:
            raise ModelUnavailableError("Artifact is not a fitted CalibratedForecast")
        return model


def fit_walk_forward(
    frame: pd.DataFrame,
    horizon: int = 20,
    *,
    windows: TemporalWindows | None = None,
    graph_columns: tuple[str, ...] = (),
    fundamental_columns: tuple[str, ...] = (),
    threshold: float = 0.0,
    minimum_samples: int = 20,
    oof_folds: int = 2,
    n_estimators: int = 80,
    seed: int = 7,
) -> WalkForwardResult:
    """Fixed four-period walk-forward experiment with purged OOF stacking.

    Every fitting row has label_end strictly before that stage's prediction
    boundary. No graph features enter LightGBM. Fusion is fit ONLY on OOF
    quant predictions. Calibration/test are absent from all base/fusion fits.
    """
    if minimum_samples < 2 or oof_folds < 2 or n_estimators < 1:
        raise ValueError("Require minimum_samples>=2, oof_folds>=2, n_estimators>=1")
    if len(set(graph_columns)) != len(graph_columns):
        raise ValueError("Duplicate graph feature names")
    if len(set(fundamental_columns)) != len(fundamental_columns) or any(
        not column.startswith("fundamental_") for column in fundamental_columns
    ):
        raise ValueError("Fundamental columns must be unique and use fundamental_ prefix")
    if set(graph_columns) & set(fundamental_columns):
        raise ValueError("Fundamentals cannot also enter graph fusion")
    if set(graph_columns) & set(QUANT_FEATURES + MARKET_FEATURES):
        raise ValueError("Graph columns cannot duplicate quant/market features")
    if set(graph_columns) & {"date", "asset_id", "label", "label_end", "target_return"}:
        raise ValueError("Graph columns cannot contain target/identity fields")
    features = build_features(frame)
    missing = set(graph_columns + fundamental_columns) - set(features.columns)
    if missing:
        raise ValueError(f"Missing graph features: {sorted(missing)}")
    data = features.merge(
        make_labels(frame, horizon, threshold=threshold),
        on=["asset_id", "date"],
        validate="one_to_one",
    )
    dates = sorted(data["date"].unique())
    if windows is None:
        if len(dates) < 100:
            raise InsufficientSamplesError("Automatic windows require >=100 sessions")
        n = len(dates)
        windows = TemporalWindows(
            str(pd.Timestamp(dates[0]).date()),
            str(pd.Timestamp(dates[n * 4 // 10]).date()),
            str(pd.Timestamp(dates[n * 6 // 10]).date()),
            str(pd.Timestamp(dates[n * 8 // 10]).date()),
            str((pd.Timestamp(dates[-1]) + pd.Timedelta(days=1)).date()),
        )
    train_start, fusion_start, cal_start, test_start, test_end = windows.timestamps()
    base_columns = QUANT_FEATURES + fundamental_columns
    finite = np.isfinite(_matrix(data, base_columns + MARKET_FEATURES + graph_columns)).all(axis=1)
    usable = data.loc[finite & data["label"].notna() & data["label_end"].notna()].copy()
    usable = usable[usable["date"] >= train_start]
    fusion_dates = sorted(
        data.loc[(data["date"] >= fusion_start) & (data["date"] < cal_start), "date"].unique()
    )
    if len(fusion_dates) < oof_folds:
        raise InsufficientSamplesError("Not enough fusion sessions for chronological OOF folds")
    date_folds = np.array_split(np.asarray(fusion_dates), oof_folds)
    fold_records: list[FoldMetadata] = []
    oof_parts: list[pd.DataFrame] = []
    for index, prediction_dates in enumerate(date_folds):
        fold_start = pd.Timestamp(prediction_dates[0])
        fold_end = (
            pd.Timestamp(date_folds[index + 1][0]) if index + 1 < len(date_folds) else cal_start
        )
        train = usable[(usable["date"] < fold_start) & (usable["label_end"] < fold_start)]
        predict = usable[
            (usable["date"] >= fold_start)
            & (usable["date"] < fold_end)
            & (usable["label_end"] < cal_start)
        ].copy()
        _check_samples(train, f"OOF fold {index} base", minimum_samples)
        if predict.empty:
            raise InsufficientSamplesError(f"OOF fold {index} has no mature predictions")
        base_model = _base(seed, n_estimators)
        base_model.fit(_matrix(train, base_columns), train["label"].to_numpy(dtype=int))
        predict["p_quant_oof"] = _probabilities(base_model, _matrix(predict, base_columns))
        predict["oof_fold"] = index
        oof_parts.append(predict)
        fold_records.append(
            FoldMetadata(
                index,
                str(fold_start.date()),
                str(fold_end.date()),
                len(train),
                len(predict),
                str(train["date"].max().date()),
                str(train["label_end"].max().date()),
                str(predict["date"].min().date()),
                str(predict["date"].max().date()),
            )
        )
    oof = pd.concat(oof_parts, ignore_index=True)
    _check_samples(oof, "fusion OOF", minimum_samples)
    fusion = LogisticRegression(max_iter=1000, random_state=seed)
    fusion.fit(
        _fusion_matrix(oof, oof["p_quant_oof"].to_numpy(dtype=float), graph_columns),
        oof["label"].to_numpy(dtype=int),
    )
    final_train = usable[(usable["date"] < cal_start) & (usable["label_end"] < cal_start)]
    _check_samples(final_train, "final base", minimum_samples)
    final_base = _base(seed, n_estimators)
    final_base.fit(_matrix(final_train, base_columns), final_train["label"].to_numpy(dtype=int))
    calibration = usable[
        (usable["date"] >= cal_start)
        & (usable["date"] < test_start)
        & (usable["label_end"] < test_start)
    ]
    _check_samples(calibration, "independent calibration", minimum_samples)
    cal_quant = _probabilities(final_base, _matrix(calibration, base_columns))
    cal_fused = _probabilities(fusion, _fusion_matrix(calibration, cal_quant, graph_columns))
    calibrator = LogisticRegression(C=1e6, max_iter=1000, random_state=seed)
    calibrator.fit(_logit(cal_fused).reshape(-1, 1), calibration["label"].to_numpy(dtype=int))
    quant_calibrator = LogisticRegression(C=1e6, max_iter=1000, random_state=seed)
    quant_calibrator.fit(_logit(cal_quant).reshape(-1, 1), calibration["label"].to_numpy(dtype=int))
    model = CalibratedForecast()
    model.base_model, model.fusion_model, model.calibrator = final_base, fusion, calibrator
    model.quant_calibrator = quant_calibrator
    model.graph_columns, model.horizon, model.threshold = graph_columns, horizon, threshold
    model.fundamental_columns = fundamental_columns
    model.prediction_start = test_start
    predictions = model.predict(frame).merge(
        data[["asset_id", "date", "label", "label_end", "target_return"]],
        on=["asset_id", "date"],
        validate="one_to_one",
    )
    predictions = predictions[
        (predictions["date"] >= test_start) & (predictions["date"] < test_end)
    ].reset_index(drop=True)
    if predictions.empty:
        raise InsufficientSamplesError("Test interval has no bars")
    scored = predictions[(predictions["status"] == "OK") & predictions["label"].notna()]
    metadata: dict[str, object] = {
        "backend": "lightgbm+chronological_oof_logistic+platt",
        "model_version": "forecast-v2",
        "seed": seed,
        "horizon": horizon,
        "target": "close(t+h)/open(t+1)-1 > threshold",
        "threshold": threshold,
        "price_basis": "caller_supplied_consistent_prices; costs excluded from labels",
        "calendar": "union_of_supplied_exchange_session_dates",
        "windows": {key: str(value) for key, value in asdict(windows).items()},
        "quant_features": list(base_columns),
        "fundamental_features": list(fundamental_columns),
        "fusion_features": ["quant_logit", *MARKET_FEATURES, *graph_columns],
        "oof_folds": [asdict(record) for record in fold_records],
        "fusion_rows": len(oof),
        "fusion_max_label_end": str(oof["label_end"].max().date()),
        "final_base_rows": len(final_train),
        "base_max_label_end": str(final_train["label_end"].max().date()),
        "calibration_rows": len(calibration),
        "calibration_max_label_end": str(calibration["label_end"].max().date()),
        "quant_calibration_rows": len(calibration),
        "quant_calibration_max_label_end": str(calibration["label_end"].max().date()),
        "quant_calibration_prediction_start": str(test_start.date()),
        "test_rows": len(predictions),
        "test_scored_rows": len(scored),
        "test_metrics": probability_metrics(scored["label"].tolist(), scored["p_final"].tolist())
        if not scored.empty
        else None,
        "quant_calibrated_test_metrics": probability_metrics(
            scored["label"].tolist(), scored["p_quant_calibrated"].tolist()
        )
        if not scored.empty
        else None,
        "financial_validity": "unestablished; synthetic inputs only demonstrate execution",
    }
    model.metadata = metadata
    return WalkForwardResult(predictions, metadata, model)


def load_model(path: str | Path, *, trusted: bool = False) -> CalibratedForecast:
    """Convenience alias retaining the explicit trust boundary."""
    return CalibratedForecast.load(path, trusted=trusted)
