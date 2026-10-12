"""Causal features and next-session-open labels, with explicit missing sessions."""

from __future__ import annotations

import numpy as np
import pandas as pd

BAR_COLUMNS = ("asset_id", "date", "open", "high", "low", "close", "volume", "amount")
QUANT_FEATURES = (
    "return_1",
    "return_5",
    "return_20",
    "volatility_5",
    "volatility_20",
    "ma_ratio_5",
    "ma_ratio_20",
    "volume_ratio_5",
    "volume_ratio_20",
)
MARKET_FEATURES = ("market_trend_5", "market_volatility_20")


def validate_bars(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate raw inputs; never repair NaN, duplicate bars, or invalid OHLC."""
    if frame.empty:
        raise ValueError("Empty bar frame")
    missing = set(BAR_COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError(f"Missing bar columns: {sorted(missing)}")
    result = frame.copy()
    # Large provenance belongs in its sidecar. Pandas deep-copies attrs on each slice.
    # Retaining per-row lineage here turns every rolling operation into a full archive copy.
    result.attrs.clear()
    if result["asset_id"].isna().any() or (result["asset_id"].astype(str).str.len() == 0).any():
        raise ValueError("Missing asset identity")
    result["asset_id"] = result["asset_id"].astype(str)
    result["date"] = pd.to_datetime(result["date"], errors="raise")
    if result["date"].isna().any() or result["date"].dt.tz is not None:
        raise ValueError("date must be a timezone-free exchange session date")
    if (result["date"] != result["date"].dt.normalize()).any():
        raise ValueError("date must contain session dates, not intraday timestamps")
    if result.duplicated(["asset_id", "date"]).any():
        raise ValueError("Duplicate asset/session bar")
    numeric = result[list(BAR_COLUMNS[2:])].to_numpy(dtype=float)
    if not np.isfinite(numeric).all() or (numeric[:, :4] <= 0).any():
        raise ValueError("OHLC must be finite and positive")
    if (numeric[:, 4:] < 0).any():
        raise ValueError("volume and amount must be nonnegative")
    if (result["high"] < result[["open", "close", "low"]].max(axis=1)).any() or (
        result["low"] > result[["open", "close", "high"]].min(axis=1)
    ).any():
        raise ValueError("Inconsistent OHLC")
    return result.sort_values(["asset_id", "date"]).reset_index(drop=True)


def build_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Only sessions <= t enter features at t; assets never share rolling windows.

    The union of supplied dates is the session calendar. Missing bars propagate
    as missing features instead of silently shortening a 20-session interval.
    Market features are an equal-weight aggregate of the supplied PIT universe.
    """
    bars = validate_bars(frame)
    sessions = pd.DatetimeIndex(sorted(bars["date"].unique()))
    pieces: list[pd.DataFrame] = []
    for _, group in bars.groupby("asset_id", sort=False):
        daily = group.set_index("date").reindex(sessions)
        returns = daily["close"].pct_change(fill_method=None)
        for period in (1, 5, 20):
            daily[f"return_{period}"] = daily["close"].pct_change(period, fill_method=None)
        for period in (5, 20):
            daily[f"volatility_{period}"] = returns.rolling(period, min_periods=period).std()
            daily[f"ma_ratio_{period}"] = (
                daily["close"] / daily["close"].rolling(period, min_periods=period).mean() - 1
            )
            mean_volume = daily["volume"].rolling(period, min_periods=period).mean()
            daily[f"volume_ratio_{period}"] = daily["volume"] / mean_volume.replace(0, np.nan)
        present = daily[daily["asset_id"].notna()].copy()
        present.index.name = "date"
        pieces.append(present.reset_index())
    result = pd.concat(pieces, ignore_index=True)
    market = result.groupby("date", sort=True)["return_1"].mean().reindex(sessions)
    market_features = pd.DataFrame(
        {
            "date": sessions,
            "market_trend_5": market.rolling(5, min_periods=5).sum().to_numpy(),
            "market_volatility_20": market.rolling(20, min_periods=20).std().to_numpy(),
        }
    )
    return (
        result.merge(market_features, on="date", validate="many_to_one")
        .sort_values(["date", "asset_id"])
        .reset_index(drop=True)
    )


def make_labels(frame: pd.DataFrame, horizon: int, *, threshold: float = 0.0) -> pd.DataFrame:
    """Y_h=1[close(t+h)/open(t+1)-1 > threshold], in supplied calendar sessions.

    No execution cost is baked into this raw-price research target. Caller must
    supply one consistent total-return convention if corporate actions matter.
    A missing next-open/end-close or zero-volume endpoint has no label.
    """
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    if not np.isfinite(threshold):
        raise ValueError("threshold must be finite")
    bars = validate_bars(frame)
    sessions = pd.DatetimeIndex(sorted(bars["date"].unique()))
    pieces: list[pd.DataFrame] = []
    for _, group in bars.groupby("asset_id", sort=False):
        daily = group.set_index("date").reindex(sessions)
        entry = daily["open"].shift(-1)
        exit_price = daily["close"].shift(-horizon)
        valid = (
            entry.notna()
            & exit_price.notna()
            & (daily["volume"].shift(-1) > 0)
            & (daily["volume"].shift(-horizon) > 0)
        )
        future_return = (exit_price / entry - 1).where(valid)
        label = (future_return > threshold).astype(float).where(valid)
        end = pd.Series(sessions, index=sessions).shift(-horizon)
        present = daily["asset_id"].notna()
        pieces.append(
            pd.DataFrame(
                {
                    "asset_id": daily.loc[present, "asset_id"].to_numpy(),
                    "date": sessions[present.to_numpy()],
                    "label": label.loc[present].to_numpy(),
                    "label_end": end.loc[present].to_numpy(),
                    "target_return": future_return.loc[present].to_numpy(),
                }
            )
        )
    return (
        pd.concat(pieces, ignore_index=True)
        .sort_values(["date", "asset_id"])
        .reset_index(drop=True)
    )
