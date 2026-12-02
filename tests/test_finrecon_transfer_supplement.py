import json
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace

import pytest

from finrecon.agents import AgentConfig, AgentResult
from finrecon.evidence import PacketEvidence
from finrecon.guards import Guarded
from finrecon.source_documents import OriginalPage
from finrecon.source_review import _terminal_review, run_source_review, supplement_terminal_review
from finrecon.transfer_supplement import TransferSupplementAgent


@dataclass
class Document:
    doc_id: str
    doc_type: str
    ocr_text: str
    title: str = ""


class Originals:
    def __init__(self, documents):
        self.documents = {d.doc_id: d.ocr_text for d in documents}

    def available(self, packet, document):
        return document in self.documents

    def read(self, packet, document, backend, max_pages):
        return (OriginalPage(1, self.documents[document], backend, (0, 0, 200, 200)),)


def documents(*, advice_amount="$5.00", opposite="in", duplicate=False, incoming_ref="TRX-001"):
    advice = Document("D001", "transfer_advice",
                      "Reference: TRX-001\nFrom Account: Cash\nTo Account: Reserve Cash\n"
                      f"Amount: {advice_amount}\nTransfer Date: 2025-01-01")
    outgoing = Document("D002", "bank_statement",
                        "Account Name: Operating Account\nAccount Number: A-001\nStatement Currency: USD\n"
                        "Opening Balance: $15\nClosing Balance: $10\n"
                        "- Date 2025-01-01 | Description Transfer out TRX-001 | Amount $-5.00 | Running Balance $10")
    incoming = Document("D003", "bank_statement",
                        "Account Name: Reserve Account\nAccount Number: A-002\nStatement Currency: USD\n"
                        "Opening Balance: $0\nClosing Balance: $5\n"
                        f"- Date 2025-01-01 | Description Transfer {opposite} {incoming_ref} | Amount\n"
                        "$5.00 | Running Balance $5")
    if duplicate:
        incoming.ocr_text += "\n- Date 2025-01-01 | Description Transfer in TRX-001 | Amount ?"
    return [advice, outgoing, incoming]


@pytest.mark.parametrize(("options", "status"), [
    ({}, "verified"),
    ({"advice_amount": "$4.00"}, "conflict"),
    ({"duplicate": True}, "unresolved"),
    ({"opposite": "out"}, "unresolved"),
    ({"incoming_ref": "TRX-002"}, "unresolved"),
])
def test_transfer_supplement_checks_both_original_rows(options, status):
    docs = documents(**options)
    packet = PacketEvidence(SimpleNamespace(documents=docs))
    result = TransferSupplementAgent(Originals(docs), "packet").review(packet, packet.documents[0])
    assert result.status == status
    assert result.pages_read == 3
    if status == "verified":
        assert result.amount == Decimal("5.00")
        assert [row.lines[0].document for row in result.movements] == ["D002", "D003"]
        assert result.posting()["doc_refs"] == ["D001"]


def test_supplement_does_not_assert_uniqueness_with_unread_bank():
    docs = documents()
    packet = PacketEvidence(SimpleNamespace(documents=docs))
    result = TransferSupplementAgent(Originals(docs), "packet", page_budget=2).review(packet, packet.documents[0])
    assert result.status == "unresolved"


def test_optional_ranking_cannot_skip_an_eligible_bank_document():
    docs = documents()
    docs.append(Document("D004", "bank_statement", "Account Name: Operating Account"))
    packet = PacketEvidence(SimpleNamespace(documents=docs))
    called = []

    def rank(task, scope):
        called.append(scope)
        return {"documents": ["D003", "NONEXISTENT", "D002"]}

    result = TransferSupplementAgent(Originals(docs), "packet", page_budget=3, rank=rank).review(
        packet, packet.documents[0])
    assert len(called) == 1
    assert {d["document"] for d in called[0]["banks"]} == {"D002", "D003", "D004"}
    assert result.status == "unresolved"


def _terminal_fixture(monkeypatch, advice_amount="$5.00"):
    original = documents(advice_amount=advice_amount)
    receipt = Document("D004", "expense_receipt", "Amount: $5")
    damaged = [Document("D001", "transfer_advice",
                        "Reference: TRX-001\nFrom Account: Cash\nTo Account: Reserve Cash\nAmount: ?"), *original[1:],
               receipt]
    unrelated = {"doc_refs": ["D004"], "debit_account": "Expense", "credit_account": "Cash", "amount": 5}
    held = {"doc_refs": ["D001"], "debit_account": "Reserve Cash", "credit_account": "Cash", "amount": 50}
    record = SimpleNamespace(documents=damaged, allowed_accounts={"Reserve Cash", "Cash", "Expense"})
    candidates = [unrelated, held]
    payload = {"entries": candidates, "has_inconsistency": False}
    result = AgentResult("test", json.dumps(payload), Guarded(payload, json.dumps(payload)))

    def coerce(record, findings, body):
        if findings:
            body = {**body, "entries": [], "has_inconsistency": True}
        return Guarded(body, json.dumps(body))

    monkeypatch.setattr("finrecon.source_review.JournalPlan", lambda packet, record: SimpleNamespace(sources=[]))
    monkeypatch.setattr("finrecon.source_review.coerce", coerce)
    monkeypatch.setattr("finrecon.source_review.check_ledger", lambda record, rows: {"ok": True})
    result.audit["final_evidence_review"] = _terminal_review(record, result, set(), None, True)
    return record, candidates, result, Originals([*original, receipt])


def test_terminal_supplement_replaces_only_the_held_transfer(monkeypatch):
    record, candidates, result, originals = _terminal_fixture(monkeypatch)
    supplement_terminal_review(record, result, set(), candidates, originals, "packet")
    assert result.guarded.submission["entries"] == [candidates[0], dict(candidates[1], amount=5.0)]
    final = result.audit["final_evidence_review"]
    assert final["auto_release_allowed"]
    assert final["entries"][1]["basis"] == "verified_transfer_bank_pair"
    assert result.audit["transfer_supplement"]["restored_entries"] == [1]


def test_terminal_supplement_conflict_closes_packet(monkeypatch):
    record, candidates, result, originals = _terminal_fixture(monkeypatch, "$4.00")
    supplement_terminal_review(record, result, set(), candidates, originals, "packet")
    assert result.guarded.submission["entries"] == []
    assert result.findings[0].code == "transfer_mismatch"
    assert result.audit["final_evidence_review"]["status"] == "conflict"
    assert not result.audit["final_evidence_review"]["auto_release_allowed"]


def test_valid_transfer_cannot_clear_a_conflict_elsewhere_in_the_packet(monkeypatch):
    record, candidates, result, originals = _terminal_fixture(monkeypatch)
    record.documents.append(Document("D005", "asset_disposal_notice", "Net Book Value: ?"))
    originals.documents["D005"] = "Original Cost: $10\nAccumulated Depreciation: $4\nNet Book Value: $9"
    supplement_terminal_review(record, result, set(), candidates, originals, "packet")
    assert result.findings[0].code == "asset_disposal_mismatch"
    assert result.guarded.submission["entries"] == []
    assert not result.audit["transfer_supplement"]["restored_entries"]
    assert not result.audit["final_evidence_review"]["auto_release_allowed"]


def test_source_review_uses_supplement_by_default_when_originals_are_available(monkeypatch):
    @dataclass
    class Record:
        record_id: str = "packet"
        documents: tuple = ()
        expected_entries: tuple = ()
        expected_balance_sheet: object = None
        expected_inconsistency: bool = False
        expected_inconsistency_codes: tuple = ()
        inconsistency_reasons: tuple = ()
        allowed_accounts: tuple = ()
        metadata: dict = field(default_factory=dict)

    payload = {"entries": []}
    def initial_result(*args, **kwargs):
        return AgentResult("test", "", Guarded(payload, json.dumps(payload)))

    calls = []
    monkeypatch.setattr("finrecon.source_review._run_indexed_journal", initial_result)
    monkeypatch.setattr("finrecon.source_review.JournalPlan", lambda packet, record: SimpleNamespace(sources=[]))
    monkeypatch.setattr("finrecon.source_review.supplement_terminal_review", lambda *args: calls.append(args))
    originals = Originals([])
    run_source_review(Record(), "packet", None, AgentConfig(), originals)
    run_source_review(Record(), "packet", None, AgentConfig(), originals, use_transfer_supplement=False)
    run_source_review(Record(), "packet", None, AgentConfig())
    assert len(calls) == 1
    assert calls[0][4] is originals
