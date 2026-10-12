"""Signals at session close execute at the NEXT session open only."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from ashare_agent.risk import (
    ExecutionEngine,
    Order,
    OrderStatus,
    Portfolio,
    Strategy,
    StrategySignal,
    TradeRule,
)
from ashare_agent.risk.execution import money


@dataclass
class BacktestResult:
    equity: pd.DataFrame
    orders: list[Order]
    metrics: dict[str, float]
    diagnostics: list[str]


def _limit(row: dict[str, Any], key: str) -> Decimal | None:
    value = row.get(key)
    return None if value is None or pd.isna(value) else money(value)


def run_backtest(
    bars: pd.DataFrame,
    predictions: pd.DataFrame,
    *,
    initial_cash: float = 100000.0,
    strategy: Strategy | None = None,
    rules: list[TradeRule] | None = None,
) -> BacktestResult:
    required = {"date", "asset_id", "open", "close", "volume", "eligible", "suspended"}
    if not required.issubset(bars.columns):
        raise ValueError(
            "Backtest requires historical eligibility and bars: "
            f"{sorted(required - set(bars.columns))}"
        )
    if not {"date", "asset_id", "p_final"}.issubset(predictions.columns):
        raise ValueError("Prediction schema is incomplete")
    bars = bars.copy()
    predictions = predictions.copy()
    bars.attrs.clear()
    predictions.attrs.clear()
    if (
        bars.duplicated(["date", "asset_id"]).any()
        or predictions.duplicated(["date", "asset_id"]).any()
    ):
        raise ValueError("Duplicate asset-session records")
    bars["date"] = pd.to_datetime(bars["date"]).dt.date
    predictions["date"] = pd.to_datetime(predictions["date"]).dt.date
    numeric = bars[["open", "close", "volume"]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all() or (numeric[:, :2] <= 0).any() or (numeric[:, 2] < 0).any():
        raise ValueError("Invalid bars; missing sessions must be explicitly represented")
    dates: list[date] = sorted(bars["date"].unique().tolist())
    if not dates:
        raise ValueError("No market sessions")
    for asset, group in bars.groupby("asset_id"):
        if group["date"].nunique() != len(dates):
            raise ValueError(f"Missing sessions for {asset}; explicitly carry marks for suspension")
    execution = ExecutionEngine(rules or [TradeRule()])
    policy = strategy or Strategy()
    portfolio = Portfolio(money(initial_cash))
    peak = portfolio.cash
    orders: list[Order] = []
    diagnostics: list[str] = []
    records: list[dict[str, Any]] = []
    previous_date: date | None = None
    previous_closing: dict[str, Decimal] = {}
    previous_rows: dict[str, dict[str, Any]] = {}
    for session, session_date in enumerate(dates):
        day_rows = bars.loc[bars["date"] == session_date].to_dict("records")
        by_asset = {str(row["asset_id"]): row for row in day_rows}
        opening = {asset: money(row["open"]) for asset, row in by_asset.items()}
        closing = {asset: money(row["close"]) for asset, row in by_asset.items()}
        forecast_rows = (
            predictions.loc[predictions["date"] == previous_date].to_dict("records")
            if previous_date
            else []
        )
        signals = [
            StrategySignal(
                asset_id=str(row["asset_id"]),
                probability=None if pd.isna(row["p_final"]) else float(row["p_final"]),
                status=str(row.get("status", "ok")).lower(),
                evidence_tier=str(
                    row.get(
                        "evidence_tier",
                        "hypothetical"
                        if row.get("decision_basis") == "evidence_fusion"
                        else "accepted",
                    )
                ),
                eligible=bool(previous_rows[str(row["asset_id"])]["eligible"]),
            )
            for row in forecast_rows
            if str(row["asset_id"]) in by_asset
        ]
        if any(
            row.get("decision_basis") == "evidence_fusion" and "evidence_tier" not in row
            for row in forecast_rows
        ):
            diagnostics.append(f"{session_date}:unassessed_evidence_fusion_cannot_add_exposure")
        signal_by_asset = {signal.asset_id: signal for signal in signals}
        # Eligibility changes can close existing holdings even without a new forecast.
        existing_ids = {signal.asset_id for signal in signals}
        for asset, position in portfolio.positions.items():
            if position.quantity and asset not in existing_ids:
                signals.append(
                    StrategySignal(
                        asset, None, "abstain", eligible=bool(previous_rows[asset]["eligible"])
                    )
                )
        decision_prices = previous_closing or opening
        targets, risk_reasons = policy.targets(
            signals, portfolio, decision_prices, peak_equity=peak
        )
        diagnostics.extend(f"{session_date}:{reason}" for reason in risk_reasons)
        # Fresh target supersedes pending requests; blocked holdings stay in the account.
        for order in orders:
            if order.status in {OrderStatus.PENDING, OrderStatus.PARTIAL, OrderStatus.BLOCKED}:
                order.status, order.reason = OrderStatus.CANCELLED, "superseded_by_new_target"
        decision_equity = portfolio.equity(decision_prices)
        rule = execution.rule_at(session_date)
        new_orders: list[Order] = []
        for asset, weight in sorted(targets.items()):
            held_position = portfolio.positions.get(asset)
            held = held_position.quantity if held_position else 0
            target = (
                int(decision_equity * money(weight) / decision_prices[asset] + Decimal("0.000001"))
                // rule.lot_size
                * rule.lot_size
            )
            delta = target - held
            if delta:
                new_orders.append(
                    Order(f"{session}-{asset}", asset, "buy" if delta > 0 else "sell", abs(delta))
                )
        used: dict[str, int] = {}
        for order in sorted(new_orders, key=lambda item: (item.side != "sell", item.asset_id)):
            row = by_asset[order.asset_id]
            allowed_buy: int | None = None
            if order.side == "buy":
                # Execution can reduce an already-authorized order; it cannot invent a signal.
                # Recheck ACTUAL holdings after sells; blocked exits never create free slots.
                held_count = sum(position.quantity > 0 for position in portfolio.positions.values())
                actual_position = portfolio.positions.get(order.asset_id)
                held = actual_position.quantity if actual_position else 0
                if (held == 0 and held_count >= policy.config.max_positions) or not bool(
                    row["eligible"]
                ):
                    order.status, order.reason = (
                        OrderStatus.BLOCKED,
                        "actual_holding_or_eligibility_limit",
                    )
                    orders.append(order)
                    continue
                current_equity = portfolio.equity(opening)
                current_notional = current_equity - portfolio.cash
                fill_price = opening[order.asset_id] * (1 + rule.slippage_rate)
                worst_fee = max(
                    rule.min_commission, fill_price * order.quantity * rule.commission_rate
                )
                # Slippage and fees reduce post-fill equity. Reserve them before computing room.
                estimated_equity = (
                    current_equity
                    - worst_fee
                    - (fill_price - opening[order.asset_id]) * order.quantity
                )
                source_signal = signal_by_asset.get(order.asset_id)
                position_cap = (
                    policy.config.candidate_weight_cap
                    if source_signal and source_signal.evidence_tier == "candidate"
                    else policy.config.max_position
                )
                single_room = (
                    estimated_equity * money(position_cap) - opening[order.asset_id] * held
                )
                total_room = (
                    estimated_equity * money(policy.config.max_total_exposure) - current_notional
                )
                room = max(Decimal("0"), min(single_room, total_room))
                allowed_buy = int(room / fill_price) // rule.lot_size * rule.lot_size
            execution.execute(
                order,
                portfolio,
                session=session,
                session_date=session_date,
                open_price=opening[order.asset_id],
                # At the open, full-session volume is unknown. Use yesterday's observed volume.
                volume=int(previous_rows.get(order.asset_id, {}).get("volume", 0)),
                suspended=bool(row["suspended"]),
                limit_up=_limit(row, "limit_up"),
                limit_down=_limit(row, "limit_down"),
                volume_used=used.get(order.asset_id, 0),
                max_buy_quantity=allowed_buy,
            )
            used[order.asset_id] = used.get(order.asset_id, 0) + order.filled_quantity
            orders.append(order)
        equity_close = portfolio.equity(closing)
        peak = max(peak, equity_close)
        records.append(
            {
                "date": session_date,
                "equity": float(equity_close),
                "cash": float(portfolio.cash),
                "cost": float(portfolio.total_cost),
                "held_shares": sum(pos.quantity for pos in portfolio.positions.values()),
                "exposure": float((equity_close - portfolio.cash) / equity_close),
            }
        )
        previous_date = session_date
        previous_closing, previous_rows = closing, by_asset
    curve = pd.DataFrame(records)
    returns = curve["equity"].pct_change().fillna(0.0)
    mean = float(returns.mean())
    deviation = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    annual = float((curve["equity"].iloc[-1] / initial_cash) ** (252 / len(curve)) - 1)
    drawdown = float((1 - curve["equity"] / curve["equity"].cummax()).max())
    turnover = sum(float(order.fill_price or 0) * order.filled_quantity for order in orders) / max(
        float(curve["equity"].mean()), 1.0
    )
    metrics = {
        "annualized_return": annual,
        "total_return": float(curve["equity"].iloc[-1] / initial_cash - 1),
        "sharpe_zero_rf": math.sqrt(252) * mean / deviation if deviation > 0 else 0.0,
        "max_drawdown": drawdown,
        "turnover": turnover,
        "transaction_cost": float(portfolio.total_cost),
        "fill_ratio": sum(order.filled_quantity for order in orders)
        / max(sum(order.quantity for order in orders), 1),
    }
    return BacktestResult(curve, orders, metrics, diagnostics)
