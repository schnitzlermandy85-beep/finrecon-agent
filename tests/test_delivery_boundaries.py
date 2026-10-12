"""Historical information, audit persistence, and usable-evidence delivery contracts."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from ashare_agent.audit import AuditLedger, verify_ledger
from ashare_agent.backtest import run_backtest
from ashare_agent.data import RawStore, make_raw_document
from ashare_agent.domain import ReplayMode, UseTier
from ashare_agent.risk import TradeRule
from ashare_agent.workflow import Budget, ClaimAssessment, analyze_snapshot


def zero_cost_rule():
    return TradeRule(
        commission_rate=Decimal("0"),
        min_commission=Decimal("0"),
        sell_tax_rate=Decimal("0"),
        slippage_rate=Decimal("0"),
        participation_rate=Decimal("1"),
    )


def bars_and_predictions():
    bars = pd.DataFrame(
        {
            "date": pd.bdate_range("2024-01-02", periods=3),
            "asset_id": "A",
            "open": [10.0, 10.9, 10.9],
            "close": [10.0, 10.9, 10.9],
            "volume": [100, 1000000, 1000000],
            "eligible": True,
            "suspended": False,
        }
    )
    prediction = pd.DataFrame({"date": [bars.iloc[0]["date"]], "asset_id": ["A"], "p_final": [0.9]})
    return bars, prediction


def test_future_full_session_volume_cannot_increase_opening_fill():
    bars, prediction = bars_and_predictions()
    result = run_backtest(bars, prediction, rules=[zero_cost_rule()])
    assert sum(order.filled_quantity for order in result.orders if order.side == "buy") == 100
    bars.loc[1, "volume"] = 1000000000
    repeated = run_backtest(bars, prediction, rules=[zero_cost_rule()])
    assert result.orders[0].filled_quantity == repeated.orders[0].filled_quantity


def test_candidate_cap_rechecked_after_opening_gap():
    bars, prediction = bars_and_predictions()
    bars["volume"] = 1000000
    prediction["evidence_tier"] = "candidate"
    result = run_backtest(bars, prediction, rules=[zero_cost_rule()])
    assert result.equity.iloc[1]["exposure"] <= 0.05


def test_unassessed_fusion_cannot_open_position():
    bars, prediction = bars_and_predictions()
    prediction["decision_basis"] = "evidence_fusion"
    result = run_backtest(bars, prediction, rules=[zero_cost_rule()])
    assert not any(order.filled_quantity for order in result.orders)
    assert any("unassessed_evidence_fusion" in item for item in result.diagnostics)


def test_audit_requires_existing_file_and_object_schema(tmp_path):
    with pytest.raises(FileNotFoundError):
        verify_ledger(tmp_path / "missing.jsonl")
    path = tmp_path / "broken.jsonl"
    path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="schema"):
        verify_ledger(path)


def test_audit_freezes_callers_nested_values(tmp_path):
    path = tmp_path / "audit.jsonl"
    instant = datetime(2024, 1, 2, tzinfo=UTC)
    versions = {"code": "first"}
    payload = {"orders": [{"quantity": 100}]}
    ledger = AuditLedger(path, run_id="fixture", versions=versions)
    ledger.append("fill", payload, generated_at=instant, data_cutoff=instant)
    versions["code"] = "changed"
    payload["orders"][0]["quantity"] = 999
    assert ledger.events[0]["versions"]["code"] == "first"
    assert ledger.events[0]["payload"]["orders"][0]["quantity"] == 100
    assert verify_ledger(path) == ledger.events


def stored_fixture():
    cutoff = datetime(2024, 1, 2, 10, tzinfo=UTC)
    store = RawStore()
    document = make_raw_document(
        source_id="fixture",
        source_record_id="1",
        record_version=1,
        source_group_id="origin",
        asset_ids=("A",),
        event_type="financial",
        content="2023年第三季度营业收入10亿元，营业成本6亿元。",
        source_uri="synthetic://1",
        published_at=cutoff - timedelta(hours=1),
        available_at=cutoff - timedelta(hours=1),
        ingested_at=cutoff - timedelta(minutes=30),
    )
    store.append(document)
    return store, cutoff


@pytest.mark.parametrize("mode", [ReplayMode.PUBLIC, ReplayMode.SYSTEM])
def test_future_manual_assessment_forbidden_even_with_past_fit_cutoff(mode):
    store, cutoff = stored_fixture()
    first = analyze_snapshot(store, "A", data_cutoff=cutoff, decision_at=cutoff)
    assessment = ClaimAssessment(
        claim_id=first.claims[0].id,
        probability=0.99,
        calibrated=True,
        generated_at=cutoff + timedelta(days=1),
        calibration_fit_cutoff=cutoff - timedelta(days=1),
        actor="reviewer",
        reason="future review",
        version="v2",
    )
    result = analyze_snapshot(
        store,
        "A",
        data_cutoff=cutoff,
        decision_at=cutoff,
        replay_mode=mode,
        assessments=(assessment,),
    )
    assert all(claim.tier() == UseTier.HYPOTHETICAL for claim in result.claims)
    store.close()


def test_graph_budget_does_not_return_uncommitted_document(tmp_path):
    store, cutoff = stored_fixture()
    path = tmp_path / "audit.jsonl"
    ledger = AuditLedger(path, run_id="bounded", versions={"code": "test"})
    result = analyze_snapshot(
        store,
        "A",
        data_cutoff=cutoff,
        decision_at=cutoff,
        budget=Budget(max_graph_nodes=1),
        ledger=ledger,
    )
    assert result.status == "abstain"
    assert result.claims == () and not result.graph.nodes
    assert len(result.graph.claims) <= 1
    events = verify_ledger(path)
    assert all(event["phase"] != "extract_and_validate" for event in events)
    assert json.loads(path.read_text(encoding="utf-8"))["payload"]["status"] == "abstain"
    store.close()


def test_accounting_does_not_recopy_large_provenance_for_each_session():
    class LargeLineage:
        copies = 0

        def __deepcopy__(self, memo):
            type(self).copies += 1
            if self.copies > 8:
                raise RuntimeError("Repeated full provenance copy in daily numeric operations")
            return LargeLineage()

    bars, prediction = bars_and_predictions()
    lineage = LargeLineage()
    bars.attrs["lineage"] = lineage
    result = run_backtest(bars, prediction, rules=[zero_cost_rule()])
    assert len(result.equity) == 3
    assert bars.attrs["lineage"] is lineage
