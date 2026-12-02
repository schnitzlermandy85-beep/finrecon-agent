from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

from finrecon.agents import AgentResult
from finrecon.evidence import PacketEvidence
from finrecon.final_tools import inspect_packet, reconcile_ledger, verify_postings
from finrecon.guards import EMPTY_BALANCE_SHEET, Guarded
from finrecon.journal import JournalPlan
from finrecon.source_checks import check_source_documents
from finrecon.source_review import apply_terminal_tools


@dataclass
class Document:
    doc_id: str
    doc_type: str
    ocr_text: str
    title: str = ""


def test_packet_keeps_unread_operands_and_unlinked_documents_visible():
    record = SimpleNamespace(documents=[
        Document("D001", "inventory_rollforward",
                 "Opening Balance: $9\nAdditions: $1\nUsage Or Sales: \nWrite Down: $0\nEnding Balance: $10"),
        Document("D002", "secondary_copy", "Source Reference: INV-31\nTotal: $9"),
    ])
    packet = PacketEvidence(record)
    identity, link = inspect_packet(packet, check_source_documents(record.documents), set())
    assert identity["missing"] == ["Usage Or Sales"]
    assert link["missing"] == ["Source Reference → unique source Invoice Number"]
    assert identity["state"] == link["state"] == "needs_review"


def test_event_proof_finds_whole_omission_and_distinguishes_equal_amounts():
    record = SimpleNamespace(
        metadata={}, allowed_accounts={"Finished Goods Inventory", "Work In Process"},
        documents=[Document(key, "finished_goods_transfer_note", "Transfer Value: $9")
                   for key in ("D001", "D002")],
    )
    packet = PacketEvidence(record)
    plan = JournalPlan(packet, record)
    first, second = [plan.deterministic(doc)[0].to_dict() for doc in plan.sources]
    assessed, events = verify_postings(packet, [first, first], plan, {}, {})
    assert [row["basis"] for row in assessed] == ["document_event", "reused_proven_event_row"]
    assert [(row["document"], row["state"]) for row in events] == [("D001", "pass"), ("D002", "needs_review")]
    assessed, events = verify_postings(packet, [first, second], plan, {}, {})
    assert all(row["state"] == "pass" for row in (*assessed, *events))


def test_ledger_control_requires_account_currency_and_period(monkeypatch):
    body = ("Period: June\nAccount Name: Operating Account\nStatement Currency: USD\n"
            "Opening Balance: $90.00\nClosing Balance: $80.00")
    record = SimpleNamespace(
        metadata={"period_label": "June", "functional_currency_code": "USD"},
        opening_balance=SimpleNamespace(assets={"Cash": Decimal("90.00")}),
        documents=[Document("D001", "bank_statement", body),
                   Document("D002", "bank_statement", body.replace("June", "May"))],
    )
    submitted = {"assets": {"Cash": 70}, "liabilities": {}, "equity": {}}
    monkeypatch.setattr("finrecon.final_tools.check_ledger",
                        lambda record, entries: {"ok": True, "reconstructed_balance_sheet": {
                            **submitted, "total_assets": 70, "balanced": True,
                        }})
    entry = {"debit_account": "Expense", "credit_account": "Cash", "amount": 20, "doc_refs": ["D003"]}
    result = reconcile_ledger(record, PacketEvidence(record), [entry], submitted, {"D001", "D002"})
    assert result["report_matches"]
    control, = result["controls"]
    assert control["document"] == "D001"
    assert control["difference"] == "-10.00"
    assert control["participating_entries"] == [0]


def test_ambiguous_purchase_tax_holds_the_packet_without_a_bank_difference(monkeypatch):
    tax_notice = Document("D015", "tax_regime_notice",
                          "Tax Regime: us_sales_tax\nTreatment: Purchase sales tax\n"
                          "Tax Rate: 6.25%\nJurisdiction Tax Amount: $0.01")
    invoices = [Document(key, "supplier_invoice", "Tax Label: US Sales Tax\nTax Rate: 6.25%\n"
                         "Tax Amount: $10.00") for key in ("D016", "D003")]
    record = SimpleNamespace(documents=[tax_notice, *invoices], metadata={}, allowed_accounts=[])
    monkeypatch.setattr("finrecon.final_tools.check_ledger",
                        lambda record, entries: {"ok": True, "reconstructed_balance_sheet": EMPTY_BALANCE_SHEET})
    audit = {"final_evidence_review": {"status": "pass", "auto_release_allowed": True}}
    result = AgentResult("unit_test", "", Guarded({"entries": [], "balance_sheet": EMPTY_BALANCE_SHEET}, ""),
                         audit=audit)
    apply_terminal_tools(record, result, {}, ())
    terminal = audit["final_evidence_review"]
    assert terminal["status"] == "needs_review"
    assert terminal["auto_release_allowed"] is False
    blocker, = terminal["tools"]["release_blockers"]
    assert blocker["check"] == "purchase_tax_source_link"
    assert blocker["related_documents"] == ["D016", "D003"]
