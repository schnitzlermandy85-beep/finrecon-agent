import json
from datetime import UTC, datetime, timedelta

import pytest

from ashare_agent.audit import AuditLedger, verify_ledger
from ashare_agent.data import RawStore, make_raw_document
from ashare_agent.domain import ReplayMode, UseTier
from ashare_agent.workflow import ClaimAssessment, analyze_snapshot


def test_audit_tampering_detected(tmp_path):
    now = datetime(2024, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "audit.jsonl"
    ledger = AuditLedger(path, run_id="test", versions={"data": "fixture"})
    ledger.append("first", {"value": 1}, generated_at=now, data_cutoff=now)
    ledger.append("second", {"value": 2}, generated_at=now, data_cutoff=now)
    assert len(verify_ledger(path)) == 2
    records = path.read_text(encoding="utf-8").splitlines()
    item = json.loads(records[0])
    item["payload"]["value"] = 99
    records[0] = json.dumps(item)
    path.write_text("\n".join(records), encoding="utf-8")
    with pytest.raises(ValueError, match="content mismatch"):
        verify_ledger(path)


def test_future_assessment_cannot_upgrade_fact(tmp_path):
    cutoff = datetime(2024, 1, 2, 10, tzinfo=UTC)
    store = RawStore()
    document = make_raw_document(
        source_id="fixture",
        source_record_id="first",
        record_version=1,
        source_group_id="origin",
        asset_ids=("SH.600001",),
        event_type="financial",
        content="2023年第三季度营业收入10亿元，营业成本6亿元。",
        source_uri="synthetic://1",
        published_at=cutoff - timedelta(hours=1),
        available_at=cutoff - timedelta(hours=1),
        ingested_at=cutoff - timedelta(minutes=30),
    )
    store.append(document)
    result = analyze_snapshot(
        store, "SH.600001", data_cutoff=cutoff, decision_at=cutoff + timedelta(minutes=15)
    )
    assert result.claims
    assert all(claim.tier() == UseTier.HYPOTHETICAL for claim in result.claims)
    assessment = ClaimAssessment(
        claim_id=result.claims[0].id,
        probability=0.99,
        calibrated=True,
        generated_at=cutoff + timedelta(days=1),
        calibration_fit_cutoff=cutoff + timedelta(days=1),
        actor="test",
        reason="future label is forbidden",
        version="future",
    )
    repeat = analyze_snapshot(
        store,
        "SH.600001",
        data_cutoff=cutoff,
        decision_at=cutoff + timedelta(minutes=15),
        replay_mode=ReplayMode.SYSTEM,
        assessments=(assessment,),
    )
    assert all(claim.tier() == UseTier.HYPOTHETICAL for claim in repeat.claims)
    store.close()


def test_empty_snapshot_abstains():
    cutoff = datetime(2024, 1, 2, 10, tzinfo=UTC)
    store = RawStore()
    result = analyze_snapshot(store, "SH.600001", data_cutoff=cutoff, decision_at=cutoff)
    assert result.status == "abstain"
    store.close()
