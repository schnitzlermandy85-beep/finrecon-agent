from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from lightgbm import LGBMClassifier
from numpy.typing import NDArray

from ashare_agent.data import make_raw_document
from ashare_agent.domain import SHANGHAI, RawDocument, ReplayMode
from ashare_agent.models import (
    QUANT_FEATURES,
    CalibratedForecast,
    InsufficientSamplesError,
    ModelUnavailableError,
    TemporalWindows,
    attach_fundamentals,
    build_features,
    fit_walk_forward,
    forecast,
    fundamental_feature_columns,
    make_labels,
    probability_metrics,
)


def bars(count: int = 480) -> pd.DataFrame:
    rng = np.random.default_rng(29)
    dates = pd.bdate_range("2022-01-03", periods=count)
    parts = []
    for asset in ("SH.600001", "SZ.000001"):
        close = 20 * np.exp(np.cumsum(rng.normal(0, 0.02, count)))
        opening = close * np.exp(rng.normal(0, 0.004, count))
        volume = rng.integers(10000, 90000, count)
        parts.append(
            pd.DataFrame(
                {
                    "asset_id": asset,
                    "date": dates,
                    "open": opening,
                    "high": np.maximum(close, opening) * 1.01,
                    "low": np.minimum(close, opening) * 0.99,
                    "close": close,
                    "volume": volume,
                    "amount": close * volume,
                    "graph_support": rng.random(count),
                }
            )
        )
    return pd.concat(parts, ignore_index=True)


def windows(frame: pd.DataFrame) -> TemporalWindows:
    dates = sorted(frame["date"].unique())
    return TemporalWindows(
        str(pd.Timestamp(dates[0]).date()),
        str(pd.Timestamp(dates[180]).date()),
        str(pd.Timestamp(dates[320]).date()),
        str(pd.Timestamp(dates[400]).date()),
        str((pd.Timestamp(dates[-1]) + pd.Timedelta(days=1)).date()),
    )


def test_features_causal_and_asset_isolated() -> None:
    frame = bars(100)
    original = build_features(frame)
    changed = frame.copy()
    future = changed["date"] > frame["date"].unique()[60]
    changed.loc[future, ["open", "high", "low", "close"]] *= 8
    mutated = build_features(changed)
    cutoff = frame["date"].unique()[60]
    pd.testing.assert_frame_equal(
        original[original["date"] <= cutoff], mutated[mutated["date"] <= cutoff]
    )
    only = build_features(frame[frame["asset_id"] == "SH.600001"])
    combined = original[original["asset_id"] == "SH.600001"]
    np.testing.assert_allclose(
        combined[list(QUANT_FEATURES)], only[list(QUANT_FEATURES)], equal_nan=True
    )


@pytest.mark.parametrize("horizon", [1, 5, 20, 60])
def test_exact_next_open_labels(horizon: int) -> None:
    frame = bars(100)
    asset = frame[frame["asset_id"] == "SH.600001"].reset_index(drop=True)
    labels = make_labels(frame, horizon)
    record = labels[
        (labels["asset_id"] == "SH.600001") & (labels["date"] == asset.loc[10, "date"])
    ].iloc[0]
    expected = asset.loc[10 + horizon, "close"] / asset.loc[11, "open"] - 1
    assert record["target_return"] == pytest.approx(expected)
    assert record["label"] == int(expected > 0)
    assert record["label_end"] == asset.loc[10 + horizon, "date"]
    assert labels[labels["date"] == asset.loc[99, "date"]]["label"].isna().all()


def test_missing_session_does_not_shift_execution_forward() -> None:
    frame = bars(30)
    date = frame["date"].unique()[11]
    missing = frame[~((frame["asset_id"] == "SH.600001") & (frame["date"] == date))]
    labels = make_labels(missing, 5)
    record = labels[
        (labels["asset_id"] == "SH.600001") & (labels["date"] == frame["date"].unique()[10])
    ]
    assert record["label"].isna().all()


@pytest.mark.parametrize("horizon", [5, 20, 60])
def test_walk_forward_purges_and_never_stacks_in_sample(
    monkeypatch: pytest.MonkeyPatch, horizon: int
) -> None:
    records: list[tuple[NDArray[np.float64], NDArray[np.float64]]] = []

    class SpiedBase(LGBMClassifier):
        def fit(self, x: NDArray[np.float64], y: NDArray[np.int64]) -> SpiedBase:
            self.seen = x.copy()
            super().fit(x, y)
            return self

        def predict_proba(self, x: NDArray[np.float64]) -> NDArray[np.float64]:
            records.append((self.seen, x.copy()))
            return np.asarray(super().predict_proba(x), dtype=np.float64)

    monkeypatch.setattr(
        forecast,
        "_base",
        lambda seed, n_estimators: SpiedBase(
            n_estimators=n_estimators,
            random_state=seed,
            verbosity=-1,
            n_jobs=1,
        ),
    )
    frame = bars()
    result = fit_walk_forward(
        frame, horizon, windows=windows(frame), graph_columns=("graph_support",), n_estimators=10
    )
    folds = result.metadata["oof_folds"]
    assert isinstance(folds, list) and len(folds) >= 2
    for fold in folds:
        assert fold["train_max_label_end"] < fold["prediction_start"]
        assert fold["train_max_date"] < fold["prediction_min_date"]
    # Each OOF base predicts rows absent from its own fit, not just a different model object.
    for fitted, predicted in records[:2]:
        train_rows = {tuple(row) for row in fitted}
        assert not train_rows.intersection(tuple(row) for row in predicted)
    assert result.metadata["base_max_label_end"] < str(windows(frame).calibration_start)
    assert result.metadata["calibration_max_label_end"] < str(windows(frame).test_start)
    assert result.predictions["p_final"].between(0, 1).all()
    assert result.predictions["p_quant_calibrated"].between(0, 1).all()
    assert result.predictions["decision_basis"].eq("evidence_fusion").all()
    assert result.metadata["quant_calibration_max_label_end"] < str(windows(frame).test_start)
    assert result.metadata["quant_calibration_rows"] == result.metadata["calibration_rows"]
    assert result.model.predict(frame).iloc[0]["status"] == "ABSTAIN"


def test_forecast_persistence_and_missing_graph_abstain(tmp_path: Path) -> None:
    frame = bars()
    result = fit_walk_forward(
        frame, 20, windows=windows(frame), graph_columns=("graph_support",), n_estimators=10
    )
    path = tmp_path / "forecast.joblib"
    result.model.save(path)
    with pytest.raises(ValueError, match="trusted"):
        CalibratedForecast.load(path)
    restored = CalibratedForecast.load(path, trusted=True)
    pd.testing.assert_frame_equal(restored.predict(frame), result.model.predict(frame))
    frame.loc[frame["date"] == frame["date"].max(), "graph_support"] = np.nan
    last = restored.predict(frame)
    assert last[last["date"] == frame["date"].max()]["status"].eq("ABSTAIN").all()


def test_missing_invalid_unfitted_and_insufficient_inputs() -> None:
    with pytest.raises(ModelUnavailableError):
        CalibratedForecast().predict(bars(30))
    with pytest.raises(ValueError, match="Empty"):
        build_features(pd.DataFrame())
    frame = bars(30)
    frame.loc[0, "close"] = np.nan
    with pytest.raises(ValueError, match="finite"):
        build_features(frame)
    with pytest.raises(InsufficientSamplesError):
        fit_walk_forward(bars(30))
    with pytest.raises(ValueError):
        make_labels(bars(30), 0)
    with pytest.raises(ValueError):
        TemporalWindows(
            "2020-01-01", "2020-02-01", "2020-01-20", "2020-03-01", "2020-04-01"
        ).timestamps()


def test_metrics_and_unknown_auc() -> None:
    metrics = probability_metrics([0, 1], [0.1, 0.9])
    assert metrics["brier"] == pytest.approx(0.01)
    assert metrics["ece"] == pytest.approx(0.1)
    assert metrics["auc"] == 1
    assert probability_metrics([1, 1], [0.6, 0.8])["auc"] is None
    for values in ([], [np.nan], [1.1]):
        with pytest.raises(ValueError):
            probability_metrics([1] if values else [], values)


def financial_report(
    published: datetime,
    *,
    version: int = 1,
    revenue: str = "200000000",
    period: str = "20211231",
    ingest_delay: int = 0,
) -> RawDocument:
    return make_raw_document(
        source_id="tushare_income",
        source_record_id="financial-2021",
        record_version=version,
        source_group_id="issuer-1",
        asset_ids=("SH.600001",),
        event_type="financial_report",
        content=json.dumps({"end_date": period, "revenue": revenue, "n_income": "-100000000"}),
        source_uri="fixture://financial-report",
        published_at=published,
        available_at=published,
        ingested_at=published + timedelta(days=ingest_delay),
    )


def test_fundamentals_do_not_backfill_future_publication_or_correction() -> None:
    frame = bars(15)
    publication = datetime(2022, 1, 5, 19, tzinfo=SHANGHAI)
    first = financial_report(publication)
    corrected = financial_report(
        datetime(2022, 1, 7, 17, tzinfo=SHANGHAI), version=2, revenue="400000000"
    )
    attached = attach_fundamentals(frame, (corrected, first), predicates=("revenue", "net_profit"))
    asset = attached[attached["asset_id"] == "SH.600001"].set_index("date")
    assert asset.loc["2022-01-05", "fundamental_revenue_missing"] == 1
    assert asset.loc["2022-01-06", "fundamental_revenue_log"] == pytest.approx(np.log1p(2))
    assert asset.loc["2022-01-07", "fundamental_revenue_log"] == pytest.approx(np.log1p(4))
    assert asset.loc["2022-01-06", "fundamental_net_profit_log"] == pytest.approx(-np.log1p(1))
    without_future = attach_fundamentals(frame, (first,), predicates=("revenue", "net_profit"))
    np.testing.assert_array_equal(
        attached.loc[attached["date"] < "2022-01-07", "fundamental_revenue_log"],
        without_future.loc[without_future["date"] < "2022-01-07", "fundamental_revenue_log"],
    )
    other = attached[attached["asset_id"] == "SZ.000001"]
    assert other["fundamental_revenue_missing"].eq(1).all()


def test_fundamentals_system_ingestion_and_report_period_are_enforced() -> None:
    frame = bars(15)
    first = financial_report(datetime(2022, 1, 5, 17, tzinfo=SHANGHAI), ingest_delay=5)
    public = attach_fundamentals(frame, (first,), predicates=("revenue",))
    system = attach_fundamentals(frame, (first,), predicates=("revenue",), mode=ReplayMode.SYSTEM)
    select = (frame["asset_id"] == "SH.600001") & (frame["date"] == "2022-01-06")
    # attach returns asset/date order, so select by keys rather than input index.
    assert len(frame.loc[select]) == 1
    for result, expected in ((public, 0), (system, 1)):
        row = result[(result["asset_id"] == "SH.600001") & (result["date"] == "2022-01-06")]
        assert row.iloc[0]["fundamental_revenue_missing"] == expected
    future_period = financial_report(datetime(2022, 1, 5, 17, tzinfo=SHANGHAI), period="20221231")
    guarded = attach_fundamentals(frame, (future_period,), predicates=("revenue",))
    assert guarded["fundamental_revenue_missing"].eq(1).all()


def test_fundamental_baseline_runs_and_cannot_duplicate_graph_features() -> None:
    frame = bars()
    report = financial_report(datetime(2022, 1, 5, 17, tzinfo=SHANGHAI))
    attached = attach_fundamentals(frame, (report,), predicates=("revenue", "net_profit"))
    columns = fundamental_feature_columns(("revenue", "net_profit"))
    result = fit_walk_forward(
        attached, 20, windows=windows(frame), fundamental_columns=columns, n_estimators=10
    )
    assert result.predictions["p_final"].between(0, 1).all()
    assert result.metadata["fundamental_features"] == list(columns)
    assert not set(columns).intersection(result.metadata["fusion_features"])
    assert result.predictions["decision_basis"].eq("quantitative").all()
    default = fit_walk_forward(frame, 20, windows=windows(frame), n_estimators=10)
    extra_unused = fit_walk_forward(attached, 20, windows=windows(frame), n_estimators=10)
    np.testing.assert_array_equal(
        default.predictions["p_final"], extra_unused.predictions["p_final"]
    )
    with pytest.raises(ValueError, match="also enter graph"):
        fit_walk_forward(attached, fundamental_columns=columns, graph_columns=(columns[0],))


def test_quant_calibration_never_reads_test_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = bars()
    interval = windows(frame)
    baseline = fit_walk_forward(frame, 20, windows=interval, n_estimators=10)
    original_make_labels = forecast.make_labels

    def changed_labels(
        bars_frame: pd.DataFrame, horizon: int, *, threshold: float = 0.0
    ) -> pd.DataFrame:
        labels = original_make_labels(bars_frame, horizon, threshold=threshold)
        test = labels["date"] >= pd.Timestamp(interval.test_start)
        labels.loc[test, "label"] = 1 - labels.loc[test, "label"]
        return labels

    monkeypatch.setattr(forecast, "make_labels", changed_labels)
    changed = fit_walk_forward(frame, 20, windows=interval, n_estimators=10)
    np.testing.assert_array_equal(
        baseline.predictions["p_quant_calibrated"], changed.predictions["p_quant_calibrated"]
    )
    np.testing.assert_array_equal(baseline.predictions["p_final"], changed.predictions["p_final"])
