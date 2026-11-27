from types import SimpleNamespace as Ns

from finrecon.audit import apply_reviews, review_event_ownership
from finrecon.evidence import PacketEvidence


def document(doc_id, kind, text):
    return Ns(doc_id=doc_id, doc_type=kind, title=kind, ocr_text=text)


def posting(accounts, amount, *refs):
    return dict(debit_account=accounts[0], credit_account=accounts[1], amount=amount, doc_refs=list(refs))


def review(docs, entries):
    accounts = {e[k] for e in entries for k in ("debit_account", "credit_account")}
    record = Ns(documents=docs, allowed_accounts=accounts, metadata={})
    reviews = {"event_ownership": review_event_ownership(record, PacketEvidence(record), entries)}
    return apply_reviews(entries, reviews, tuple(reviews))


def test_adjustment_owns_its_count_not_an_unrelated_equal_amount():
    docs = [
        document("D1", "stock_count_sheet", "Sheet ID: COUNT-0001\n- SKU A | System Qty 10 | Counted Qty 8 | Unit Cost 5"),
        document("D2", "inventory_adjustment_note", "Note ID: ADJ-0001\nReference Sheet: COUNT-0001\n"
                 "Reason: Shrinkage found during physical count\nAmount: 10"),
        document("D3", "stock_count_sheet", "Sheet ID: COUNT-0002\n- SKU B | System Qty 10 | Counted Qty 8 | Unit Cost 5"),
    ]
    accounts = ("Inventory Shrinkage Expense", "Inventory")
    entries = [posting(accounts, 9, "D1"), posting(accounts, 10, "D2"), posting(accounts, 10, "D3")]
    revised, edits = review(docs, entries)
    assert revised == entries[1:]
    assert [e["reason"] for e in edits] == ["alternate_amount"]
    assert review(docs, [entries[0], entries[2]]) == ([entries[0], entries[2]], [])
    docs[1].ocr_text = docs[1].ocr_text.replace("Amount: 10", "Amount: 11")
    assert review(docs, entries) == (entries, [])


def test_shipment_invoice_duplicate_preserves_cost_and_settlement_actions():
    docs = [
        document("D1", "delivery_note", "Shipment Ref: SHP-001\nCustomer: North Ltd\nBilled Amount: 110"),
        document("D2", "customer_invoice", "Invoice Number: INV-001\nShipment Ref: SHP-001\nCustomer: North Ltd\n"
                 "Subtotal: 100\nTax Amount: 10\nTotal: 110"),
    ]
    accounts = ("Accounts Receivable", "Sales Revenue")
    entries = [posting(accounts, 100, "D2"), posting(accounts, 100, "D1", "D2"),
               posting(("Cost of Goods Sold", "Inventory"), 100, "D1", "D2"),
               posting(("Cash", "Accounts Receivable"), 100, "D2")]
    revised, edits = review(docs, entries)
    assert revised == entries[1:]
    assert [e["reason"] for e in edits] == ["duplicate"]


def test_reconciled_rollforward_owns_adjustment_without_a_separate_note():
    docs = [
        document("D1", "stock_count_sheet", "Sheet ID: COUNT-0001\n- SKU A | System Qty 10 | Counted Qty 8 | Unit Cost 5"),
        document("D2", "inventory_rollforward", "Rollforward ID: INVROLL-0001\nWrite Down: 10"),
    ]
    accounts = ("Inventory Shrinkage Expense", "Inventory")
    entries = [posting(accounts, 9, "D1"), posting(accounts, 10, "D2")]
    revised, edits = review(docs, entries)
    assert revised == entries[1:]
    assert edits[0]["reason"] == "alternate_amount"
    docs[1].ocr_text = docs[1].ocr_text.replace("INVROLL-0001", "INVROLL-0002")
    assert review(docs, entries) == (entries, [])


def test_receipt_gross_duplicate_preserves_tax_and_multiple_invoice_case():
    docs = [
        document("D1", "goods_receipt_note", "GRN Number: GRN-001\nSupplier: North Ltd\n"
                 "- SKU A | Quantity 2 | Unit Cost 50"),
        document("D2", "supplier_invoice", "Invoice Number: BILL-001\nGoods Receipt Ref: GRN-001\n"
                 "Supplier: North Ltd\nSubtotal: 100\nTax Amount: 10\nTotal: 110"),
    ]
    accounts = ("Inventory", "Accounts Payable")
    entries = [posting(accounts, 110, "D1"), posting(accounts, 100, "D1", "D2"),
               posting(("Input Tax Receivable", "Accounts Payable"), 10, "D1", "D2"),
               posting(("Accounts Payable", "Cash"), 110, "D2")]
    revised, edits = review(docs, entries)
    assert revised == entries[1:]
    assert [e["reason"] for e in edits] == ["gross_tax_stage"]
    docs.append(document("D3", "supplier_invoice", docs[1].ocr_text.replace("BILL-001", "BILL-002")))
    assert review(docs, entries) == (entries, [])


def test_reissued_billing_uses_explicit_withdrawal_and_preserves_valid_replacement():
    docs = [
        document("D1", "customer_invoice", "Invoice Number: INV-001\nCustomer: North Ltd\nContract Ref: CT-001\nTotal: 100"),
        document("D2", "cancellation_note", "Withdrawn Reference: INV-001\nReplacement Reference: INV-002"),
        document("D3", "customer_invoice", "Invoice Number: INV-002\nCustomer: North Ltd\nContract Ref: CT-001\nTotal: 95"),
    ]
    accounts = ("Accounts Receivable", "Sales Revenue")
    entries = [posting(accounts, 100, "D1"), posting(accounts, 95, "D3"), posting(accounts, 95, "D1", "D3")]
    revised, edits = review(docs, entries)
    assert revised == entries[2:]
    assert [e["reason"] for e in edits] == ["superseded_stage", "duplicate"]
    assert review(docs, entries[:2]) == (entries[:2], [])
