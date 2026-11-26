from types import SimpleNamespace

from finrecon.citations import CitationResolver
from finrecon.evidence import PacketEvidence


def document(doc_id, kind, text):
    return SimpleNamespace(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=text)


def resolver(*documents):
    return CitationResolver(PacketEvidence(SimpleNamespace(documents=documents)))


def posting(debit, credit, amount, *refs):
    return dict(debit_account=debit, credit_account=credit, amount=amount, doc_refs=list(refs))


def test_equipment_invoice_distinguishes_cash_financing_and_bank_context():
    policy = resolver(
        document("D001", "equipment_invoice", "Total: $100\nPaid Cash: $40\nFinanced Amount: $60"),
        document("D002", "bank_statement", ""),
    )
    assert policy.resolve(posting("Equipment", "Cash", 40, "D001", "D002"))[0] == ("D001",)
    assert policy.resolve(posting("Equipment", "Cash", 100, "D001", "D002")) == (("D001", "D002"), None)


def test_work_order_pair_uses_unique_customer_and_amount():
    order = document("D001", "work_order", "Approved Amount: EUR 1.240,50\nCustomer: Blue Ltd")
    invoice = document("D002", "customer_invoice", "Total: EUR 1.240,50\nCustomer: Blue Ltd\nJob Code: JOB-007")
    unrelated = document("D003", "customer_invoice", "Total: EUR 1.240,50\nCustomer: Green Ltd\nJob Code: JOB-008")
    target = posting("Accounts Receivable", "Service Revenue", 1240.5, "D001")
    assert resolver(order, invoice, unrelated).resolve(target)[0] == ("D001", "D002")
    duplicate = document("D004", "customer_invoice", "Total: EUR 1.240,50\nCustomer: Blue Ltd\nJob Code: JOB-009")
    assert resolver(order, invoice, duplicate).resolve(target) == (("D001",), None)


def test_material_issue_uses_item_and_quantity_even_if_posting_was_anchored_to_labor():
    plan = resolver(
        document("D001", "direct_labor_record", "Batch ID: BATCH-001"),
        document("D002", "material_requisition_slip", "Batch ID: BATCH-001\nMaterial: Packing film\nQuantity Issued: 5\nIssue Value: $54"),
        document("D003", "production_batch_sheet", "Batch ID: BATCH-001"),
        document("D004", "supplier_invoice", "- Description Packing film | Quantity 8 | Amount $85"),
        document("D005", "supplier_invoice", "- Description Packing tape | Quantity 8 | Amount $85"),
    )
    target = posting("Work In Process", "Raw Materials Inventory", 54, "D001", "D002", "D003")
    assert plan.resolve(target)[0] == ("D002", "D003", "D004")


def test_context_pruning_leaves_payment_advice_as_evidence_for_settlement():
    plan = resolver(document("D001", "vendor_invoice", "Total: $50"),
                    document("D002", "payment_advice", "Amount: $50"),
                    document("D003", "vendor_statement", "Closing Balance: $50"))
    assert plan.resolve(posting("Rent Expense", "Accounts Payable", 50, "D001", "D002", "D003"))[0] == ("D001",)
    target = posting("Accounts Payable", "Cash", 50, "D001", "D002")
    assert plan.resolve(target) == (("D001", "D002"), None)
