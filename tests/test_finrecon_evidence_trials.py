import json
from types import SimpleNamespace as Ns

from finrecon.agents import AgentConfig, run_indexed_decompose_posting_evidence
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence
from finrecon.evidence_trials import manufacturing_change, manufacturing_proofs, purchase_change, purchase_proofs


def doc(doc_id, kind, value):
    return Ns(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=value)


def context(*documents):
    record = Ns(documents=documents, metadata={"functional_currency_code": "USD"},
                allowed_accounts=["Repairs Expense", "Accounts Payable", "Work In Process", "Accrued Expenses"])
    return record, PacketEvidence(record)


def test_purchase_receives_explicit_expense_and_keeps_other_same_amount_invoice():
    invoice = ("Invoice Number: BILL-001\nSupplier: North Ltd\nCurrency: USD\nExpense Category: Repairs Expense\n"
               "Total: $100.00\n- Description Service | Amount $40.00\n- Description Parts | Amount $60.00")
    record, packet = context(doc("D1", "supplier_invoice", invoice),
                             doc("D2", "vendor_invoice", invoice.replace("BILL-001", "BILL-002")
                                 .replace("Supplier:", "Vendor:").replace("Expense Category:", "Expense Label:")),
                             doc("D3", "supplier_invoice", invoice.replace("BILL-001", "BILL-003")
                                 + "\nGoods Receipt Ref: GRN-003"))
    first, second = list(purchase_proofs(record, packet))
    old = [dict(first.to_entry(), debit_account="Work In Process"), second.to_entry()]
    correction = purchase_change(first, old)
    assert correction.apply(old) == [first.to_entry(), second.to_entry()]
    assert purchase_change(second, old) is None


def test_batch_requires_primary_and_exact_survivor_and_keeps_equal_other_action():
    r, packet = context(
        doc("D1", "production_batch_sheet", "Batch ID: BATCH-001\nProduct: Kit"),
        doc("D2", "overhead_accrual_memo", "Batch ID: BATCH-001\nProduct: Kit\n"
            "Accrued Overhead: $100.00\nOverhead Value: $100.00"),
        doc("D3", "material_requisition_slip", "Batch ID: BATCH-001"),
        doc("D4", "material_requisition_slip", "Batch ID: BATCH-002"),
    )
    action, = manufacturing_proofs(r, packet)
    main = action.proof.to_entry()
    linked_copy = dict(main, doc_refs=["D3", "D2", "D1"])
    independent = dict(main, doc_refs=["D4", "D2", "D1"])
    ambiguous = dict(main, doc_refs=["D3", "D1"])
    entries = [linked_copy, main, independent, ambiguous]
    assert manufacturing_change(action, entries).apply(entries) == [main, independent, ambiguous]
    assert manufacturing_change(action, [linked_copy, independent]) is None


def test_batch_rule_releases_only_primary_posting_at_journal_entrypoint():
    record, _ = context(
        doc("D1", "production_batch_sheet", "Batch ID: BATCH-001\nProduct: Kit"),
        doc("D2", "overhead_accrual_memo", "Batch ID: BATCH-001\nProduct: Kit\n"
            "Accrued Overhead: $100.00\nOverhead Value: $100.00"),
        doc("D3", "material_requisition_slip", "Batch ID: BATCH-001"),
    )
    record.period_start, record.period_end = "2026-01-01", "2026-01-31"
    row = {"debit_account": "Work In Process", "credit_account": "Accrued Expenses", "amount": 100,
           "doc_refs": ["D2", "D1"]}
    reply = json.dumps({"postings": [row]})
    result = run_indexed_decompose_posting_evidence(ScriptedClient([reply, reply]), record, "", AgentConfig())
    assert result.guarded.submission["entries"] == [row]
    assert result.audit["manufacturing_release"][0]["entry"]["doc_refs"] == ["D3", "D2", "D1"]
