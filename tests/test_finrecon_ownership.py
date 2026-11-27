import json
from types import SimpleNamespace

from finrecon.agents import AgentConfig, run_indexed_decompose_ownership
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence
from finrecon.ownership import WorkOrderOwnership


def job(order, invoice, customer, number):
    return [
        SimpleNamespace(doc_id=order, doc_type="work_order", title="Work order",
                        ocr_text=f"Work Order Number: WO-{number}\nCustomer: {customer}\nApproved Amount: $600"),
        SimpleNamespace(doc_id=invoice, doc_type="customer_invoice", title="Invoice",
                        ocr_text=f"Customer: {customer}\nJob Code: JOB-{number}\nTotal: $600"),
    ]


def posting(source, credit="Service Revenue", amount=600):
    return dict(doc_refs=[source], debit_account="Accounts Receivable", credit_account=credit, amount=amount)


def ownership(documents):
    return WorkOrderOwnership(PacketEvidence(SimpleNamespace(documents=documents)))


def test_equal_amount_for_two_proven_events_keeps_both_invoice_postings():
    quotes = job("D001", "D002", "North Ltd", "001") + job("D003", "D004", "North Ltd", "002")
    p = [posting(id_) for id_ in ("D001", "D002", "D003", "D004")]
    kept, changes = ownership(quotes).assign(p, [e["doc_refs"][0] for e in p])
    assert kept == [p[1], p[3]]
    assert [row["event_documents"] for row in changes] == [("D001", "D002"), ("D003", "D004")]


def test_same_customer_and_equal_amount_without_unique_pair_is_ambiguous():
    quotes = job("D001", "D002", "North Ltd", "001") + job("D003", "D004", "North Ltd", "001")
    p = [posting(id_) for id_ in ("D001", "D002", "D003", "D004")]
    assert ownership(quotes).assign(p, [e["doc_refs"][0] for e in p]) == (p, [])


def test_same_customer_and_amount_with_conflicting_job_codes_are_distinct():
    order = job("D001", "D002", "North Ltd", "001")[0]
    invoice = job("D001", "D002", "North Ltd", "002")[1]
    p = [posting("D001"), posting("D002")]
    assert ownership([order, invoice]).assign(p, ["D001", "D002"]) == (p, [])


def test_work_order_remains_a_fallback_without_an_equivalent_invoice_proposal():
    p = [posting("D001"), posting("D002", amount=500), posting("D002", "Sales Tax Payable")]
    assert ownership(job("D001", "D002", "North Ltd", "001")).assign(p, ["D001", "D002", "D002"]) == (p, [])


def test_live_planner_retains_invoice_owner_and_both_evidence_documents():
    record = SimpleNamespace(documents=job("D001", "D002", "North Ltd", "001"),
                             period_start="2025-01-01", period_end="2025-01-31", metadata={},
                             allowed_accounts=["Accounts Receivable", "Service Revenue"])
    client = ScriptedClient([json.dumps({"postings": [posting(doc)]}) for doc in ("D001", "D002")])
    result = run_indexed_decompose_ownership(client, record, "", AgentConfig())
    assert result.steps == 2
    assert result.guarded.submission["entries"] == [dict(posting("D002"), doc_refs=["D001", "D002"])]
    assert result.ownership_changes == [dict(event_documents=("D001", "D002"), owner="D002", kept_index=1, dropped_index=0)]
