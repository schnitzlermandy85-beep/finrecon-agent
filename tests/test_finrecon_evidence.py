import json
from decimal import Decimal
from types import SimpleNamespace as Record

import pytest

from finrecon.agents import AgentConfig, run_evidence_agent, run_indexed_decompose
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence, number
from finrecon.invariants import reconcile_evidence


def document(doc_id, kind, text):
    return Record(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=text)


@pytest.mark.parametrize(("raw", "expected"), [
    ("EUR 2.827,94", "2827.94"), ("GBP 2,827.94", "2827.94"),
    ("$-25.04", "-25.04"), ("(₹1,25,000.28)", "-125000.28"),
    ("1.3800", "1.3800"), ("31%", "31"), ("N/A", None),
])
def test_complete_amount_parsing(raw, expected):
    assert number(raw) == (Decimal(expected) if expected is not None else None)


def test_normal_decimal_comma_invoice_and_wrapped_allocations():
    record = Record(documents=[
        document("D1", "vendor_invoice", "Subtotal: EUR 2.827,94\nTax Amount: EUR 268,65\nTotal: EUR 3.096,59"),
        document("D2", "payment_advice", "Amount: EUR 150,00\n\n- Reference INV-001 | Allocated Amount\n  EUR 80,00\n- Reference INV-002 | Allocated Amount EUR 75,00"),
    ])
    findings = reconcile_evidence(PacketEvidence(record))
    assert [finding.code for finding in findings] == ["payment_allocation_mismatch"]
    assert findings[0].documents == ["D2"]
    assert findings[0].difference == -5.0
    client = ScriptedClient([])
    result = run_evidence_agent(client, record, "", AgentConfig())
    assert client.calls == []
    assert result.guarded.submission["entries"] == []


def test_disposal_uses_visible_gain_or_loss_magnitude():
    doc = document("D1", "asset_disposal_notice", "Original Cost: $500\nAccumulated Depreciation: $100\nNet Book Value: $400\nProceeds Amount: $300\nGain Loss Amount: $100")
    assert reconcile_evidence(PacketEvidence(Record(documents=[doc]))) == []


def test_indexed_decompose_does_not_short_circuit_valid_european_invoice():
    invoice = document("D1", "vendor_invoice", "Subtotal: EUR 2.827,94\nTax Amount: EUR 268,65\nTotal: EUR 3.096,59")
    record = Record(
        documents=[invoice], allowed_accounts=["Cash", "Rent Expense"],
        period_start="2025-01-01", period_end="2025-01-31", metadata={},
    )
    client = ScriptedClient(['{"postings": []}'])
    result = run_indexed_decompose(client, record, "", AgentConfig())
    assert len(client.calls) == 1
    assert not result.guarded.submission["has_inconsistency"]


def test_batch_fallback_keeps_distinct_equal_amount_postings(monkeypatch):
    monkeypatch.setattr("finrecon.tools.check_ledger", lambda *_: {"ok": True})
    record = Record(
        documents=[document("D1", "expense_receipt", "Total: $5"), document("D2", "expense_receipt", "Total: $5")],
        allowed_accounts=["Cash", "Rent Expense"], period_start="2025-01-01", period_end="2025-01-31",
        metadata={},
    )
    posting = {"debit_account": "Rent Expense", "credit_account": "Cash", "amount": 5, "doc_refs": ["UNKNOWN"]}
    replies = [json.dumps({"documents": [{"doc_id": doc_id, "postings": [posting]}]}) for doc_id in ("D1", "D2")]
    client = ScriptedClient(replies)
    result = run_evidence_agent(client, record, "", AgentConfig())
    assert result.steps == 2
    assert [entry["doc_refs"] for entry in result.guarded.submission["entries"]] == [["D1"], ["D2"]]
