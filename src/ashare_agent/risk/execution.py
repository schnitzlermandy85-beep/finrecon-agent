"""Decimal accounting, conservative daily fills and historical rule selection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from enum import StrEnum


def money(value: Decimal | float | int | str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Non-finite accounting value")
    return result


class OrderStatus(StrEnum):
    PENDING = "pending"
    FILLED = "filled"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class TradeRule:
    version: str = "mainboard-research-v1"
    effective_from: date = date(2023, 8, 28)
    effective_to: date | None = None
    lot_size: int = 100
    settlement_sessions: int = 1
    commission_rate: Decimal = Decimal("0.0003")
    min_commission: Decimal = Decimal("5")
    sell_tax_rate: Decimal = Decimal("0.0005")
    slippage_rate: Decimal = Decimal("0.001")
    participation_rate: Decimal = Decimal("0.01")

    def __post_init__(self) -> None:
        if self.lot_size < 1 or self.settlement_sessions < 1:
            raise ValueError("Invalid lot size or settlement")
        for value in (
            self.commission_rate,
            self.min_commission,
            self.sell_tax_rate,
            self.slippage_rate,
            self.participation_rate,
        ):
            if not value.is_finite() or value < 0:
                raise ValueError("Invalid execution rule")
        if self.slippage_rate >= 1 or not 0 < self.participation_rate <= 1:
            raise ValueError("Invalid price or volume participation")


@dataclass
class Position:
    quantity: int = 0
    average_cost: Decimal = Decimal("0")
    # session index -> acquired shares; only sufficiently aged lots can be sold
    lots: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class Portfolio:
    cash: Decimal
    positions: dict[str, Position] = field(default_factory=dict)
    total_cost: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        self.cash = money(self.cash)
        if self.cash < 0:
            raise ValueError("Negative initial cash")

    def equity(self, prices: dict[str, Decimal]) -> Decimal:
        missing = {
            asset for asset, pos in self.positions.items() if pos.quantity and asset not in prices
        }
        if missing:
            raise ValueError(f"Cannot mark holdings without prices: {sorted(missing)}")
        return self.cash + sum(
            (
                money(prices[asset]) * pos.quantity
                for asset, pos in self.positions.items()
                if pos.quantity
            ),
            Decimal("0"),
        )


@dataclass
class Order:
    id: str
    asset_id: str
    side: str
    quantity: int
    remaining: int = field(init=False)
    status: OrderStatus = OrderStatus.PENDING
    reason: str = ""
    filled_quantity: int = 0
    fill_price: Decimal | None = None
    cost: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if self.side not in {"buy", "sell"} or self.quantity <= 0:
            raise ValueError("Invalid order")
        self.remaining = self.quantity


class ExecutionEngine:
    def __init__(self, rules: list[TradeRule]) -> None:
        if not rules:
            raise ValueError("At least one historical rule is required")
        self.rules = sorted(rules, key=lambda rule: rule.effective_from)
        for index, rule in enumerate(self.rules):
            if rule.effective_to is not None and rule.effective_to <= rule.effective_from:
                raise ValueError("Empty rule validity interval")
            if index:
                previous_end = self.rules[index - 1].effective_to
                if previous_end is None or previous_end > rule.effective_from:
                    raise ValueError("Overlapping historical rules")

    def rule_at(self, session_date: date) -> TradeRule:
        eligible = [
            rule
            for rule in self.rules
            if rule.effective_from <= session_date
            and (rule.effective_to is None or session_date < rule.effective_to)
        ]
        if len(eligible) != 1:
            raise ValueError(f"No unique trading rule for {session_date}")
        return eligible[0]

    def execute(
        self,
        order: Order,
        portfolio: Portfolio,
        *,
        session: int,
        session_date: date,
        open_price: Decimal,
        volume: int,
        suspended: bool = False,
        limit_up: Decimal | None = None,
        limit_down: Decimal | None = None,
        volume_used: int = 0,
        max_buy_quantity: int | None = None,
    ) -> Order:
        if order.status in {OrderStatus.FILLED, OrderStatus.CANCELLED}:
            return order
        rule = self.rule_at(session_date)
        price = money(open_price)
        if suspended or volume <= 0 or price <= 0:
            order.status, order.reason = OrderStatus.BLOCKED, "suspended_or_no_liquidity"
            return order
        if order.side == "buy" and limit_up is not None and price >= money(limit_up):
            order.status, order.reason = OrderStatus.BLOCKED, "limit_up"
            return order
        if order.side == "sell" and limit_down is not None and price <= money(limit_down):
            order.status, order.reason = OrderStatus.BLOCKED, "limit_down"
            return order
        price *= Decimal("1") + rule.slippage_rate * (1 if order.side == "buy" else -1)
        if limit_up is not None:
            price = min(price, money(limit_up))
        if limit_down is not None:
            price = max(price, money(limit_down))
        capacity = max(0, int(money(volume) * rule.participation_rate) - volume_used)
        position = portfolio.positions.setdefault(order.asset_id, Position())
        quantity = min(order.remaining, capacity)
        if order.side == "buy":
            if max_buy_quantity is not None:
                quantity = min(quantity, max(0, max_buy_quantity))
            quantity = quantity // rule.lot_size * rule.lot_size
            budget = max(Decimal("0"), portfolio.cash - rule.min_commission)
            affordable = int(
                (budget / (price * (1 + rule.commission_rate))).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
            quantity = min(quantity, affordable // rule.lot_size * rule.lot_size)
        else:
            sellable = sum(
                shares
                for acquired, shares in position.lots
                if session - acquired >= rule.settlement_sessions
            )
            quantity = min(quantity, sellable)
            # Odd remainder may be liquidated only when selling the entire position.
            if quantity < position.quantity:
                quantity = quantity // rule.lot_size * rule.lot_size
        if quantity <= 0:
            order.status, order.reason = OrderStatus.BLOCKED, "cash_volume_or_settlement"
            return order
        turnover = price * quantity
        fee = max(rule.min_commission, turnover * rule.commission_rate)
        fee += turnover * rule.sell_tax_rate if order.side == "sell" else Decimal("0")
        if order.side == "buy":
            if turnover + fee > portfolio.cash:
                raise AssertionError("Affordability guard failed")
            portfolio.cash -= turnover + fee
            position.average_cost = (position.average_cost * position.quantity + turnover + fee) / (
                position.quantity + quantity
            )
            position.quantity += quantity
            position.lots.append((session, quantity))
        else:
            portfolio.cash += turnover - fee
            position.quantity -= quantity
            remaining_to_sell = quantity
            new_lots: list[tuple[int, int]] = []
            for acquired, shares in position.lots:
                take = (
                    min(shares, remaining_to_sell)
                    if session - acquired >= rule.settlement_sessions
                    else 0
                )
                remaining_to_sell -= take
                if shares > take:
                    new_lots.append((acquired, shares - take))
            position.lots = new_lots
            if position.quantity == 0:
                position.average_cost = Decimal("0")
        portfolio.total_cost += fee
        order.remaining -= quantity
        order.filled_quantity += quantity
        order.fill_price = price
        order.cost += fee
        order.status = OrderStatus.FILLED if order.remaining == 0 else OrderStatus.PARTIAL
        order.reason = "filled" if order.remaining == 0 else "volume_cash_or_settlement_partial"
        return order
