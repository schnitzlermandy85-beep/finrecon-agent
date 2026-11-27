"""Produce and release narrowly proven posting actions from packet documents."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterator

from finrecon.evidence import DocumentEvidence, PacketEvidence, number
from finrecon.event_ownership import _shipment_billing
from finrecon.ownership import WorkOrderOwnership
from finrecon.payment_allocation import amount_fields, read_amount
from finrecon.settlement_proof import _currency_matches

Posting = tuple[str, str, Decimal]


@dataclass(frozen=True)
class PostingControl:
    documents: tuple[str, ...]
    postings: tuple[Posting, ...]
    variants: frozenset[Posting]
    basis: str
    requires_existing: bool = False
    alternate_context: tuple[str, ...] = ()
    alternate_anchor: str | None = None

    def covers(self, row: dict[str, Any]) -> bool:
        refs = set(row["doc_refs"])
        amount = number(str(row["amount"]))
        owned = refs <= set(self.documents) or (
            self.alternate_anchor in refs and refs <= set((*self.documents, *self.alternate_context))
        )
        return bool(refs and owned
                    and (row["debit_account"], row["credit_account"], amount) in self.variants)

    def apply(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        owned = [i for i, row in enumerate(entries) if self.covers(row)]
        if not owned and self.requires_existing:
            return entries
        replacement = [{"doc_refs": list(self.documents), "debit_account": debit,
                        "credit_account": credit, "amount": float(amount)}
                       for debit, credit, amount in self.postings]
        if [entries[i] for i in owned] == replacement:
            return entries
        owned_indices = set(owned)
        result = [row for i, row in enumerate(entries) if i not in owned_indices]
        first = owned[0] if owned else len(result)
        result[first:first] = replacement
        return result


def _money(doc: DocumentEvidence, label: str, currency: str) -> Decimal | None:
    fields = amount_fields(doc, label)
    if len(fields) != 1 or fields[0].amount is None or not _currency_matches(fields[0].currency, currency):
        return None
    return Decimal(fields[0].amount)


def _key(doc: DocumentEvidence, label: str) -> str:
    return " ".join((doc.field(label) or "").casefold().split())


def _currency(record: Any) -> str:
    return (record.metadata.get("functional_currency_code") or record.metadata.get("currency_code") or "").upper()


def card_settlement(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    account = "Card Settlement Clearing"
    currency = _currency(record)
    if not currency or not {"Cash", "Maintenance Expense", account} <= set(record.allowed_accounts):
        return
    settlements = packet.by_type["card_settlement_report"]
    batches = packet.by_type["pos_batch_report"]
    settlement_ids = Counter(_key(doc, "Settlement ID") for doc in settlements)
    batch_ids = Counter(_key(doc, "Batch ID") for doc in batches)
    settlement_totals = [(doc, tuple(_money(doc, label, currency) for label in ("Gross Amount", "Fees", "Net Deposit")))
                         for doc in settlements]
    batch_totals = [(doc, tuple(_money(doc, label, currency) for label in ("Batch Total", "Fee Amount", "Expected Deposit")))
                    for doc in batches]
    for doc, totals in settlement_totals:
        gross, fee, net = totals
        sid = _key(doc, "Settlement ID")
        if (not sid or settlement_ids[sid] != 1 or None in totals or min(totals) < 0
                or not gross or not net or gross - fee != net
                or sum(values == totals for _, values in settlement_totals) != 1):
            continue
        matches = [batch for batch, values in batch_totals if values == totals]
        if len(matches) != 1:
            continue
        batch = matches[0]
        bid = _key(batch, "Batch ID")
        direct = _key(doc, "Batch Ref") or _key(doc, "Batch ID")
        if not bid or batch_ids[bid] != 1 or (direct and direct != bid):
            continue
        expected = (("Cash", account, net),)
        if fee:
            expected += (("Maintenance Expense", account, fee),)
        variants = frozenset((*expected, (account, "Cash", net), ("Cash", account, gross)))
        yield PostingControl((doc.doc_id, batch.doc_id), expected, variants,
                             "Unique settlement and POS batch agree on gross, fees and net; gross less fees equals cash.")


def taxable_payable(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    credit = "Accounts Payable"
    accounts = {name.casefold(): name for name in record.allowed_accounts}
    if not currency or credit.casefold() not in accounts:
        return
    invoices = [*packet.by_type["supplier_invoice"], *packet.by_type["vendor_invoice"]]
    ids = Counter(_key(doc, "Invoice Number") for doc in invoices)
    revisions = {_key(doc, label) for doc in packet.by_type["cancellation_note"]
                 for label in ("Withdrawn Reference", "Replacement Reference")}
    for doc in invoices:
        supplier = doc.kind == "supplier_invoice"
        debit = accounts.get(_key(doc, "Expense Category" if supplier else "Expense Label"))
        number = _key(doc, "Invoice Number")
        if (not debit or debit == credit or not number or ids[number] != 1 or number in revisions
                or not _key(doc, "Supplier" if supplier else "Vendor") or _key(doc, "Currency").upper() != currency
                or any(doc.fields.get(label) for label in ("goods receipt ref", "exchange rate", "foreign currency",
                                                          "credit note number", "original invoice"))):
            continue
        net, tax, gross = (_money(doc, label, currency) for label in ("Subtotal", "Tax Amount", "Total"))
        if None in (net, tax, gross) or net <= 0 or tax <= 0 or net + tax != gross:
            continue
        lines = []
        for row in doc.rows:
            amounts = [read_amount(cell[7:]) for cell in row if cell.casefold().startswith("amount ")]
            if len(amounts) != 1 or amounts[0][0] is None or not _currency_matches(amounts[0][1], currency):
                break
            lines.append(amounts[0][0])
        if not lines or len(lines) != len(doc.rows) or sum(lines) != net:
            continue
        gst_fields = [(f"Input {name} Receivable", _money(doc, f"{name} Amount", currency))
                      for name in ("CGST", "SGST", "IGST") if doc.fields.get(f"{name.casefold()} amount")]
        regime = _key(doc, "Tax Label")
        if regime == "india gst":
            if (not gst_fields or any(value is None for _, value in gst_fields)
                    or sum(value for _, value in gst_fields) != tax):
                continue
            taxes = tuple((tax_account, credit, value) for tax_account, value in gst_fields if value > 0)
        elif regime in {"sales tax", "us sales tax", "vat", "gst"} and not gst_fields:
            taxes = (("Input Tax Receivable", credit, tax),)
        else:
            continue
        if any(tax_account.casefold() not in accounts for tax_account, _, _ in taxes):
            continue
        expected = ((debit, credit, net), *taxes)
        tax_accounts = ("Input Tax Receivable", "Input CGST Receivable", "Input SGST Receivable",
                        "Input IGST Receivable", "Sales Tax Payable", "CGST Payable", "SGST Payable", "IGST Payable")
        tax_values = {tax, *(amount for _, _, amount in taxes)}
        aliases = ((account, credit, value) for account in tax_accounts for value in tax_values)
        variants = frozenset((*expected, (debit, credit, gross), *aliases))
        yield PostingControl((doc.doc_id,), expected, variants,
                             "Invoice lines give the net expense; stated recoverable tax reconciles to gross payable.")


def patient_billing(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    debit, credit = "Accounts Receivable", "Service Revenue"
    if not currency or not {debit, credit} <= set(record.allowed_accounts):
        return
    invoices = packet.by_type["patient_invoice"]
    ids = Counter(_key(doc, "Invoice Number") for doc in invoices)
    for doc in invoices:
        invoice = _key(doc, "Invoice Number")
        if (not invoice or ids[invoice] != 1 or not _key(doc, "Patient")
                or _key(doc, "Currency").upper() not in {"", currency}
                or doc.field("Exchange Rate") or doc.field("Credit Note Number")):
            continue
        gross, patient, insurer = (_money(doc, label, currency) for label in ("Gross Charge", "Patient Due", "Insurer Due"))
        if None in (gross, patient, insurer) or gross <= 0 or patient + insurer != gross:
            continue
        yield PostingControl((doc.doc_id,), ((debit, credit, gross),),
                             frozenset((debit, credit, amount) for amount in (gross, patient, insurer) if amount > 0),
                             "Patient and insurer shares add up to the invoice gross charge.", requires_existing=True)


def loan_repayment(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    if not currency or not {"Loans Payable", "Interest Expense", "Cash"} <= set(record.allowed_accounts):
        return
    statements = packet.by_type["loan_statement"]
    ids = Counter(_key(doc, "Loan Number") for doc in statements)
    labels = ("Opening Principal", "Draw Amount", "Principal Paid", "Interest Paid", "Ending Principal")
    for doc in statements:
        key = _key(doc, "Loan Number")
        values = tuple(_money(doc, label, currency) for label in labels)
        if not key or ids[key] != 1 or None in values:
            continue
        opening, draw, principal, interest, closing = values
        if opening + draw - principal != closing or not principal or not interest:
            continue
        expected = (("Loans Payable", "Cash", principal), ("Interest Expense", "Cash", interest))
        reversals = (("Cash", "Loans Payable", principal),) if draw != principal else ()
        variants = frozenset((*expected, *reversals, ("Loans Payable", "Cash", principal + interest)))
        yield PostingControl((doc.doc_id,), expected, variants,
                             "Lender principal rollforward reconciles; cash payment consists of principal and interest.",
                             requires_existing=True)


def deposit_receipt(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    debit, credit = "Cash", "Security Deposits Payable"
    if not currency or not {debit, credit} <= set(record.allowed_accounts):
        return
    notices = packet.by_type["security_deposit_notice"]
    ids = Counter(_key(doc, "Notice Number") for doc in notices)
    for doc in notices:
        key = _key(doc, "Notice Number")
        amount = _money(doc, "Amount", currency)
        if not key or ids[key] != 1 or not _key(doc, "Tenant") or not amount:
            continue
        matches = []
        for bank in packet.by_type["bank_statement"]:
            if _key(bank, "Statement Currency").upper() != currency:
                continue
            for row in bank.rows:
                if f"description security deposit {key}" not in (cell.casefold() for cell in row):
                    continue
                values = [read_amount(cell[7:]) for cell in row if cell.casefold().startswith("amount ")]
                if len(values) == 1 and values[0][0] == amount and _currency_matches(values[0][1], currency):
                    matches.append(bank.doc_id)
        if len(matches) != 1:
            continue
        expected = ((debit, credit, amount),)
        yield PostingControl((doc.doc_id,), expected, frozenset((*expected, (credit, debit, amount))),
                             f"Positive bank movement in {matches[0]} identifies the deposit notice, not a refund.")


def financed_equipment(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    accounts = set(record.allowed_accounts)
    assets = accounts & {"Equipment", "Store Fixtures"}
    if not currency or len(assets) != 1 or "Notes Payable" not in accounts:
        return
    asset, = assets
    invoices = packet.by_type["equipment_invoice"]
    notes = Counter(_key(doc, "Note Reference") for doc in invoices)
    for doc in invoices:
        note = _key(doc, "Note Reference")
        if (not note or notes[note] != 1 or not _key(doc, "Asset Tag") or not _key(doc, "Invoice Number")
                or "promissory note" not in _key(doc, "Financing Instrument")):
            continue
        cash, financed, total = (_money(doc, label, currency) for label in ("Paid Cash", "Financed Amount", "Total"))
        if None in (cash, financed, total) or financed <= 0 or cash + financed != total:
            continue
        expected = ((asset, "Notes Payable", financed),)
        variants = frozenset((*expected, ("Notes Payable", asset, financed),
                              ("Right-of-Use Asset", "Notes Payable", financed),
                              ("Notes Payable", "Loans Payable", financed), ("Notes Payable", "Inventory", financed)))
        yield PostingControl((doc.doc_id,), expected, variants,
                             "Invoice ties cash plus financing to the price and identifies a promissory note.",
                             requires_existing=True)


def shipment_citations(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    accounts = ("Cost of Goods Sold", "Inventory")
    currency = _currency(record)
    if not currency or not set(accounts) <= set(record.allowed_accounts):
        return
    deliveries = {doc.doc_id: doc for doc in packet.by_type["delivery_note"]}
    for action in _shipment_billing(packet, currency.casefold()):
        delivery = deliveries[action.posting.documents[0]]
        amount = _money(delivery, "Cost Basis Amount", currency)
        if not amount:
            continue
        posting = (*accounts, amount)
        yield PostingControl(action.posting.documents, (posting,), frozenset({posting}),
                             "The unique shipment and invoice prove the cost basis and required document pair.",
                             requires_existing=True)


def prepaid_release(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    if not currency:
        return
    accounts = set(record.allowed_accounts)
    for kind, subject, debit, credit in (
        ("rent_notice", "rent release", "Rent Expense", "Prepaid Rent"),
        ("insurance_notice", "insurance coverage release", "Insurance Expense", "Prepaid Insurance"),
    ):
        if not {debit, credit} <= accounts:
            continue
        notices = packet.by_type[kind]
        ids = Counter(_key(doc, "Notice Number") for doc in notices)
        memos = [doc for doc in packet.by_type["service_period_memo"] if _key(doc, "Subject") == subject]
        for notice in notices:
            key = _key(notice, "Notice Number")
            if not key or ids[key] != 1:
                continue
            related = [memo for memo in memos if _key(memo, "Reference") == key]
            monthly = _money(notice, "Monthly Amount", currency)
            if len(related) != 1 or not monthly or monthly != _money(related[0], "Recognized Amount", currency):
                continue
            posting = (debit, credit, monthly)
            yield PostingControl((notice.doc_id, related[0].doc_id), (posting,), frozenset({posting}),
                                 "Period memo references the prepaid notice and confirms the same monthly expense.")


def retainer_billing(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    accounts = set(record.allowed_accounts)
    debit, credit = "Accounts Receivable", "Unearned Revenue"
    if not currency or not {debit, credit} <= accounts:
        return
    candidates = []
    for memo in packet.by_type["retainer_agreement_memo"]:
        months = _money(memo, "Contract Months", currency)
        contractual = _money(memo, "Total Contract Value", currency)
        narrative = _key(memo, "Narrative")
        date = _key(memo, "Document Date") or _key(memo, "Date")
        if (not months or months <= 1 or not contractual or not date or not _key(memo, "Memo ID")
                or _key(memo, "Subject") != "retainer engagement"):
            continue
        matches = []
        for invoice in packet.by_type["customer_invoice"]:
            customer = _key(invoice, "Customer")
            if (not customer or f"customer {customer} agreed to" not in narrative
                    or not _key(invoice, "Invoice Number") or _key(invoice, "Currency").upper() != currency
                    or (invoice_date := (_key(invoice, "Document Date") or _key(invoice, "Date"))) != date
                    or _money(invoice, "Total", currency) != contractual):
                continue
            matches.append(invoice)
        if len(matches) == 1:
            candidates.append((memo, matches[0], contractual))
    ownership = Counter(invoice.doc_id for _, invoice, _ in candidates)
    for memo, invoice, gross in candidates:
        if ownership[invoice.doc_id] != 1:
            continue
        net, tax = (_money(invoice, label, currency) for label in ("Subtotal", "Tax Amount"))
        if net is None and tax is None and not invoice.fields.get("subtotal") and not invoice.fields.get("tax amount"):
            net, tax = gross, Decimal(0)
        if (net is None or tax is None or net <= 0 or net + tax != gross
                or any(invoice.fields.get(label) for label in ("cgst amount", "sgst amount", "igst amount"))
                or tax and "Sales Tax Payable" not in accounts):
            continue
        expected = ((debit, credit, net),)
        if tax:
            expected += ((debit, "Sales Tax Payable", tax),)
        variants = frozenset((*expected, (debit, "Service Revenue", net), (debit, "Service Revenue", gross),
                              (debit, credit, gross)))
        reference = _key(invoice, "Invoice Number")
        schedules = [doc for doc in packet.by_type["revenue_recognition_schedule"]
                     if _key(doc, "Contract Reference") == reference]
        yield PostingControl((memo.doc_id, invoice.doc_id), expected, variants,
                             "Unique customer, invoice date and total match a contract for services spanning multiple months.",
                             alternate_context=(schedules[0].doc_id,) if len(schedules) == 1 else (),
                             alternate_anchor=invoice.doc_id)


def work_order_tax(record: Any, packet: PacketEvidence) -> Iterator[PostingControl]:
    currency = _currency(record)
    accounts = set(record.allowed_accounts)
    debit, credit = "Accounts Receivable", "Sales Tax Payable"
    if not currency or not {debit, credit} <= accounts:
        return
    ownership = WorkOrderOwnership(packet)
    for invoice in packet.by_type["customer_invoice"]:
        match = ownership.by_proven_source.get(invoice.doc_id)
        if (not match or _key(invoice, "Currency").upper() != currency
                or _key(invoice, "Tax Label") not in {"sales tax", "us sales tax", "vat", "gst"}
                or any(invoice.fields.get(label) for label in ("cgst amount", "igst amount", "sgst amount",
                                                               "exchange rate", "foreign currency"))):
            continue
        net, tax, gross = (_money(invoice, label, currency) for label in ("Subtotal", "Tax Amount", "Total"))
        if net != match.amount or not tax or net + tax != gross:
            continue
        posting = (debit, credit, tax)
        variants = frozenset({posting, (credit, "Service Revenue", tax), (debit, "SGST Payable", tax)})
        yield PostingControl(match.documents, (posting,), variants,
                             "The work order and invoice share a proven job; net plus explicit sales tax equals total.")


CONTROLS = {"card_settlement": card_settlement, "taxable_payable": taxable_payable,
            "patient_billing": patient_billing, "loan_repayment": loan_repayment,
            "deposit_receipt": deposit_receipt, "financed_equipment": financed_equipment,
            "shipment_citations": shipment_citations, "prepaid_release": prepaid_release,
            "retainer_billing": retainer_billing, "work_order_tax": work_order_tax}


def release_posting_controls(record: Any, packet: PacketEvidence, entries: list[dict[str, Any]],
                             names: tuple[str, ...]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    edits = []
    for name in names:
        for control in CONTROLS[name](record, packet):
            revised = control.apply(entries)
            if revised != entries:
                edits.append({"tool": name, "evidence": control.documents, "basis": control.basis})
                entries = revised
    return entries, edits
