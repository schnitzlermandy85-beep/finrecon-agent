import json
from decimal import Decimal
from types import SimpleNamespace as Ns

from finrecon.audit import apply_reviews, omission_queue_trace, plan_omissions, review_journal, review_omissions, review_receivables
from finrecon.audit_evidence import PostingEvidence, enumerate_postings
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence


def goods(first, second, ref):
    return [Ns(doc_id=first, doc_type="goods_receipt_note", title="Receipt",
               ocr_text=f"Supplier: Blue Ltd\nGRN Number: GRN-{ref}\n- Sku ABC | Quantity 4 | Unit Cost $25"),
            Ns(doc_id=second, doc_type="supplier_invoice", title="Invoice",
               ocr_text=f"Supplier: Blue Ltd\nGoods Receipt Ref: GRN-{ref}\nTotal: $100")]


def record(*documents):
    return Ns(documents=documents, allowed_accounts=["Inventory", "Accounts Payable"], metadata={})


def posting(*refs):
    return {"doc_refs": list(refs), "debit_account": "Inventory", "credit_account": "Accounts Payable", "amount": 100}


def approve(*rows):
    return json.dumps({"approved": [dict(id=key, evidence=refs) for key, refs in rows]})


def test_omission_reads_raw_documents_and_recovers_a_wholly_unposted_event():
    client = ScriptedClient([approve(("C1", ["D001", "D002"]), ("C2", ["D003", "D004"]))])
    packet = record(*goods("D001", "D002", "001"), *goods("D003", "D004", "002"))
    frozen_entries = [dict(posting("D001", "D002"), private_replay_marker="must not be shown")]
    reviews = review_journal(client, packet, frozen_entries)
    prompt = client.calls[0]["messages"][0]["content"]
    assert "must not be shown" not in prompt and '"review_rows"' not in prompt
    assert "GRN-002" in prompt and '"ocr"' in prompt
    entries, edits = apply_reviews(frozen_entries, reviews, ("omission",))
    assert entries == [frozen_entries[0], posting("D003", "D004")]
    assert [edit["kind"] for edit in edits] == ["add"]


def test_duplicate_review_removes_one_copy_and_preserves_same_amount_other_event():
    packet = record(*goods("D001", "D002", "001"), *goods("D003", "D004", "002"))
    client = ScriptedClient([approve(("C1", ["D001", "D002"]))])
    original = [posting("D001"), posting("D001", "D002"), posting("D003", "D004")]
    reviews = review_journal(client, packet, original)
    revised, edits = apply_reviews(original, reviews, ("duplicate",))
    assert revised == original[1:]
    assert reviews["omission"].calls == 0
    assert [(e["kind"], e["index"], e["keep"]) for e in edits] == [("remove", 0, 1)]


def test_unoffered_actions_and_wrong_citations_are_rejected():
    packet = record(*goods("D001", "D002", "001"))
    client = ScriptedClient([approve(("C1", ["D001"]), ("C77", ["D001", "D002"]))])
    reviews = review_journal(client, packet, [])
    assert reviews["omission"].rejected == 2
    assert apply_reviews([], reviews, ("omission",)) == ([], [])


def test_reviewer_does_not_add_an_existing_action_with_a_conflicting_amount():
    packet = record(*goods("D001", "D002", "001"))
    client = ScriptedClient([])
    original = [dict(posting("D001", "D002"), amount=95)]
    reviews = review_journal(client, packet, original)
    assert not client.calls
    assert apply_reviews(original, reviews, ("omission", "duplicate")) == (original, [])


def test_explicit_month_end_expense_memo_can_be_recovered_without_existing_entries():
    doc = Ns(doc_id="D001", doc_type="service_period_memo", title="Accrual memo",
             ocr_text="Subject: Month-end expense accrual\nRecognized Amount: EUR 1.574,66\n"
                      "Narrative: Accrue unpaid utilities expense incurred before period end.")
    packet = Ns(documents=[doc], allowed_accounts=["Accrued Expenses", "Utilities Expense"], metadata={})
    client = ScriptedClient([approve(("C1", ["D001"]))])
    reviews = review_journal(client, packet, [])
    entries, edits = apply_reviews([], reviews, ("omission",))
    assert entries == [{"amount": 1574.66, "doc_refs": ["D001"], "debit_account": "Utilities Expense",
                        "credit_account": "Accrued Expenses"}]
    assert edits[0]["action"] == "unpaid_period_expense"


def test_loan_review_requires_visible_consistent_principal_rollforward():
    doc = Ns(doc_id="D001", doc_type="loan_statement", title="Loan",
             ocr_text="Loan Number: LOAN-001\nOpening Principal: $500\nDraw Amount: $200\n"
                      "Principal Paid: $0\nInterest Paid: $0\nEnding Principal: $700")
    packet = Ns(documents=[doc], allowed_accounts=["Cash", "Loans Payable"], metadata={})
    assert [proof.action for proof in enumerate_postings(packet, PacketEvidence(packet))] == ["loan_draw"]
    doc.ocr_text = doc.ocr_text.replace("$700", "$699")
    assert enumerate_postings(packet, PacketEvidence(packet)) == []


def receivables(*, second_movement=False):
    def document(doc_id, kind, text):
        return Ns(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=text)

    rows = "".join(f"\n- Date 2025-01-2{date} | Description Customer settlement INV-{ref} | Amount $600"
                   for ref, date in (("1", 0), ("2", 1), *([("1", 2)] if second_movement else [])))
    docs = [document("D007", "bank_statement", "Statement Currency: USD\n" + rows)]
    for ref, ids in (("1", ("D001", "D002", "D003")), ("2", ("D004", "D005", "D006"))):
        order, invoice, advice = ids
        docs.extend([
            document(order, "work_order", f"Work Order Number: WO-{ref}\nCustomer: North Ltd\nApproved Amount: $600"),
            document(invoice, "customer_invoice", f"Invoice Number: INV-{ref}\nJob Code: JOB-{ref}\n"
                     "Customer: North Ltd\nCurrency: USD\nTotal: $600"),
            document(advice, "payment_advice", f"Advice Number: PAY-{ref}\nReference: INV-{ref}\n"
                     "Counterparty: North Ltd\nPayment For: Customer settlement\nAmount: $600"),
        ])
    return Ns(documents=docs, allowed_accounts=["Accounts Receivable", "Service Revenue", "Cash"],
              metadata={"functional_currency_code": "USD"})


def receivable_posting(debit, credit, *refs):
    return dict(doc_refs=list(refs), debit_account=debit, credit_account=credit, amount=600)


def test_receivables_preserve_distinct_equal_amount_jobs_and_legitimate_collection():
    packet = receivables()
    original = [
        receivable_posting("Accounts Receivable", "Service Revenue", "D001", "D002"),
        receivable_posting("Accounts Receivable", "Service Revenue", "D001"),
        receivable_posting("Cash", "Accounts Receivable", "D003", "D002"),
        receivable_posting("Cash", "Accounts Receivable", "D002", "D007"),
        receivable_posting("Accounts Receivable", "Service Revenue", "D004", "D005"),
        receivable_posting("Cash", "Accounts Receivable", "D006", "D005"),
        receivable_posting("Cash", "Accounts Receivable", "D007"),
    ]
    client = ScriptedClient([])
    reviews = review_receivables(client, packet, PacketEvidence(packet), original, "rules")
    revised, edits = apply_reviews(original, reviews, tuple(reviews))
    assert revised == [original[i] for i in (0, 2, 4, 5, 6)]
    assert [edit["index"] for edit in edits] == [1, 3]
    assert not client.calls


def test_repeated_bank_lines_block_collection_deletion():
    packet = receivables(second_movement=True)
    original = [receivable_posting("Cash", "Accounts Receivable", "D003", "D002"),
                receivable_posting("Cash", "Accounts Receivable", "D002", "D007")]
    reviews = review_receivables(ScriptedClient([]), packet, PacketEvidence(packet), original, "model")
    assert apply_reviews(original, reviews, tuple(reviews)) == (original, [])


def test_model_reviews_wrong_stage_candidates_and_gets_specific_bank_row():
    packet = receivables()
    original = [receivable_posting("Cash", "Accounts Receivable", "D003", "D002"),
                receivable_posting("Cash", "Service Revenue", "D002", "D007"),
                receivable_posting("Accounts Receivable", "Service Revenue", "D001", "D002")]
    client = ScriptedClient([approve(("C1", ["D002", "D003", "D007"]))])
    reviews = review_receivables(client, packet, PacketEvidence(packet), original, "model")
    revised, edits = apply_reviews(original, reviews, tuple(reviews))
    assert revised == [original[0], original[2]]
    assert edits[0]["index"] == 1 and "receivable_rule" not in reviews
    assert "matched_bank_row" in client.calls[0]["messages"][0]["content"]


def omission_proof(owner, amount, *support):
    return PostingEvidence("test_action", owner, (owner, *support), "Inventory", "Accounts Payable",
                           Decimal(amount), "Visible posting evidence")


def test_ranked_omission_routing_reaches_uncited_tail_without_expanding_budget():
    known = [omission_proof(f"D00{i}", 100) for i in range(1, 7)]
    single = omission_proof("D007", 200)
    strong = omission_proof("D008", 50, "D009")
    partly_cited = omission_proof("D001", 500)
    original = [proof.to_entry() for proof in known]
    original[0]["debit_account"] = "Other Asset"
    original[0]["credit_account"] = "Other Liability"
    original[0]["amount"] = 101
    original.append(dict(original[0], amount=100))
    proofs = [*known, single, partly_cited, strong]
    assert not plan_omissions(proofs, original).selected
    queue = plan_omissions(proofs, original, ranked=True, limit=2)
    assert queue.selected == (strong, single)
    assert queue.conflicts == (known[0],)
    assert partly_cited in queue.eligible


def test_ranked_audit_remains_blind_to_journal_and_reports_pending_reasons():
    proof_a, proof_b = omission_proof("D001", 100), omission_proof("D002", 200)
    documents = [Ns(doc_id=key, doc_type="memo", title="Memo", ocr_text="Amounts")
                 for key in ("D001", "D002")]
    packet = PacketEvidence(record(*documents))
    client = ScriptedClient([approve(("C2", ["D001"]))])
    initial = [{"doc_refs": ["D003"], "debit_account": "Other", "credit_account": "Other2",
                "amount": 300, "private_marker": "Never send this journal row"}]
    result = review_omissions(client, [proof_a, proof_b], packet, initial, ranked=True)
    _, edits = apply_reviews(initial, {"omission": result}, ("omission",))
    assert edits[0]["entry"] == proof_a.to_entry()
    pending = omission_queue_trace(result, edits)["pending"]
    assert [(row["reason"], row["entry"]) for row in pending] == [("model_not_confirmed", proof_b.to_entry())]
    assert "Never send" not in client.calls[0]["messages"][0]["content"]


def test_omission_reply_accepts_redundant_closer_but_still_requires_proven_references():
    doc = Ns(doc_id="D001", doc_type="memo", title="Memo", ocr_text="Amounts")
    packet = PacketEvidence(record(doc))
    proof = omission_proof("D001", 100)
    correct = approve(("C1", ["D001"]))
    wrong_refs = approve(("C1", ["D999"]))
    for text, accepted in ((correct + "}", 1), (wrong_refs + "}", 0), (correct + correct, 0)):
        review = review_omissions(ScriptedClient([text]), [proof], packet, [], ranked=True)
        assert len(review.approved) == accepted
