import json
from copy import deepcopy
from types import SimpleNamespace as Record

import pytest

from finrecon.agents import AgentConfig, run_indexed_decompose_v2
from finrecon.clients import ScriptedClient
from finrecon.diagnose import compare_runs
from finrecon.evidence import PacketEvidence
from finrecon.journal import JournalPlan


def document(doc_id, kind, text):
    return Record(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=text)


def record(documents):
    return Record(documents=documents, period_start="2025-01-01", period_end="2025-01-31", metadata={},
                  allowed_accounts=["Cash", "Rent Expense", "Work In Process", "Accounts Receivable"])


def entry(amount, refs=()):
    return json.dumps({"postings": [{"amount": amount, "doc_refs": list(refs),
                                     "debit_account": "Rent Expense", "credit_account": "Cash"}]})


def test_all_sources_are_processed_and_equal_amounts_stay_distinct():
    documents = [document(f"D{i:03}", "expense_receipt", "Total: $5") for i in range(1, 19)]
    client = ScriptedClient(["broken", "still broken"] + [entry(5)] * 17)
    result = run_indexed_decompose_v2(client, record(documents), "", AgentConfig())
    assert result.steps == 19
    assert len(result.extraction) == 18
    assert not result.extraction[0]["valid"]
    refs = [posting["doc_refs"] for posting in result.guarded.submission["entries"]]
    assert refs == [[doc.doc_id] for doc in documents[1:]]


def test_citations_are_bound_to_the_source_and_visible_links():
    documents = [
        document("D001", "direct_labor_record", "Batch ID: BATCH-002\nLabor Value: $50"),
        document("D002", "production_batch_sheet", "Batch ID: BATCH-001"),
        document("D003", "production_batch_sheet", "Batch ID: BATCH-002"),
    ]
    current = record(documents)
    plan = JournalPlan(PacketEvidence(current), current)
    source = plan.sources[0]
    links = plan.links(source)
    proposals, valid = plan.decode(source, json.loads(entry("EUR 50,00", ["D002", "BATCH-002", "UNKNOWN"])), links)
    assert valid
    assert proposals[0].citations == ("D001", "D003")
    assert float(proposals[0].amount) == 50.0


def test_explicit_single_invoice_settlement_requires_no_model_call():
    invoice = document("D001", "customer_invoice", "Invoice Number: INV-001\nCustomer: Blue Ltd")
    payment = document("D002", "payment_advice", "Payment For: Customer settlement\nCounterparty: Blue Ltd\nReference: INV-001\nAmount: EUR 17,05")
    current = record([invoice, payment])
    client = ScriptedClient(['{"postings": []}'])
    result = run_indexed_decompose_v2(client, current, "", AgentConfig())
    assert result.steps == 1
    assert result.extraction[1]["mode"] == "deterministic"
    assert result.guarded.submission["entries"] == [{
        "doc_refs": ["D002", "D001"], "debit_account": "Cash",
        "credit_account": "Accounts Receivable", "amount": 17.05,
    }]


def test_unique_pos_batch_creates_one_event_with_tender_and_tax_components():
    sales = document("D001", "sales_summary", "Net Sales: $100\nTax Amount: $10\nCash Sales: $22\nCard Sales: $88\nCOGS Amount: $52")
    batch = document("D002", "pos_batch_report", "Batch ID: POS-001\nBatch Total: $88")
    current = record([sales, batch])
    current.allowed_accounts.extend(["Card Settlement Clearing", "Sales Revenue", "Sales Tax Payable",
                                     "Cost of Goods Sold", "Inventory"])
    plan = JournalPlan(PacketEvidence(current), current)
    assert [doc.doc_id for doc in plan.sources] == ["D001"]
    entries = plan.deterministic(plan.sources[0])
    assert [float(entry.amount) for entry in entries] == [20, 80, 52, 2, 8]
    assert all(entry.citations == ("D001", "D002") for entry in entries)

    current.documents.append(document("D003", "pos_batch_report", "Batch ID: POS-002\nBatch Total: $88"))
    ambiguous = JournalPlan(PacketEvidence(current), current)
    assert [doc.doc_id for doc in ambiguous.sources] == ["D001", "D002", "D003"]
    assert ambiguous.deterministic(ambiguous.sources[0]) == []


def test_full_comparison_requires_identical_validation_ids_and_runtime_settings():
    run = {
        "model": "model", "conditions": ["a"], "wall_seconds": 2,
        "run": {"model": "model", "workers": 2},
        "packets": {"P": {"inconsistent": False, "conditions": {"a": {
            "points": 10, "elapsed_seconds": 3, "agent": {"steps": 1, "usage": {"total_tokens": 50}},
        }}}},
    }
    result = compare_runs(run, run, {"P"})
    assert result["after"]["groups"]["all"]["total_tokens"] == 50
    assert result["after"]["wall_seconds"] == 2
    with pytest.raises(ValueError, match="every validation record"):
        compare_runs(run, run, {"P", "Q"})
    other = deepcopy(run)
    other["run"]["workers"] = 1
    with pytest.raises(ValueError, match="workers"):
        compare_runs(run, other, {"P"})


def test_subscription_advance_uses_matching_bank_evidence_for_cash_debit():
    order = document("D001", "subscription_order_form", "Form Number: SOF-001\nCustomer: Blue Ltd\nContract Value: EUR 110,00")
    invoice = document("D002", "customer_invoice", "Invoice Number: INV-001\nContract Ref: SOF-001\nCustomer: Blue Ltd\nSubtotal: EUR 100,00\nTax Amount: EUR 10,00\nTax Label: VAT\nTotal: EUR 110,00")
    current = record([order, invoice])
    current.allowed_accounts.extend(["Unearned Revenue", "Sales Tax Payable"])
    plan = JournalPlan(PacketEvidence(current), current)
    assert all(entry.debit == "Accounts Receivable" for entry in plan.deterministic(plan.sources[0]))

    bank = document("D003", "bank_statement", "- Date 2025-01-01 | Description Advance collection INV-001 | Amount EUR 110,00")
    current.documents.append(bank)
    plan = JournalPlan(PacketEvidence(current), current)
    assert [doc.doc_id for doc in plan.sources] == ["D002"]
    assert plan.event_controls == {"D002": ("D003",)}
    assert all(entry.debit == "Cash" and entry.citations == ("D002", "D001")
               for entry in plan.deterministic(plan.sources[0]))
