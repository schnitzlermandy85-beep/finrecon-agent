from types import SimpleNamespace as Ns

import pytest

from finrecon.agents import AgentConfig, run_indexed_decompose_ranked_omissions, run_indexed_decompose_settlement_proof
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence
from finrecon.invariants import reconcile_with_allocation
from finrecon.journal import JournalPlan
from finrecon.settlement_proof import plan_settlements


def document(doc_id, kind, ocr):
    return Ns(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=ocr)


def fixture(*, amount=5, open_balance=10, combined=False, allocations=(6, 4)):
    key = "Combined customer settlement PAY-001" if combined else "Customer settlement INV-001"
    direction = "Combined settlement against several invoices" if combined else "Customer settlement"
    reference = "Multiple invoice allocation" if combined else "INV-001"
    details = ""
    if combined:
        details = "\nAllocation Details\nAllocations:" + "".join(
            f"\n- Reference INV-00{i} | Allocated Amount ${value:.2f} | Status Partial"
            for i, value in enumerate(allocations, 1)
        )
    docs = [
        document("D001", "payment_advice", f"Payment Details\nAdvice Number: PAY-001\nCounterparty: North Ltd\n"
                 f"Amount: ${amount:.2f}\nReference: {reference}\nPayment For: {direction}{details}"),
        document("D002", "customer_invoice", f"Invoice Number: INV-001\nCustomer: North Ltd\n"
                 f"Currency: USD\nTotal: $100.00\nOpen Balance: ${open_balance:.2f}"),
        document("D003", "bank_statement", "Statement Currency: USD\n"
                 f"- Date 2025-01-12 | Description {key} | Amount ${amount:.2f} | Running Balance $100.00"),
    ]
    if combined:
        docs.append(document("D004", "customer_invoice", "Invoice Number: INV-002\nCustomer: North Ltd\nTotal: $100.00"))
    return Ns(documents=docs, metadata={"functional_currency_code": "USD"},
              allowed_accounts=["Cash", "Accounts Receivable"], period_start="2025-01-01", period_end="2025-01-31")


def plans(record):
    packet = PacketEvidence(record)
    findings, checks = reconcile_with_allocation(packet)
    return packet, findings, plan_settlements(record, packet, checks)


@pytest.mark.parametrize("changed", [{"amount": 500}, {"doc_refs": ["D001", "D999"]}])
def test_decoder_rejects_unproven_amount_and_unknown_citations(changed):
    record = fixture()
    packet, _, settlement = plans(record)
    source, invoice, bank = packet.documents
    verifier = JournalPlan(packet, record, settlement.verified)
    correct = settlement.verified["D001"].entries()[0]
    assert verifier.decode(source, {"postings": [correct]}, [invoice, bank])[1]
    assert verifier.decode(source, {"postings": [{**correct, **changed}]}, [invoice, bank]) == ([], False)
    assert verifier.decode(source, {"postings": []}, [invoice, bank]) == ([], False)


def test_partial_payment_uses_bank_amount_and_open_balance_with_located_proof():
    _, findings, settlement = plans(fixture())
    assert not findings and not settlement.held
    proof = settlement.verified["D001"]
    assert proof.entries()[0]["amount"] == 5
    assert proof.allocations[0].invoice_limit.amount == "10.00"
    assert proof.bank.source.start_line == 2 and "Customer settlement INV-001" in proof.bank.source.text
    assert proof.advice_total.source.start_line == 4


def test_combined_payment_produces_separate_allocations_and_is_idempotent():
    _, findings, settlement = plans(fixture(amount=10, combined=True))
    assert not findings and not settlement.held
    proof = settlement.verified["D001"]
    expected = proof.entries()
    assert [(p["doc_refs"], p["amount"]) for p in expected] == [(["D001", "D002"], 6), (["D001", "D004"], 4)]
    assert settlement.merge([]) == expected
    assert settlement.merge(settlement.merge(expected + expected)) == expected


def test_excess_allocation_blocks_agent_before_model():
    record = fixture(amount=10, combined=True, allocations=(6, 4.2))
    client = ScriptedClient([])
    result = run_indexed_decompose_settlement_proof(client, record, "", AgentConfig())
    assert result.guarded.submission["has_inconsistency"]
    assert result.guarded.submission["entries"] == []
    assert not client.calls
    assert result.audit["payment_allocation"][0]["difference"] == "0.20"


def test_invoice_limit_and_ambiguous_bank_match_hold_the_allocation():
    _, _, settlement = plans(fixture(open_balance=4))
    assert not settlement.verified and "D001" in settlement.held
    record = fixture()
    record.documents[-1].ocr_text += "\n" + record.documents[-1].ocr_text.splitlines()[-1]
    _, _, settlement = plans(record)
    assert not settlement.verified and "D001" in settlement.held


def test_verified_receipt_reaches_final_journal_once():
    record = fixture()
    agent = ScriptedClient(['{"postings":[]}'])
    result = run_indexed_decompose_settlement_proof(agent, record, "", AgentConfig())
    assert len(agent.calls) == 1
    assert result.audit["settlement_proof"]["verified"]["D001"]["bank"]["source"]["document"] == "D003"
    assert result.guarded.submission["entries"] == [
        {"debit_account": "Cash", "credit_account": "Accounts Receivable", "amount": 5, "doc_refs": ["D001", "D002"]}
    ]


def test_rent_roll_collection_is_outside_invoice_proof_scope():
    record = fixture()
    record.documents[0].ocr_text = record.documents[0].ocr_text.replace("INV-001", "ROLL-001")
    record.documents[1] = document("D002", "rent_roll", "Roll Number: ROLL-001\nTotal Rent: $5.00")
    _, _, settlement = plans(record)
    assert not settlement.held and not settlement.verified


@pytest.mark.parametrize("open_balance, expected", [(10, [5]), (4, [])])
def test_final_release_checks_invoice_only_cash_proposal_even_when_advice_was_held(open_balance, expected):
    model = ScriptedClient([
        '{"postings":[{"debit_account":"Cash","credit_account":"Accounts Receivable","amount":500,"doc_refs":["D002"]}]}'
    ])
    result = run_indexed_decompose_ranked_omissions(model, fixture(open_balance=open_balance), "", AgentConfig())
    assert [entry["amount"] for entry in result.guarded.submission["entries"]] == expected
    audit = result.audit["settlement_proof"]
    assert ("D001" in audit["held"]) == (not expected)
    assert [r["entry"]["amount"] for r in audit["release_rejections"]] == [500]


def test_missing_functional_currency_does_not_bypass_final_release():
    record = fixture()
    record.metadata.clear()
    _, _, settlement = plans(record)
    row = {"debit_account": "Cash", "credit_account": "Accounts Receivable", "amount": 500, "doc_refs": ["D002"]}
    assert settlement.held == {"D001": "functional_currency_unverified"}
    assert not settlement.merge([row])
