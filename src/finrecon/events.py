"""Evidence-backed transaction events shared by the journal planner and model."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from finrecon.evidence import DocumentEvidence, PacketEvidence, number

CENT = Decimal("0.01")
ZERO = Decimal(0)


@dataclass(frozen=True)
class Event:
    evidence: tuple[DocumentEvidence, ...]
    rows: tuple[tuple[str, str, Decimal], ...]
    owned: tuple[str, ...] = ()
    controls: tuple[str, ...] = ()


def _amounts(doc: DocumentEvidence, *labels: str) -> tuple[Decimal, ...] | None:
    values = [doc.amount(label) for label in labels]
    return tuple(value for value in values if value is not None) if all(value is not None for value in values) else None


def _unique(documents: list[DocumentEvidence]) -> DocumentEvidence | None:
    return documents[0] if len(documents) == 1 else None


def _related(packet: PacketEvidence, kind: str, field: str, value: str | None) -> DocumentEvidence | None:
    if not value:
        return None
    return _unique([doc for doc in packet.by_reference.get(value.upper(), ())
                    if doc.kind == kind and (doc.field(field) or "").upper() == value.upper()])


def _retail(source: DocumentEvidence, packet: PacketEvidence) -> Event | None:
    amounts = _amounts(source, "Net Sales", "Tax Amount", "Cash Sales", "Card Sales", "COGS Amount")
    if amounts is None:
        return None
    net, tax, cash, card, cost = amounts
    gross = net + tax
    if min(amounts) < 0 or gross <= 0 or card <= 0 or abs(gross - cash - card) > CENT:
        return None
    batch = _unique([doc for doc in packet.by_type["pos_batch_report"] if doc.amount("Batch Total") == card])
    if not batch or sum(doc.amount("Card Sales") == card for doc in packet.by_type["sales_summary"]) != 1:
        return None
    cash_net = (cash * net / gross).quantize(CENT, rounding=ROUND_HALF_UP)
    card_net = net - cash_net
    cash_tax = cash - cash_net
    tax_accounts = [(account, value) for label, account in (
        ("CGST Amount", "CGST Payable"), ("SGST Amount", "SGST Payable"),
        ("IGST Amount", "IGST Payable"),
    ) if (value := source.amount(label)) is not None and value > 0]
    if tax_accounts and sum((value for _, value in tax_accounts), ZERO) != tax:
        return None
    if not tax_accounts and (source.field("Tax Label") or "").casefold() == "india gst" and tax:
        return None
    cash_tax_rows = []
    card_tax_rows = []
    remaining = cash_tax
    for index, (account, value) in enumerate(tax_accounts or [("Sales Tax Payable", tax)]):
        allocated = remaining if index + 1 == len(tax_accounts) or not tax_accounts else (
            cash_tax * value / tax
        ).quantize(CENT, rounding=ROUND_HALF_UP)
        remaining -= allocated
        cash_tax_rows.append(("Cash", account, allocated))
        card_tax_rows.append(("Card Settlement Clearing", account, value - allocated))
    rows = (
        ("Cash", "Sales Revenue", cash_net), ("Card Settlement Clearing", "Sales Revenue", card_net),
        ("Cost of Goods Sold", "Inventory", cost), *cash_tax_rows, *card_tax_rows,
    )
    if any(row[2] < 0 for row in rows):
        return None
    return Event((batch,), rows, (batch.doc_id,))


def _invoice_amounts(source: DocumentEvidence, revenue: str, debit: str = "Accounts Receivable") -> tuple[tuple[str, str, Decimal], ...] | None:
    gross = source.amount("Total")
    tax = source.amount("Tax Amount")
    subtotal = source.amount("Subtotal")
    if gross is None or gross <= 0:
        return None
    if tax is None and subtotal is None and revenue == "Unearned Revenue":
        return ((debit, revenue, gross),)
    tax_kind = (source.field("Tax Label") or "").casefold()
    if subtotal is None or tax is None or min(subtotal, tax) < 0 or abs(subtotal + tax - gross) > CENT:
        return None
    if tax and tax_kind not in {"sales tax", "us sales tax", "vat", "gst"}:
        return None
    if any(source.amount(name) for name in ("IGST Amount", "CGST Amount", "SGST Amount")):
        return None
    return ((debit, revenue, subtotal), (debit, "Sales Tax Payable", tax))


def _advance_collection(source: DocumentEvidence, packet: PacketEvidence) -> tuple[bool, DocumentEvidence | None]:
    invoice_number = source.field("Invoice Number")
    amount = source.amount("Total")
    if not invoice_number or amount is None:
        return True, None
    description = f"description advance collection {invoice_number}".casefold()
    movements = [(bank, number(next((cell[7:] for cell in row if cell.startswith("Amount ")), "")))
                 for bank in packet.by_reference.get(invoice_number.upper(), ()) if bank.kind == "bank_statement"
                 for row in bank.rows if any(cell.casefold() == description for cell in row)]
    if not movements:
        return False, None
    if len(movements) == 1 and movements[0][1] == amount:
        return False, movements[0][0]
    return True, None


def _invoice(source: DocumentEvidence, packet: PacketEvidence, functional_currency: str) -> Event | None:
    if source.field("Currency") and functional_currency and source.field("Currency") != functional_currency:
        return None
    if source.field("Exchange Rate") or source.field("Foreign Currency"):
        return None
    contract = source.field("Contract Ref")
    transfer = _related(packet, "finished_goods_transfer_note", "Transfer Number", contract)
    rows = _invoice_amounts(source, "Sales Revenue") if transfer else None
    if transfer and rows and (cost := transfer.amount("Transfer Value")) is not None and cost > 0:
        return Event((transfer,), (*rows, ("Cost of Goods Sold", "Finished Goods Inventory", cost)))

    order = _related(packet, "subscription_order_form", "Form Number", contract)
    if order and order.field("Customer") and order.field("Customer") == source.field("Customer"):
        rate_card = _related(packet, "ssp_rate_card", "Contract Reference", contract)
        if sum(doc.field("Contract Ref") == contract for doc in packet.by_type["customer_invoice"]) != 1:
            return None
        ambiguous, collection = _advance_collection(source, packet)
        if ambiguous:
            return None
        rows = _invoice_amounts(source, "Unearned Revenue", "Cash" if collection else "Accounts Receivable")
        if rows is not None and order.amount("Contract Value") == source.amount("Total"):
            support = (order, rate_card) if rate_card else (order,)
            renewals = [doc for doc in packet.by_type["renewal_notice"]
                        if contract and doc in packet.by_reference.get(contract.upper(), ())]
            if len(renewals) == 1:
                support = (*support, renewals[0])
            controls = (collection.doc_id,) if collection else ()
            return Event(support, rows, tuple(doc.doc_id for doc in support), controls)

    customer, net = source.field("Customer"), source.amount("Subtotal")
    if not customer or net is None:
        return None
    work_order = _unique([doc for doc in packet.by_type["work_order"]
                          if doc.field("Customer") == customer and doc.amount("Approved Amount") == net
                          and (doc.field("Scope") or "\0").casefold() in source.text.casefold()])
    if not work_order or sum(doc.field("Customer") == customer and doc.amount("Subtotal") == net
                             for doc in packet.by_type["customer_invoice"]) != 1:
        return None
    rows = _invoice_amounts(source, "Service Revenue")
    return Event((work_order,), rows, (work_order.doc_id,)) if rows else None


def _release(source: DocumentEvidence, packet: PacketEvidence) -> Event | None:
    contract = source.field("Contract Reference")
    amount = source.amount("Released This Period")
    if not contract or amount is None or amount <= 0:
        return None
    if source.kind == "revenue_recognition_schedule":
        invoice = _related(packet, "customer_invoice", "Invoice Number", contract)
        if not invoice:
            return None
        order = _related(packet, "subscription_order_form", "Form Number", invoice.field("Contract Ref"))
        return Event((invoice,), (("Unearned Revenue", "Service Revenue", amount),)) if order else None
    invoice = _related(packet, "customer_invoice", "Contract Ref", contract)
    card = _related(packet, "ssp_rate_card", "Contract Reference", contract)
    acceptance = _related(packet, "implementation_acceptance_memo", "Contract Reference", contract)
    releases = source.column("Released This Period")
    if not invoice or not card or not acceptance or not releases or abs(sum(releases, ZERO) - amount) > CENT:
        return None
    if not any(
        (obligation := next((cell[11:] for cell in row if cell.startswith("Obligation ")), ""))
        and obligation.casefold() == (acceptance.field("Accepted Obligation") or "").casefold()
        and number(next((cell[21:] for cell in row if cell.startswith("Released This Period ")), "")) == acceptance.amount("Accepted Amount")
        for row in source.rows
    ) or min(releases) < 0:
        return None
    return Event((invoice, card, acceptance), tuple(("Unearned Revenue", "Service Revenue", item) for item in releases),
                 (acceptance.doc_id,))


def identify_event(source: DocumentEvidence, packet: PacketEvidence, functional_currency: str) -> Event | None:
    if source.kind == "sales_summary":
        return _retail(source, packet)
    if source.kind == "customer_invoice":
        return _invoice(source, packet, functional_currency)
    if source.kind in {"revenue_recognition_schedule", "performance_obligation_schedule"}:
        return _release(source, packet)
    return None
