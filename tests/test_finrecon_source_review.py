from dataclasses import dataclass
from decimal import Decimal
import json
from types import SimpleNamespace

from finrecon.agents import AgentResult
from finrecon.guards import Guarded
from finrecon.source_checks import EvidenceState, check_source_documents, monetary_amount
from finrecon.source_documents import OriginalLine, OriginalPage
from finrecon.source_review import _model_notes, _plan, _read_originals, _terminal_review


@dataclass(frozen=True)
class Document:
    doc_id: str
    doc_type: str
    ocr_text: str
    title: str = ""


@dataclass(frozen=True)
class Record:
    documents: list[Document]


def test_strict_amount_requires_valid_grouping():
    assert monetary_amount("$55,205.97", "USD") == Decimal("55205.97")
    assert monetary_amount("$55.205.97", "USD") is None
    assert monetary_amount("($55,205.97)", "USD") == Decimal("-55205.97")
    assert monetary_amount("EUR 1.234,56", "EUR") == Decimal("1234.56")
    assert monetary_amount("EUR 123.56", "USD") is None
    assert monetary_amount("$5x.00", "USD") is None


def test_statement_distinguishes_conflict_from_a_missing_movement():
    body = ("Statement Currency: USD\nOpening Balance: $90.00\nClosing Balance: $80.00\n"
            "- Date 2024-01-01 | Amount ${amount} |\nRunning Balance $80.00")
    for value, expected in (("-10.00", EvidenceState.PASS), ("-20.00", EvidenceState.CONFLICT),
                            ("?", EvidenceState.NEEDS_REVIEW)):
        doc = Document("D001", "bank_statement", body.format(amount=value))
        check, = check_source_documents([doc])
        assert check.state is expected
        assert check.operands[1].line == 4


def test_no_tax_invoice_still_checks_line_items():
    data = Document("D001", "customer_invoice", "Total: $19.00\nItems:\n- Description A | Amount $9.00")
    check, = check_source_documents([data])
    assert check.state is EvidenceState.CONFLICT
    assert check.expected == Decimal("9.00")


def test_pdf_text_without_blank_lines_keeps_amounts_separate_from_footer():
    data = Document("D001", "vendor_invoice",
                    "Total: EUR 4,00\nLines:\n- Description A | Quantity 2 |\n"
                    "Amount EUR 4,00\nFooter\n------\nPage marker: D001")
    check, = check_source_documents([data])
    assert check.state is EvidenceState.PASS


def test_explicit_empty_bank_statement_can_pass():
    data = Document("D001", "bank_statement",
                    "Opening Balance: $90.00\nClosing Balance: $90.00\nRows: None")
    check, = check_source_documents([data])
    assert check.state is EvidenceState.PASS


def test_amount_can_wrap_across_pdf_lines():
    data = Document("D001", "bank_statement",
                    "Statement Currency: EUR\nOpening Balance: EUR 90,00\nClosing Balance: EUR 80,00\n"
                    "Rows:\n- Date 01/01/2024 | Amount EUR\n-10,00 | Running Balance EUR 80,00")
    # Negative amount continuations may end with additional labeled columns.
    check, = check_source_documents([data])
    assert check.state is EvidenceState.PASS


def test_reread_recovers_missing_evidence_without_changing_other_documents():
    invoice = Document("D001", "customer_invoice", "Total: \nItems:\n- Description A | Amount $9.00")
    other = Document("D002", "expense_receipt", "Amount: $5.00")

    class Store:
        def available(self, packet, doc):
            return True

        def origin(self, packet, doc):
            return "unit_test"

        def read(self, packet, doc, backend, max_pages):
            assert (packet, doc, backend) == ("example", "D001", "pdf_text")
            return (OriginalPage(1, "Total: $9.00\nItems:\n- Description A | Amount $9.00",
                                 backend, (0, 0, 200, 200)),)

    record = Record([invoice, other])
    updated, accepted, trace = _read_originals(record, "example", check_source_documents(record.documents),
                                              Store(), None, 2)
    assert updated.documents[0] != invoice
    assert updated.documents[1] == other
    assert accepted == {"D001": "pdf_text"}
    assert trace[0]["attempts"][0]["pages"][0]["page"] == 1


def test_tool_router_accepts_only_visible_documents_and_supported_tools():
    text = "Total:\nItems:\n- Description A | Amount $9.00"
    docs = [Document(doc, "customer_invoice", text) for doc in ("D001", "D002")]

    class Router:
        def ask(self, task, issues):
            assert {issue["document"] for issue in issues} == {"D001", "D002"}
            return {"routes": [
                {"document": "D002", "tool": "page_ocr"},
                {"document": "D001", "tool": "unknown"},
                {"document": "D099", "tool": "pdf_text"},
            ]}

    checks = check_source_documents(docs)
    assert _plan(checks, {"D001", "D002"}, Router()) == [("D002", "page_ocr"), ("D001", "pdf_text")]
    assert _plan(checks, {"D001", "D002"}, None) == [("D001", "pdf_text"), ("D002", "pdf_text")]


def test_terminal_review_preserves_grade_and_gates_only_when_enabled(monkeypatch):
    good = {"debit_account": "Cash", "credit_account": "Revenue", "amount": 5.0, "doc_refs": ["D001"]}
    bad = dict(good, doc_refs=["D002"])
    docs = [Document(doc, "expense_receipt", "Amount: $5.00") for doc in ("D001", "D002")]
    record = SimpleNamespace(documents=docs, allowed_accounts=["Cash", "Revenue"])
    monkeypatch.setattr("finrecon.source_review.JournalPlan", lambda packet, record: SimpleNamespace(
        sources=["D001"], deterministic=lambda source: [SimpleNamespace(to_dict=lambda: good)]))
    monkeypatch.setattr("finrecon.source_review.coerce",
                        lambda record, findings, payload: Guarded(payload, json.dumps(payload)))

    for enforce, entries, held in ((True, [good], [1]), (False, [good, bad], [])):
        payload = {"entries": [good, bad], "balance_sheet": {}}
        result = AgentResult("unit_test", json.dumps(payload), Guarded(payload, json.dumps(payload)))
        review = _terminal_review(record, result, {"D002"}, None, enforce)
        assert review["status"] == "needs_review"
        assert [x["evidence_grade"] for x in review["entries"]] == ["sufficient", "insufficient"]
        assert review["held_entries"] == held
        assert json.loads(result.guarded.text)["entries"] == entries


def _review_fixture(monkeypatch, documents, entries, audit=None):
    accounts = {entry[key] for entry in entries for key in ("debit_account", "credit_account")}
    record = SimpleNamespace(documents=documents, allowed_accounts=accounts)
    payload = {"entries": entries, "balance_sheet": {}}
    result = AgentResult("unit_test", json.dumps(payload), Guarded(payload, json.dumps(payload)), audit=audit or {})
    monkeypatch.setattr("finrecon.source_review.JournalPlan",
                        lambda packet, record: SimpleNamespace(sources=[]))
    monkeypatch.setattr("finrecon.source_review.coerce",
                        lambda record, findings, payload: Guarded(payload, json.dumps(payload)))
    return record, result


def test_unresolved_receipt_follows_invoice_reference_without_holding_billing(monkeypatch):
    advice = Document("D005", "payment_advice", "Reference: INV-001\nCounterparty: Acme")
    invoice = Document("D002", "customer_invoice", "Invoice Number: INV-001\nCustomer: Acme")
    unrelated = Document("D003", "customer_invoice", "Invoice Number: INV-002\nCustomer: Acme")
    receipt = {"debit_account": "Cash", "credit_account": "Accounts Receivable", "amount": 5, "doc_refs": ["D002"]}
    billing = dict(receipt, debit_account="Accounts Receivable", credit_account="Service Revenue")
    independent = dict(receipt, doc_refs=["D003"])
    record, result = _review_fixture(monkeypatch, [advice, invoice, unrelated], [receipt, billing, independent],
                                     {"settlement_proof": {"held": {"D005": "unverified"}}})
    final = _terminal_review(record, result, set(), None, True)
    task, = final["review_tasks"]
    assert task["document"] == "D005"
    assert task["business_references"] == ("INV-001",)
    assert task["related_entries"] == [0, 1]
    assert task["affected_entries"] == task["held_entries"] == [0]
    assert json.loads(result.guarded.text)["entries"] == [billing, independent]


def test_unresolved_receipt_does_not_block_separately_verified_receipt(monkeypatch):
    advice = Document("D005", "payment_advice", "Reference: INV-001")
    verified = Document("D006", "payment_advice", "Reference: INV-001")
    invoice = Document("D002", "customer_invoice", "Invoice Number: INV-001")
    receipt = {"debit_account": "Cash", "credit_account": "Accounts Receivable",
               "amount": 5, "doc_refs": ["D006", "D002"]}
    proof = {"held": {"D005": "unverified"}, "verified": {"D006": {
        "allocations": [{"invoice": "D002", "allocated": {"amount": "5.00"}}]}}}
    record, result = _review_fixture(monkeypatch, [advice, verified, invoice], [receipt],
                                     {"settlement_proof": proof})
    review = _terminal_review(record, result, set(), None, True)
    assert review["review_tasks"][0]["related_entries"] == [0]
    assert review["held_entries"] == []


def test_incomplete_transfer_requires_review_even_without_a_transfer_posting(monkeypatch):
    advice = Document("D015", "transfer_advice",
                      "Reference: TRX-001\nFrom Account: Cash\nTo Account: Reserve Cash\nAmount: $5.00")
    statement = Document("D020", "bank_statement", "- Description Transfer out TRX-001 | Amount $-5.00")
    receipt = Document("D001", "expense_receipt", "Total: $5.00")
    unrelated = {"debit_account": "Expense", "credit_account": "Cash", "amount": 5, "doc_refs": ["D001"]}
    record, result = _review_fixture(monkeypatch, [advice, statement, receipt], [unrelated])
    final = _terminal_review(record, result, set(), None, True)
    task, = final["review_tasks"]
    assert final["status"] == "needs_review"
    assert final["auto_release_allowed"] is False
    assert task["issue"] == "unverified_interbank_transfer"
    assert task["business_references"] == ("TRX-001",)
    assert task["related_entries"] == task["held_entries"] == []
    assert json.loads(result.guarded.text)["entries"] == [unrelated]


def test_model_review_separates_passed_checks_from_issues():
    observations = [{"entry": 0, "evidence": {"D002": "Amount: $4.530.84"}},
                    {"entry": 1, "evidence": {"D003": "Amount: $2,391.35"}}]
    passed = {"entry": 1, "document": "D003", "quote": "Amount: $2,391.35",
              "reason": "与明细一致", "status": "check_passed", "issue_code": None}
    issue = {"entry": 0, "document": "D002", "quote": "Amount: $4.530.84",
             "reason": "金额格式异常", "status": "issue", "issue_code": "missing_amount"}
    issues, checks = _model_notes({"observations": [passed, issue, dict(issue, quote="fabricated"),
                                                    dict(passed, status="issue")]}, observations)
    assert [x["entry"] for x in issues] == [0]
    assert [x["entry"] for x in checks] == [1]


def test_running_balance_catches_offsetting_amount_errors():
    text = ("Statement Currency: USD\nOpening Balance: $90.00\nClosing Balance: $80.00\n"
            "- Date 2024-01-01 | Amount $-20.00 | Running Balance $80.00\n"
            "- Date 2024-01-02 | Amount $10.00 | Running Balance $80.00")
    document = Document("D001", "bank_statement", text)
    checks = check_source_documents([document], running_balances=True)
    assert [check.state for check in checks] == [EvidenceState.PASS, EvidenceState.CONFLICT, EvidenceState.CONFLICT]
    assert [check.operands[1].line for check in checks[1:]] == [4, 5]


def test_bank_labels_and_running_balance_wrapping_from_image_recognition():
    text = ("StatementCurrency: USD\nOpeningBalance: $90.00\nClosingBalance: $80.00\n"
            "- Date 2024-01-01 | Amount $-10.00 | Running \nBalance $80.00")
    checks = check_source_documents([Document("D001", "bank_statement", text)], running_balances=True)
    assert [check.state for check in checks] == [EvidenceState.PASS, EvidenceState.PASS]


def test_field_reread_after_partial_pdf_text_tracks_position_and_confidence():
    invoice = Document("D001", "customer_invoice", "Total: $9.x0\nItems:\n- Description A | Amount $9.00")

    class Store:
        def available(self, packet, doc):
            return True

        def origin(self, packet, doc):
            return "unit_test"

        def read(self, packet, doc, backend, max_pages):
            assert backend == "pdf_text"
            return (OriginalPage(1, invoice.ocr_text, backend, (0, 0, 200, 200)),)

        def reread_fields(self, packet, doc, pages, labels, max_pages):
            assert labels == ("Total",)
            bounds = (15, 20, 80, 27)
            return (OriginalPage(1, "Total: $9.00", "region_ocr", bounds,
                                 (OriginalLine("Total: $9.00", bounds, 0.99),)),)

    record = Record([invoice])
    updated, accepted, trace = _read_originals(record, "example", check_source_documents(record.documents),
                                               Store(), None, 2, field_review=True)
    assert "Total: $9.00" in updated.documents[0].ocr_text
    assert accepted == {"D001": "pdf_text+region_ocr"}
    assert trace[0]["attempts"][1]["pages"][0]["lines"][0]["confidence"] == 0.99


def test_structured_table_fallback_reconciles_an_original_with_separate_columns():
    bank = Document("D001", "bank_statement", "Opening Balance: $90.00\nClosing Balance: $80.00")
    original = bank.ocr_text + "\nDate Reference Amount Running Balance\n2024-01-02 INV-1 -10.00 80.00"
    bounds = (0, 120, 200, 240)

    class Store:
        use_table_layout = True

        def available(self, packet, doc):
            return True

        def origin(self, packet, doc):
            return "unit_test"

        def read(self, packet, doc, backend, max_pages):
            assert backend == "pdf_text"
            return (OriginalPage(1, original, backend, (0, 0, 200, 320)),)

        def read_bank_table(self, packet, doc, max_pages):
            row = "- Date 2024-01-02 | Description INV-1 | Amount -10.00 | Running Balance 80.00"
            return (OriginalPage(1, row, "table_layout", bounds, (OriginalLine(row, bounds),)),)

    record = Record([bank])
    updated, accepted, trace = _read_originals(record, "example", check_source_documents(record.documents),
                                               Store(), None, 2, field_review=True)
    assert all(c.state is EvidenceState.PASS for c in check_source_documents(updated.documents,
                                                                             running_balances=True))
    assert accepted == {"D001": "pdf_text+table_layout"}
    assert trace[0]["attempts"][1]["pages"][0]["lines"][0]["bounds"] == bounds
