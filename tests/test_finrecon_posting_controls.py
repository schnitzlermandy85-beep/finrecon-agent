from types import SimpleNamespace as Ns

from finrecon.agents import AgentConfig, run_indexed_decompose_posting_controls
from finrecon.clients import ScriptedClient
from finrecon.evidence import PacketEvidence
from finrecon.posting_controls import card_settlement, release_posting_controls


def doc(key, kind, text):
    return Ns(doc_id=key, doc_type=kind, ocr_text=text, title=kind)


def record(*docs, accounts=()):
    return Ns(documents=docs, metadata={"functional_currency_code": "USD"}, allowed_accounts=accounts)


def card_packet(two_batches=False):
    batch_text = "Batch ID: BATCH-001\nBatch Total: $100.00\nFee Amount: $3.00\nExpected Deposit: $97.00"
    documents = [doc("D1", "card_settlement_report", "Settlement ID: SET-001\nGross Amount: $100.00\n"
                     "Fees: $3.00\nNet Deposit: $97.00"), doc("D2", "pos_batch_report", batch_text)]
    if two_batches:
        documents.append(doc("D3", "pos_batch_report", batch_text.replace("BATCH-001", "BATCH-002")))
    r = record(*documents, accounts=("Cash", "Card Settlement Clearing", "Maintenance Expense"))
    return r, PacketEvidence(r)


def test_card_control_corrects_reverse_and_keeps_distinct_equal_cash_row():
    r, packet = card_packet()
    wrong = {"doc_refs": ["D1"], "debit_account": "Card Settlement Clearing", "credit_account": "Cash", "amount": 97}
    distinct = {**wrong, "doc_refs": ["D9"]}
    rows, changes = release_posting_controls(r, packet, [wrong, distinct], ("card_settlement",))
    assert len(changes) == 1
    assert [(e["debit_account"], e["credit_account"], e["amount"], e["doc_refs"]) for e in rows[:2]] == [
        ("Cash", "Card Settlement Clearing", 97, ["D1", "D2"]),
        ("Maintenance Expense", "Card Settlement Clearing", 3, ["D1", "D2"]),
    ]
    assert rows[2] == distinct
    assert release_posting_controls(r, packet, rows, ("card_settlement",)) == (rows, [])


def test_card_control_abstains_when_equal_totals_could_be_different_events():
    record_, packet = card_packet(two_batches=True)
    assert list(card_settlement(record_, packet)) == []


def test_taxable_payable_selects_net_and_emits_explicit_split_tax():
    text = ("Invoice Number: BILL-001\nSupplier: North Ltd\nCurrency: USD\nExpense Category: Repairs Expense\n"
            "Subtotal: $100.00\nTax Amount: $10.00\nTax Label: India GST\nCGST Amount: $5.00\n"
            "SGST Amount: $5.00\nTotal: $110.00\n- Description Repairs | Amount $100.00")
    r = record(doc("D1", "supplier_invoice", text), accounts=("Repairs Expense", "Accounts Payable",
               "Input CGST Receivable", "Input SGST Receivable"))
    old = {"doc_refs": ["D1"], "debit_account": "Repairs Expense", "credit_account": "Accounts Payable", "amount": 110}
    other = {**old, "doc_refs": ["D2"]}
    wrong_tax = {**old, "debit_account": "Sales Tax Payable", "amount": 10}
    revised, _ = release_posting_controls(r, PacketEvidence(r), [old, wrong_tax, other], ("taxable_payable",))
    assert [(x["debit_account"], x["amount"]) for x in revised[:3]] == [
        ("Repairs Expense", 100), ("Input CGST Receivable", 5), ("Input SGST Receivable", 5)]
    assert revised[-1] == other
    r.documents[0].ocr_text = text.replace("Total: $110.00", "Total: $112.00")
    assert release_posting_controls(r, PacketEvidence(r), [old], ("taxable_payable",)) == ([old], [])


def test_patient_billing_uses_total_and_preserves_separate_collection():
    r = record(doc("D1", "patient_invoice", "Invoice Number: PT-001\nPatient: Kim\n"
                   "Gross Charge: $100.00\nPatient Due: $35.00\nInsurer Due: $65.00"),
               accounts=("Accounts Receivable", "Service Revenue", "Cash"))
    row = {"doc_refs": ["D1"], "debit_account": "Accounts Receivable", "credit_account": "Service Revenue", "amount": 65}
    collection = {"doc_refs": ["D2", "D1"], "debit_account": "Cash", "credit_account": "Accounts Receivable", "amount": 35}
    revised, _ = release_posting_controls(r, PacketEvidence(r), [row, collection], ("patient_billing",))
    assert revised == [dict(row, amount=100), collection]


def test_loan_control_splits_payment_and_refuses_unbalanced_statement():
    text = ("Loan Number: LOAN-001\nOpening Principal: $100.00\nDraw Amount: $20.00\n"
            "Principal Paid: $50.00\nInterest Paid: $5.00\nEnding Principal: $70.00")
    r = record(doc("D1", "loan_statement", text), accounts=("Loans Payable", "Interest Expense", "Cash"))
    row = {"doc_refs": ["D1"], "debit_account": "Loans Payable", "credit_account": "Cash", "amount": 55}
    draw = {"doc_refs": ["D1"], "debit_account": "Cash", "credit_account": "Loans Payable", "amount": 20}
    revised, _ = release_posting_controls(r, PacketEvidence(r), [row, draw], ("loan_repayment",))
    assert revised == [dict(row, amount=50), dict(row, debit_account="Interest Expense", amount=5), draw]
    r.documents[0].ocr_text = text.replace("Ending Principal: $70.00", "Ending Principal: $72.00")
    assert release_posting_controls(r, PacketEvidence(r), [row, draw], ("loan_repayment",)) == ([row, draw], [])


def test_deposit_receipt_needs_positive_identified_bank_movement():
    notice = doc("D1", "security_deposit_notice", "Notice Number: DEP-001\nTenant: Kim\nAmount: $100.00")
    bank = doc("D2", "bank_statement", "Statement Currency: USD\n"
               "- Date 2025-01-12 | Description Security deposit DEP-001 | Amount $100.00")
    r = record(notice, bank, accounts=("Cash", "Security Deposits Payable"))
    candidate = {"doc_refs": ["D1"], "debit_account": "Security Deposits Payable", "credit_account": "Cash", "amount": 100}
    other = {**candidate, "doc_refs": ["D4"]}
    rows, _ = release_posting_controls(r, PacketEvidence(r), [candidate, other], ("deposit_receipt",))
    assert rows == [dict(candidate, debit_account="Cash", credit_account="Security Deposits Payable"), other]
    bank.ocr_text = bank.ocr_text.replace("Amount $100.00", "Amount $-100.00")
    assert release_posting_controls(r, PacketEvidence(r), [candidate], ("deposit_receipt",)) == ([candidate], [])


def test_financing_preserves_cash_leg_and_abstains_if_asset_class_is_ambiguous():
    r = record(doc("D1", "equipment_invoice", "Invoice Number: ASSET-001\nAsset Tag: TAG-001\n"
                   "Note Reference: NOTE-001\nFinancing Instrument: Promissory note\n"
                   "Paid Cash: $50.00\nFinanced Amount: $50.00\nTotal: $100.00"),
               accounts=("Equipment", "Cash", "Notes Payable"))
    cash = {"doc_refs": ["D1"], "debit_account": "Equipment", "credit_account": "Cash", "amount": 50}
    swapped = {**cash, "debit_account": "Notes Payable", "credit_account": "Equipment"}
    rows, _ = release_posting_controls(r, PacketEvidence(r), [cash, swapped], ("financed_equipment",))
    assert rows == [cash, dict(cash, credit_account="Notes Payable")]
    r.allowed_accounts += ("Store Fixtures",)
    assert release_posting_controls(r, PacketEvidence(r), [cash, swapped], ("financed_equipment",)) == ([cash, swapped], [])


def test_shipment_cost_cites_both_documents_only_with_unique_shipment():
    delivery = doc("D1", "delivery_note", "Shipment Ref: SHIP-001\nCustomer: North\n"
                   "Billed Amount: $100.00\nCost Basis Amount: $60.00")
    invoice = doc("D2", "customer_invoice", "Shipment Ref: SHIP-001\nCustomer: North\n"
                  "Invoice Number: INV-001\nTotal: $100.00")
    r = record(delivery, invoice, accounts=("Cost of Goods Sold", "Inventory"))
    row = {"doc_refs": ["D1"], "debit_account": "Cost of Goods Sold", "credit_account": "Inventory", "amount": 60}
    assert release_posting_controls(r, PacketEvidence(r), [row], ("shipment_citations",))[0] == [
        dict(row, doc_refs=["D1", "D2"])]
    duplicate = doc("D3", "customer_invoice", invoice.ocr_text.replace("INV-001", "INV-002"))
    r.documents += (duplicate,)
    assert release_posting_controls(r, PacketEvidence(r), [row], ("shipment_citations",)) == ([row], [])


def test_prepaid_release_needs_same_reference_and_reconciled_monthly_amount():
    notice = doc("D1", "rent_notice", "Notice Number: PRE-001\nMonthly Amount: $50.00")
    memo = doc("D2", "service_period_memo", "Subject: Rent release\nReference: PRE-001\nRecognized Amount: $50.00")
    r = record(notice, memo, accounts=("Rent Expense", "Prepaid Rent"))
    rows, _ = release_posting_controls(r, PacketEvidence(r), [], ("prepaid_release",))
    assert rows == [{"doc_refs": ["D1", "D2"], "debit_account": "Rent Expense", "credit_account": "Prepaid Rent", "amount": 50}]
    memo.ocr_text = memo.ocr_text.replace("PRE-001", "PRE-002")
    assert release_posting_controls(r, PacketEvidence(r), [], ("prepaid_release",)) == ([], [])


def test_retainer_requires_unique_customer_date_and_total_to_defer_revenue():
    memo = doc("D1", "retainer_agreement_memo", "Memo ID: RET-001\nSubject: Retainer engagement\n"
               "Date: 2026-01-01\nContract Months: 6\nTotal Contract Value: $110.00\n"
               "Narrative: Customer North Ltd agreed to a service package spanning 6 months.")
    invoice = doc("D2", "customer_invoice", "Invoice Number: INV-001\nCustomer: North Ltd\nDate: 2026-01-01\n"
                  "Currency: USD\nSubtotal: $100.00\nTax Amount: $10.00\nTotal: $110.00")
    r = record(memo, invoice, accounts=("Accounts Receivable", "Service Revenue", "Unearned Revenue", "Sales Tax Payable"))
    old = {"doc_refs": ["D2"], "debit_account": "Accounts Receivable", "credit_account": "Service Revenue", "amount": 110}
    rows, _ = release_posting_controls(r, PacketEvidence(r), [old], ("retainer_billing",))
    assert [(x["credit_account"], x["amount"], x["doc_refs"]) for x in rows] == [
        ("Unearned Revenue", 100, ["D1", "D2"]), ("Sales Tax Payable", 10, ["D1", "D2"])]
    r.documents += (doc("D3", "customer_invoice", invoice.ocr_text.replace("INV-001", "INV-002")),)
    assert release_posting_controls(r, PacketEvidence(r), [old], ("retainer_billing",)) == ([old], [])


def test_work_order_tax_requires_explicit_job_and_does_not_change_recognition():
    work = doc("D1", "work_order", "Work Order Number: WO-001\nCustomer: North Ltd\nApproved Amount: $100.00")
    bill = doc("D2", "customer_invoice", "Job Code: JOB-001\nCustomer: North Ltd\nCurrency: USD\n"
               "Subtotal: $100.00\nTax Amount: $10.00\nTax Label: Sales Tax\nTotal: $110.00")
    r = record(work, bill, accounts=("Accounts Receivable", "Service Revenue", "Sales Tax Payable"))
    revenue = {"doc_refs": ["D1", "D2"], "debit_account": "Accounts Receivable", "credit_account": "Service Revenue",
               "amount": 100}
    tax = {"doc_refs": ["D2"], "debit_account": "Sales Tax Payable", "credit_account": "Service Revenue", "amount": 10}
    assert release_posting_controls(r, PacketEvidence(r), [revenue, tax], ("work_order_tax",))[0] == [
        revenue, dict(tax, doc_refs=["D1", "D2"], debit_account="Accounts Receivable", credit_account="Sales Tax Payable")]
    bill.ocr_text = bill.ocr_text.replace("JOB-001", "JOB-002")
    assert release_posting_controls(r, PacketEvidence(r), [revenue, tax], ("work_order_tax",)) == ([revenue, tax], [])


def test_card_tool_is_applied_at_final_journal_release():
    r, _ = card_packet()
    r.period_start, r.period_end = "2025-01-01", "2025-01-31"
    client = ScriptedClient([
        '{"postings":[{"doc_refs":["D1"],"debit_account":"Card Settlement Clearing","credit_account":"Cash","amount":97}]}',
        '{"postings":[]}',
    ])
    result = run_indexed_decompose_posting_controls(client, r, "", AgentConfig())
    assert len(result.guarded.submission["entries"]) == 2
    assert result.guarded.submission["entries"][0]["debit_account"] == "Cash"
    assert result.audit["posting_controls"][0]["tool"] == "card_settlement"
