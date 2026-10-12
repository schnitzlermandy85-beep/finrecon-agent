"""Final integration contracts: evidence gating, candidate fills and financial PIT."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from ashare_agent.backtest import run_backtest
from ashare_agent.data import make_raw_document
from ashare_agent.domain import SHANGHAI, RawDocument, ReplayMode
from ashare_agent.evidence import extract_claims
from ashare_agent.models import attach_fundamentals
from ashare_agent.risk import TradeRule


def no_fee() -> TradeRule:
    return TradeRule(
        commission_rate=Decimal("0"),
        min_commission=Decimal("0"),
        sell_tax_rate=Decimal("0"),
        slippage_rate=Decimal("0"),
        participation_rate=Decimal("1"),
    )


def daily_frame() -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=7)
    return pd.DataFrame(
        {
            "asset_id": "SH.600001",
            "date": dates,
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 1000000,
            "amount": 10000000.0,
            "eligible": True,
            "suspended": False,
        }
    )


def test_candidate_open_gap_respects_actual_candidate_cap() -> None:
    bars = daily_frame().iloc[:2].copy()
    bars.loc[bars.index[1], ["open", "close"]] = 10.9
    predictions = pd.DataFrame(
        [
            {
                "date": bars.iloc[0]["date"],
                "asset_id": "SH.600001",
                "p_final": 0.99,
                "evidence_tier": "candidate",
                "decision_basis": "evidence_fusion",
            }
        ]
    )
    result = run_backtest(bars, predictions, rules=[no_fee()])
    assert result.equity.iloc[-1]["exposure"] <= 0.05 + 1e-9


def test_evidence_fusion_without_permission_does_not_default_to_accepted() -> None:
    bars = daily_frame().iloc[:2].copy()
    predictions = pd.DataFrame(
        [
            {
                "date": bars.iloc[0]["date"],
                "asset_id": "SH.600001",
                "p_final": 0.99,
                "decision_basis": "evidence_fusion",
            }
        ]
    )
    result = run_backtest(bars, predictions, rules=[no_fee()])
    assert not any(order.side == "buy" and order.filled_quantity > 0 for order in result.orders)
    assert result.equity.iloc[-1]["held_shares"] == 0


def report(
    record: str, period: str, amount: str, published: datetime, *, version: int = 1
) -> RawDocument:
    return make_raw_document(
        source_id="tushare_income",
        source_record_id=record,
        record_version=version,
        source_group_id="issuer",
        asset_ids=("SH.600001",),
        event_type="financial_report",
        content=json.dumps({"end_date": period, "revenue": amount}),
        source_uri="fixture://financial",
        published_at=published,
        available_at=published,
        ingested_at=published,
    )


def test_newer_report_period_wins_over_late_old_period_correction() -> None:
    bars = daily_frame()
    old = report("q3", "20230930", "100000000", datetime(2024, 1, 2, 17, tzinfo=SHANGHAI))
    annual = report("annual", "20231231", "200000000", datetime(2024, 1, 5, 17, tzinfo=SHANGHAI))
    corrected_old = report(
        "q3", "20230930", "900000000", datetime(2024, 1, 6, 17, tzinfo=SHANGHAI), version=2
    )
    features = attach_fundamentals(bars, (old, annual, corrected_old), predicates=("revenue",))
    assert features.iloc[-1]["fundamental_revenue_log"] == pytest.approx(np.log1p(2))
    assert features.iloc[0]["fundamental_revenue_log"] == pytest.approx(np.log1p(1))


def test_system_claim_generation_cannot_be_backfilled_before_it_existed() -> None:
    bars = daily_frame()
    document = report("q3", "20230930", "100000000", datetime(2024, 1, 2, 17, tzinfo=SHANGHAI))
    generated = datetime(2024, 1, 5, 17, tzinfo=SHANGHAI)
    claims = extract_claims(document, generated_at=generated)
    public = attach_fundamentals(bars, claims, predicates=("revenue",), mode=ReplayMode.PUBLIC)
    system = attach_fundamentals(bars, claims, predicates=("revenue",), mode=ReplayMode.SYSTEM)
    assert public.iloc[0]["fundamental_revenue_missing"] == 0
    assert system.iloc[0]["fundamental_revenue_missing"] == 1
    assert system.iloc[-1]["fundamental_revenue_missing"] == 0
