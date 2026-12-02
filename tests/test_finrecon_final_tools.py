from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

from finrecon.evidence import PacketEvidence
from finrecon.final_tools import inspect_packet, reconcile_ledger, verify_postings
from finrecon.journal import JournalPlan
from finrecon.source_checks import check_source_documents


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
