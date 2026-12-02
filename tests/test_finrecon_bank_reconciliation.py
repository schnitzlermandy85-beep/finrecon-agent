from dataclasses import dataclass, replace
from types import SimpleNamespace

from finrecon.agents import AgentResult
from finrecon.bank_reconciliation import reconcile_bank_movements
from finrecon.guards import Guarded
from finrecon.source_checks import EvidenceState, SourceCheck
from finrecon.source_documents import OriginalPage
from finrecon.source_review import _read_originals, _supplement_packet_gate, apply_bank_reconciliation


@dataclass(frozen=True)
class Document:
    doc_id: str
    doc_type: str
    ocr_text: str
    title: str = ""


@dataclass(frozen=True)
class Packet:
    documents: list
    metadata: dict
    opening_balance: object = None
    period_start: str = "2025-01-01"
    period_end: str = "2025-01-31"
    allowed_accounts: tuple = ("Cash", "Salaries Expense", "Payroll Tax Expense")


class Originals:
    def __init__(self, documents):
        self.documents = {doc.doc_id: doc.ocr_text for doc in documents}

    def available(self, packet, doc):
        return doc in self.documents

    def origin(self, packet, doc):
        return "unit_test"

    def read(self, packet, doc, backend, max_pages):
        assert max_pages > 0
        return (OriginalPage(1, self.documents[doc], backend, (0, 0, 200, 200)),)


def _payroll_example():
    bank = Document("D001", "bank_statement",
                    "Period: January 2025\nAccount Name: Operating Account\nAccount Number: 123\n"
                    "Statement Currency: USD\nOpening Balance: $90.00\nClosing Balance: $66.00\n"
                    "- Date 2025-01-04 | Description Payroll PAY-001 | Amount $-12.00 | Running Balance $78.00\n"
                    "- Date 2025-01-05 | Description Payroll PAY-002 | Amount $-12.00 | Running Balance $66.00")
    payroll = [Document(doc, "payroll_summary", f"Date: 2025-01-0{day}\nRun Number: PAY-00{i}\n"
                        "Gross Pay: $10\nEmployer Tax: $2\nCash Outflow: $12")
               for i, (doc, day) in enumerate((("D002", 4), ("D003", 5)), 1)]
    record = Packet([bank, *payroll], {"period_label": "January 2025", "currency_code": "USD"},
                    SimpleNamespace(assets={"Cash": 90}))
    controls = [{"document": "D001", "account": "Cash", "observed": "66.00"}]
    return record, controls


def _row(doc, amount=10):
    return {"doc_refs": [doc], "debit_account": "Salaries Expense", "credit_account": "Cash", "amount": amount}


def test_payroll_repair_preserves_independent_equal_amounts_and_rebuilds_each_split():
    record, controls = _payroll_example()
    entries = [_row("D002"), _row("D002"), _row("D003")]
    repaired, report = reconcile_bank_movements(record, entries, controls, Originals(record.documents), "key")
    assert report["verified_movements"] == 2
    assert report["unresolved_entries"] == report["unresolved_movements"] == []
    assert sum(e == _row("D002") for e in repaired) == sum(e == _row("D003") for e in repaired) == 1
    assert [e["amount"] for e in repaired if e["debit_account"] == "Payroll Tax Expense"] == [2, 2]
    assert [edit["movement"]["line"] for edit in report["edits"]] == [7, 8]
    replayed, again = reconcile_bank_movements(record, repaired, controls, Originals(record.documents), "key")
    assert replayed == repaired and not again["edits"]


def test_unowned_equal_cash_row_and_wrong_date_never_authorize_an_addition():
    record, controls = _payroll_example()
    d1, d2, d3 = record.documents
    record = replace(record, documents=[d1, d2, replace(d3, ocr_text=d3.ocr_text.replace("01-05", "01-06"))])
    entries = [_row("D001")]
    updated, report = reconcile_bank_movements(record, entries, controls, Originals(record.documents), "key")
    assert updated == entries
    assert report["verified_movements"] == 0
    assert [row["reference"] for row in report["unresolved_movements"]] == ["PAY-001", "PAY-002"]


def test_receipt_number_can_identify_the_original_without_template_metadata():
    extracted = Document("D017", "expense_receipt", "Receipt Number: RCPT-0002\nTotal: $55.54")
    memo = Document("D018", "reclassification_memo", "Original Reference: RCPT-0002\nAmount: $855.54")
    source = replace(extracted, ocr_text=extracted.ocr_text.replace("55.54", "855.54"))
    packet = Packet([extracted, memo], {})
    check = SourceCheck("D017", "reclassification_source", EvidenceState.NEEDS_REVIEW, ())
    result, accepted, trace = _read_originals(packet, "key", (check,), Originals([source]), None, 2,
                                               field_review=True, linked_receipt_recovery=True)
    assert result.documents[0] == source
    assert accepted == {"D017": "pdf_text"}
    assert trace[0]["attempts"][0]["identity_basis"] == "unique_linked_receipt_number"

    conflicting_id = replace(source, ocr_text=source.ocr_text + "\nDocument ID: D009")
    result, accepted, _ = _read_originals(packet, "key", (check,), Originals([conflicting_id]), None, 2,
                                         field_review=True, linked_receipt_recovery=True)
    assert result == packet and not accepted


def test_bank_repair_preserves_other_holds_and_reports_applied_rows(monkeypatch):
    record, controls = _payroll_example()
    first = _row("D002")
    second = _row("D003")
    controls[0]["difference"] = "10.00"
    original_review = {
        "status": "needs_review", "auto_release_allowed": False, "entries": [], "output_entry_count": 1,
        "review_tasks": [{"document": "D004"}], "tools": {"ledger": {"controls": controls}},
    }
    result = AgentResult("unit_test", "", Guarded({"entries": [first]}, ""),
                         audit={"final_evidence_review": original_review})
    monkeypatch.setattr("finrecon.source_review.reconcile_bank_movements",
                        lambda *args: ([first, second], {"verified_postings": [first, second],
                                                        "unresolved_entries": [], "unresolved_movements": []}))
    monkeypatch.setattr("finrecon.source_review.coerce", lambda record, findings, payload: Guarded(payload, ""))

    def recheck(record, result, accepted, checks):
        result.audit["final_evidence_review"]["tools"] = {
            "ledger": {"ok": True, "controls": [{**controls[0], "difference": "0"}]},
            "posting_evidence": [{"state": "partial"}] * 2,
        }

    monkeypatch.setattr("finrecon.source_review.apply_terminal_tools", recheck)
    monkeypatch.setattr("finrecon.source_review._supplement_packet_gate",
                        lambda *args, **kwargs: ([], {"status": "unresolved"}))
    apply_bank_reconciliation(record, result, {}, (), Originals(record.documents), "key")
    assert result.guarded.submission["entries"] == [first]
    assert result.audit["bank_reconciliation"]["status"] == "draft_unchanged_originals_incomplete"
    monkeypatch.setattr("finrecon.source_review._supplement_packet_gate",
                        lambda *args, **kwargs: ([], {"status": "verified"}))
    apply_bank_reconciliation(record, result, {}, (), Originals(record.documents), "key")
    final = result.audit["final_evidence_review"]
    assert final["output_entry_count"] == len(final["entries"]) == 2
    assert [row["basis"] for row in final["entries"]] == ["bank_movement_and_source"] * 2
    assert not final["auto_release_allowed"]
    assert final["bank_release_blocker"] == "journal_completeness_unproven"
    assert result.audit["final_evidence_review_before_bank_reconciliation"] is original_review


def test_unclear_tax_notice_ownership_blocks_a_cash_repair():
    notice = Document("D001", "tax_regime_notice",
                      "Tax Regime: us_sales_tax\nTreatment: Purchase sales tax\n"
                      "Tax Rate: 6.25%\nJurisdiction Tax Amount: $0.01")
    invoices = [Document(key, "supplier_invoice", "Tax Label: US Sales Tax\nTax Rate: 6.25%\n"
                         "Items:\n- Description A | Amount $16.00\nSubtotal: $16.00\n"
                         "Tax Amount: $1.00\nTotal: $17.00") for key in ("D002", "D003")]
    packet = Packet([notice, *invoices], {})
    findings, gate = _supplement_packet_gate(packet, Originals(packet.documents), "key",
                                            require_jurisdiction_link=True)
    assert not findings
    assert gate["status"] == "unresolved"
    assert gate["ambiguous_purchase_tax_sources"] == {"D001": ["D002", "D003"]}


def test_identity_fallback_resolves_the_receipt_without_releasing_the_rest_of_the_draft():
    record, _ = _payroll_example()
    result = AgentResult("unit_test", "", Guarded({"entries": [_row("D002")]}, ""), audit={
        "final_evidence_review": {"status": "pass", "auto_release_allowed": True},
        "original_evidence": {"tool_trace": [{"document": "D017", "attempts": [
            {"identity_basis": "unique_linked_receipt_number"},
        ]}]},
    })
    apply_bank_reconciliation(record, result, {}, (), Originals(record.documents), "key")
    assert result.audit["final_evidence_review"] == {
        "status": "needs_review", "auto_release_allowed": False, "receipt_recovery_release_blocker": ["D017"],
    }
