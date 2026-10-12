"""OHLCV boundary: prices in CNY, volume in shares, amount in CNY."""

from __future__ import annotations

import csv
import math
from datetime import date as Date
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd
from pydantic import Field, field_validator, model_validator

from ashare_agent.domain import Record, utc


class MarketBar(Record):
    asset_id: str = Field(pattern=r"^(SH|SZ)\.[0-9]{6}$")
    date: Date
    open: float = Field(gt=0, allow_inf_nan=False)
    high: float = Field(gt=0, allow_inf_nan=False)
    low: float = Field(gt=0, allow_inf_nan=False)
    close: float = Field(gt=0, allow_inf_nan=False)
    volume: int = Field(ge=0)
    amount: float = Field(ge=0, allow_inf_nan=False)
    suspended: bool = False
    limit_up: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    limit_down: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    previous_close: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    is_st: bool | None = None
    available_at: datetime | None = None
    ingested_at: datetime | None = None
    source_id: str = "local_csv"
    price_basis: str = "unadjusted"

    @field_validator("available_at", "ingested_at")
    @classmethod
    def aware(cls, value: datetime | None) -> datetime | None:
        return utc(value) if value is not None else None

    @model_validator(mode="after")
    def prices(self) -> MarketBar:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("OHLC ordering is inconsistent")
        if self.low > self.high:
            raise ValueError("low cannot exceed high")
        if self.limit_up is not None and self.limit_down is not None:
            if self.limit_down > self.limit_up:
                raise ValueError("Price limits are reversed")
        if self.price_basis != "unadjusted":
            raise ValueError("Execution bars must use actual unadjusted prices")
        return self


def asset_id(code: str) -> str:
    """Normalize explicit exchange formats; bare stock codes use the A-share prefix rule."""
    code = code.strip().upper()
    if "." in code:
        first, second = code.split(".", maxsplit=1)
        if first in {"SH", "SZ"}:
            result = f"{first}.{second}"
        elif second in {"SH", "SZ"}:
            result = f"{second}.{first}"
        else:
            raise ValueError(f"Unsupported market code: {code}")
    elif len(code) == 6 and code.isdigit():
        if code.startswith(("6", "9")):
            result = f"SH.{code}"
        elif code.startswith(("0", "2", "3")):
            result = f"SZ.{code}"
        else:
            raise ValueError(f"Cannot determine supported exchange: {code}")
    else:
        raise ValueError(f"Invalid market code: {code}")
    if len(result) != 9 or not result[3:].isdigit():
        raise ValueError(f"Invalid market code: {code}")
    return result


def parse_date(value: object) -> Date:
    text = str(value)
    if len(text) == 8 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d").date()
    return Date.fromisoformat(text[:10])


def shares(value: object, multiplier: int = 1) -> int:
    number = float(str(value)) * multiplier
    if not math.isfinite(number) or number < 0 or abs(number - round(number)) > 1e-5:
        raise ValueError("Volume must be a finite nonnegative whole number of shares")
    return round(number)


def frame_records(frame: Any) -> list[dict[str, Any]]:
    """Contain optional pandas/client typing at the adapter boundary."""
    return cast(list[dict[str, Any]], frame.to_dict(orient="records"))


def market_frame(bars: tuple[MarketBar, ...] | list[MarketBar]) -> pd.DataFrame:
    return pd.DataFrame([bar.model_dump(mode="python") for bar in bars])


def load_market_csv(path: str | Path) -> tuple[MarketBar, ...]:
    """Read the canonical schema; no unit conversion or missing OHLC interpolation."""
    records: list[MarketBar] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"asset_id", "date", "open", "high", "low", "close", "volume", "amount"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(
                f"CSV missing fields: {sorted(required - set(reader.fieldnames or []))}"
            )
        for line, raw in enumerate(reader, start=2):
            values: dict[str, Any] = {key: value for key, value in raw.items() if value != ""}
            values["asset_id"] = asset_id(str(values["asset_id"]))
            values["volume"] = shares(values["volume"])
            try:
                records.append(MarketBar.model_validate(values))
            except ValueError as exc:
                raise ValueError(f"Invalid market CSV row {line}: {exc}") from exc
    keys = [(bar.asset_id, bar.date) for bar in records]
    if len(keys) != len(set(keys)):
        raise ValueError("CSV has duplicate asset/date bars")
    return tuple(sorted(records, key=lambda bar: (bar.date, bar.asset_id)))
