from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from ashare_agent.domain import Claim, RawDocument, ReplayMode, VerificationStatus
from ashare_agent.evidence import EvidenceStance, extract_claims
from ashare_agent.reasoning import (
    InferredNode,
    ReasoningGraph,
    Step,
    financial_margin_rule,
    install_rule,
    order_conversion_rule,
    return_expectation_rule,
)

T = datetime(2026, 1, 1, tzinfo=UTC)


def claims(text: str = "2025年营业收入为10亿元，营业成本为6亿元。") -> tuple[Claim, ...]:
    doc = RawDocument(
        id="doc",
        source_id="source",
        source_record_id="record",
        record_version=1,
        source_group_id="origin",
        asset_ids=("600001",),
        event_type="financial",
        content=text,
        source_uri="fixture://doc",
        published_at=T,
        available_at=T,
        ingested_at=T,
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
    )
    return tuple(
        item.model_copy(update={"claim_probability": 0.99, "calibrated": True})
        for item in extract_claims(doc, generated_at=T)
    )


def node(hypothesis: str = "profit", period: str = "2026-01-01") -> InferredNode:
    return InferredNode.create(
        asset_id="600001",
        horizon=20,
        period=period,
        hypothesis=hypothesis,
        available_at=T,
        subject="profitability",
        event_types=("financial", "cost"),
    )


def step(identity: str, output: InferredNode, premises: tuple[str, ...]) -> Step:
    return Step(identity, output.id, premises, "rule", "1.0", "controlled mechanism", T)


def test_shared_leaf_and_duplicate_chains_do_not_add_strength() -> None:
    graph = ReasoningGraph()
    revenue, cost = claims()
    graph.add_claim(revenue)
    graph.add_claim(cost)
    first = node()
    graph.add_step(step("first", first, (revenue.id, cost.id)), first)
    before = graph.features(asset_id="600001", horizon=20, as_of=T)
    second = node("another_profit_chain")
    graph.add_step(step("second", second, (revenue.id, cost.id)), second)
    graph.add_step(step("copy", first, (revenue.id, cost.id, revenue.id)), first)
    assert graph.features(asset_id="600001", horizon=20, as_of=T) == before
    assert before.independent_evidence == 1
    assert before.support_strength == 0.99


def test_missing_premise_and_cycles_leave_graph_unmodified() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    first, second = node("first"), node("second")
    with pytest.raises(ValueError, match="Missing premise"):
        graph.add_step(step("missing", first, ("unknown",)), first)
    assert graph.nodes == {}
    graph.add_step(step("a", first, (revenue.id,)), first)
    graph.add_step(step("b", second, (first.id,)), second)
    with pytest.raises(ValueError, match="Cycle"):
        graph.add_step(step("cycle", first, (second.id,)), first)
    assert set(graph.steps) == {"a", "b"}


def test_inference_identity_separates_asset_horizon_and_period() -> None:
    first = node()
    other = node(period="2026-02-01")
    assert first.id != other.id
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    graph.add_step(step("a", first, (revenue.id,)), first)
    graph.add_step(step("b", other, (revenue.id,)), other)
    with pytest.raises(ValueError, match="Select period"):
        graph.features(asset_id="600001", horizon=20, as_of=T)
    assert (
        graph.features(
            asset_id="600001", horizon=20, as_of=T, period="2026-01-01"
        ).independent_evidence
        == 1
    )


def test_new_evidence_and_configuration_changes_route_before_descendants() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    first, second = node("first"), node("second")
    graph.add_step(step("a", first, (revenue.id,)), first)
    graph.add_step(step("b", second, (first.id,)), second)
    assert graph.affected((revenue.id,)) == {revenue.id, first.id, second.id}
    assert graph.route_new_evidence(asset_id="600001", event_type="cost") == {first.id, second.id}
    assert not graph.route_new_evidence(asset_id="other", event_type="cost")
    assert not graph.route_new_evidence(asset_id="600001", event_type="cost", subject="unrelated")
    assert graph.route_configuration_change(source_group_id="origin") == {
        revenue.id,
        first.id,
        second.id,
    }
    assert graph.route_configuration_change(rule_id="rule") == {first.id, second.id}


def test_withdrawal_invalidates_descendants_and_stale_features_are_excluded() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    first, second = node("first"), node("second")
    graph.add_step(step("a", first, (revenue.id,)), first)
    graph.add_step(step("b", second, (first.id,)), second)
    withdrawn = Claim.model_validate(
        revenue.model_dump()
        | {
            "verification_status": VerificationStatus.WITHDRAWN,
            "resolved_at": T + timedelta(days=1),
        }
    )
    affected = graph.update_claim(withdrawn)
    assert affected == {revenue.id, first.id, second.id}
    stale = graph.features(asset_id="600001", horizon=20, as_of=T + timedelta(days=1))
    assert stale.invalidated_nodes == 2 and stale.support_strength == 0
    graph.acknowledge_recomputed((first.id, second.id))
    fresh = graph.features(asset_id="600001", horizon=20, as_of=T + timedelta(days=1))
    assert fresh.invalidated_nodes == 0 and fresh.support_strength == 0


def test_unknown_claims_and_future_claims_do_not_gain_truth_score() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0].model_copy(update={"calibrated": False})
    graph.add_claim(revenue)
    first = node()
    graph.add_step(step("a", first, (revenue.id,)), first)
    features = graph.features(asset_id="600001", horizon=20, as_of=T)
    assert features.unknown_claims == 1 and features.support_strength == 0
    assert graph.features(asset_id="600001", horizon=20, as_of=T - timedelta(seconds=1)).vector == (
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    )


def test_decision_time_allows_legal_analysis_after_cutoff_without_future_evidence() -> None:
    graph = ReasoningGraph()
    decision = T + timedelta(minutes=15)
    revenue = claims()[0].model_copy(update={"generated_at": decision})
    graph.add_claim(revenue)
    output = InferredNode.create(
        asset_id="600001",
        horizon=20,
        period="2026-01-01",
        hypothesis="legal analysis",
        available_at=decision,
        subject="profitability",
        event_types=("financial",),
    )
    inference = Step(
        "late-analysis", output.id, (revenue.id,), "rule", "1", "recorded legal analysis", decision
    )
    graph.add_step(inference, output)
    assert not graph.features(
        asset_id="600001", horizon=20, as_of=T, mode=ReplayMode.SYSTEM
    ).independent_evidence
    assert (
        graph.features(
            asset_id="600001", horizon=20, as_of=T, decision_at=decision, mode=ReplayMode.SYSTEM
        ).independent_evidence
        == 1
    )
    future = claims()[1].model_copy(
        update={"available_at": T + timedelta(minutes=1), "generated_at": decision}
    )
    graph.add_claim(future)
    mixed = InferredNode.create(
        asset_id="600001",
        horizon=20,
        period="2026-01-01",
        hypothesis="future mixed",
        available_at=decision,
        subject="profitability",
        event_types=("financial",),
    )
    graph.add_step(
        Step(
            "mixed",
            mixed.id,
            (revenue.id, future.id),
            "rule",
            "1",
            "must not use partially eligible premises",
            decision,
        ),
        mixed,
    )
    assert (
        graph.features(
            asset_id="600001", horizon=20, as_of=T, decision_at=decision, mode=ReplayMode.SYSTEM
        ).independent_evidence
        == 1
    )


def test_opposite_chain_same_source_marks_conflict_not_two_independent_votes() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    first, second = node("a"), node("b")
    graph.add_step(step("support", first, (revenue.id,)), first)
    negative = step("oppose", second, (revenue.id,))
    negative = Step(
        negative.id,
        negative.conclusion_id,
        negative.premises,
        negative.rule_id,
        negative.rule_version,
        negative.mechanism,
        T,
        EvidenceStance.OPPOSE,
    )
    graph.add_step(negative, second)
    features = graph.features(asset_id="600001", horizon=20, as_of=T)
    assert features.conflict_ratio == 1
    assert features.support_strength == features.oppose_strength == 0


def test_templates_preserve_mechanism_assumptions_and_economic_boundary() -> None:
    revenue, cost = claims()
    result = financial_margin_rule(
        revenue, cost, horizon=20, forecast_period="2026-01-01", available_at=T
    )
    assert result.economic_quantity is not None
    assert str(result.economic_quantity) == "400000000"
    assert "股价" in result.step.mechanism
    assert not result.assumptions[0].approved
    graph = ReasoningGraph()
    graph.add_claim(revenue)
    graph.add_claim(cost)
    install_rule(graph, result)
    assert graph.features(asset_id="600001", horizon=20, as_of=T).unresolved_assumptions == 1
    assert len(graph.claims) == 2
    returns = return_expectation_rule(result.conclusion, available_at=T)
    install_rule(graph, returns)
    assert returns.economic_quantity is None
    assert "直接转换" in returns.step.mechanism
    assert graph.features(asset_id="600001", horizon=20, as_of=T).unresolved_assumptions == 2
    order = claims("2025年合同金额为800万元。")[0]
    conversion = order_conversion_rule(
        order, horizon=20, forecast_period="2026-01-01", available_at=T
    )
    assert conversion.economic_quantity is None
    with pytest.raises(ValueError, match="operating_cost"):
        financial_margin_rule(revenue, revenue, horizon=20, forecast_period="x", available_at=T)


def test_step_cannot_predate_inputs_or_silently_cross_forecast_scope() -> None:
    graph = ReasoningGraph()
    revenue = claims()[0]
    graph.add_claim(revenue)
    first = node()
    early = Step(
        "early", first.id, (revenue.id,), "rule", "1", "mechanism", T - timedelta(seconds=1)
    )
    with pytest.raises(ValueError, match="predates"):
        graph.add_step(early, first)
    graph.add_step(step("a", first, (revenue.id,)), first)
    other = node("other", period="2026-02-01")
    with pytest.raises(ValueError, match="forecast scopes"):
        graph.add_step(step("b", other, (first.id,)), other)
