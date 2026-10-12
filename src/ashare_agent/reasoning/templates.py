"""Controlled economic mechanism templates: hypotheses stay outside Claim storage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ashare_agent.domain import Claim, stable_id
from ashare_agent.evidence import EvidenceStance
from ashare_agent.reasoning.graph import Assumption, InferredNode, ReasoningGraph, Step


@dataclass(frozen=True)
class RuleResult:
    assumptions: tuple[Assumption, ...]
    conclusion: InferredNode
    step: Step
    economic_quantity: Decimal | None
    economic_quantity_unit: str | None


def financial_margin_rule(
    revenue: Claim,
    cost: Claim,
    *,
    horizon: int,
    forecast_period: str,
    available_at: datetime,
    pass_through_approved: bool = False,
) -> RuleResult:
    """R - operating cost is a gross-surplus proxy, never net profit or return.

    Revenue and cost must be from the same reported period and use the same currency.
    A separate assumption is needed before inferring forward profitability.
    """
    if revenue.asset_id != cost.asset_id or revenue.period != cost.period:
        raise ValueError("Financial inputs must share asset and reporting period")
    if revenue.predicate != "revenue" or cost.predicate != "operating_cost":
        raise ValueError("Margin rule needs revenue and operating_cost claims")
    if revenue.unit != "CNY" or cost.unit != "CNY":
        raise ValueError("Margin proxy requires comparable CNY amounts")
    revenue_value, cost_value = Decimal(revenue.value), Decimal(cost.value)
    if not revenue_value.is_finite() or not cost_value.is_finite():
        raise ValueError("Financial rule requires finite numeric inputs")
    if revenue_value <= 0 or cost_value < 0:
        raise ValueError("Margin rule needs positive revenue and nonnegative operating costs")
    node = InferredNode.create(
        asset_id=revenue.asset_id,
        horizon=horizon,
        period=forecast_period,
        hypothesis="已披露收入与营业成本支持盈利空间假设（尚非收益预测）",
        available_at=available_at,
        subject="profitability",
        event_types=("financial", "cost"),
    )
    assumption = Assumption(
        stable_id("margin-assumption-v1", node.id),
        revenue.asset_id,
        "收入确认与成本口径可比，未来销量/售价、期间费用、税费与融资成本未抵消该机制",
        available_at,
        "profitability",
        ("financial", "cost", "demand"),
        pass_through_approved,
    )
    step = Step(
        stable_id("margin-step-v1", node.id, revenue.id, cost.id),
        node.id,
        (revenue.id, cost.id, assumption.id),
        "gross-surplus-proxy",
        "1.0.0",
        "毛盈余代理=营业收入−营业成本；外推盈利需要显式口径与传导假设，不能直接等同股价上涨",
        available_at,
        EvidenceStance.SUPPORT,
    )
    return RuleResult((assumption,), node, step, revenue_value - cost_value, "CNY")


def order_conversion_rule(
    order: Claim,
    *,
    horizon: int,
    forecast_period: str,
    available_at: datetime,
    conversion_approved: bool = False,
) -> RuleResult:
    if order.predicate not in {"order_value", "contract_value"} or order.unit != "CNY":
        raise ValueError("Order rule requires an explicit CNY order/contract amount")
    amount = Decimal(order.value)
    if not amount.is_finite() or amount < 0:
        raise ValueError("Order amount must be finite and nonnegative")
    node = InferredNode.create(
        asset_id=order.asset_id,
        horizon=horizon,
        period=forecast_period,
        hypothesis="已披露订单可转化为未来收入的条件性假设",
        available_at=available_at,
        subject="order_conversion",
        event_types=("order", "cancellation", "financial"),
    )
    assumption = Assumption(
        stable_id("order-assumption-v1", node.id),
        order.asset_id,
        "订单非重复累计，客户履约且未取消，交付与收入确认落在目标期间，产能和成本满足履约要求",
        available_at,
        "order_conversion",
        ("order", "cancellation", "financial", "capacity"),
        conversion_approved,
    )
    step = Step(
        stable_id("order-step-v1", node.id, order.id),
        node.id,
        (order.id, assumption.id),
        "order-conversion",
        "1.0.0",
        "订单金额属于条件性收入机会，未交付不得记为已确认收入",
        available_at,
    )
    return RuleResult((assumption,), node, step, None, None)


def return_expectation_rule(
    economic_node: InferredNode,
    *,
    available_at: datetime,
    expectation_revision_approved: bool = False,
) -> RuleResult:
    """Connect economic hypotheses to return hypotheses without inventing probability.

    Positive fundamentals need not produce positive stock returns: priced expectations,
    valuation, discount rates, the benchmark, and execution timing all intervene.
    """
    if economic_node.subject not in {"profitability", "order_conversion"}:
        raise ValueError("Return template needs a controlled profitability/order hypothesis")
    node = InferredNode.create(
        asset_id=economic_node.asset_id,
        horizon=economic_node.horizon,
        period=economic_node.period,
        hypothesis="经营机制改变未来股票收益的条件性假设（概率由独立预测模型估计）",
        available_at=available_at,
        subject="expected_return",
        event_types=("financial", "cost", "order", "valuation", "market", "cancellation"),
    )
    assumption = Assumption(
        stable_id("return-assumption-v1", node.id),
        economic_node.asset_id,
        "经营变化尚未充分计价；估值、市场预期、基准表现与风险折现没有抵消其影响；"
        "预测窗口与成交时点匹配",
        available_at,
        "expected_return",
        ("valuation", "market", "financial", "cost"),
        expectation_revision_approved,
    )
    step = Step(
        stable_id("return-step-v1", node.id, economic_node.id),
        node.id,
        (economic_node.id, assumption.id),
        "expectations-to-return",
        "1.0.0",
        "经营机制通过预期现金流、估值和折现率影响收益；图只提供可审计条件特征，"
        "不把收入增长、成本下降或支持强度直接转换为上涨概率",
        available_at,
    )
    return RuleResult((assumption,), node, step, None, None)


def install_rule(graph: ReasoningGraph, result: RuleResult) -> None:
    """Install assumptions and the validated step after its claims already exist."""
    for assumption in result.assumptions:
        graph.add_assumption(assumption)
    graph.add_step(result.step, result.conclusion)
