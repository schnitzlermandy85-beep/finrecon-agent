from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from ashare_agent.backtest import run_backtest
from ashare_agent.risk import (
    ExecutionEngine,
    Order,
    OrderStatus,
    Portfolio,
    Strategy,
    StrategySignal,
    TradeRule,
)


def fill(engine, order, portfolio, session=0, **kwargs):
    return engine.execute(
        order,
        portfolio,
        session=session,
        session_date=date(2024, 1, 2),
        open_price=Decimal("10"),
        volume=1000000,
        **kwargs,
    )


def test_settlement_fees_and_no_fictitious_exit():
    engine = ExecutionEngine([TradeRule(slippage_rate=Decimal("0"))])
    account = Portfolio(Decimal("10000"))
    buy = fill(engine, Order("buy", "sh.600001", "buy", 500), account)
    assert buy.status == OrderStatus.FILLED
    assert account.cash == Decimal("4995")
    sell = fill(engine, Order("sell", "sh.600001", "sell", 500), account)
    assert sell.status == OrderStatus.BLOCKED
    assert account.positions["sh.600001"].quantity == 500
    fill(engine, sell, account, session=1, limit_down=Decimal("10"))
    assert sell.status == OrderStatus.BLOCKED
    assert account.positions["sh.600001"].quantity == 500
    fill(engine, sell, account, session=2)
    assert sell.status == OrderStatus.FILLED
    assert account.cash == Decimal("9987.5")


def test_volume_cash_lot_and_invalid_rules():
    engine = ExecutionEngine([TradeRule(slippage_rate=Decimal("0"))])
    account = Portfolio(Decimal("1000"))
    order = fill(engine, Order("buy", "sh.600001", "buy", 100), account)
    assert order.status == OrderStatus.BLOCKED
    account = Portfolio(Decimal("100000"))
    order = engine.execute(
        Order("buy", "sh.600001", "buy", 1000),
        account,
        session=0,
        session_date=date(2024, 1, 2),
        open_price=Decimal("10"),
        volume=25000,
    )
    assert order.filled_quantity == 200 and order.status == OrderStatus.PARTIAL
    with pytest.raises(ValueError, match="No unique"):
        engine.rule_at(date(2020, 1, 1))
    with pytest.raises(ValueError, match="Overlapping"):
        ExecutionEngine([TradeRule(), TradeRule(effective_from=date(2024, 1, 1))])


def test_abstain_holds_and_risk_cannot_be_undone():
    engine = ExecutionEngine([TradeRule(slippage_rate=Decimal("0"))])
    account = Portfolio(Decimal("100000"))
    fill(engine, Order("buy", "sh.600001", "buy", 1000), account)
    targets, _ = Strategy().targets(
        [StrategySignal("sh.600001", None, "abstain")],
        account,
        {"sh.600001": Decimal("10")},
        peak_equity=Decimal("100000"),
    )
    assert 0 < targets["sh.600001"] < 0.2
    targets, reasons = Strategy().targets(
        [StrategySignal("sh.600001", 0.99)],
        account,
        {"sh.600001": Decimal("8")},
        peak_equity=Decimal("100000"),
    )
    assert targets["sh.600001"] == 0 and reasons == ["sh.600001:stop_loss"]
    targets, _ = Strategy().targets(
        [StrategySignal("sh.600002", 0.99, evidence_tier="hypothetical")],
        account,
        {"sh.600001": Decimal("10")},
        peak_equity=Decimal("100000"),
    )
    assert "sh.600002" not in targets


def test_next_session_only_and_missing_calendar_rejected():
    bars = pd.DataFrame(
        {
            "date": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "asset_id": ["sh.600001"] * 3,
            "open": [10, 11, 12],
            "close": [10, 11, 12],
            "volume": [1000000] * 3,
            "eligible": [True] * 3,
            "suspended": [False] * 3,
        }
    )
    predictions = pd.DataFrame(
        {"date": ["2024-01-02", "2024-01-03"], "asset_id": ["sh.600001"] * 2, "p_final": [0.9, 0.1]}
    )
    result = run_backtest(bars, predictions)
    assert result.equity["held_shares"].iloc[0] == 0
    assert result.orders[0].fill_price == Decimal("11.011")
    assert result.orders[1].side == "sell"
    other = bars.iloc[:2].copy()
    other["asset_id"] = "sh.600002"
    with pytest.raises(ValueError, match="Missing sessions"):
        run_backtest(pd.concat([bars, other]), predictions)
