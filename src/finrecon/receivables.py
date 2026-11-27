"""Identify customer billing and collection actions from independently linked documents."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterator

from finrecon.audit_evidence import PostingEvidence, entry_amount
from finrecon.evidence import DocumentEvidence, PacketEvidence, number
from finrecon.ownership import WorkOrderOwnership

BILLING = ("Accounts Receivable", "Service Revenue")
COLLECTION = ("Cash", "Accounts Receivable")


@dataclass(frozen=True)
class ReceivableAction:
    posting: PostingEvidence
    context: tuple[str, ...] = ()
    bank_row: str = ""

    @property
    def documents(self) -> frozenset[str]:
        return frozenset((*self.posting.documents, *self.context))


def _field(doc: DocumentEvidence, name: str) -> str:
    return " ".join((doc.field(name) or "").casefold().split())


def receivable_actions(record: Any, packet: PacketEvidence,
                       ownership: WorkOrderOwnership | None = None) -> Iterator[ReceivableAction]:
    ownership = ownership or WorkOrderOwnership(packet)
    invoices = packet.by_type.get("customer_invoice", ())
    invoice_ids = Counter(_field(invoice, "Invoice Number") for invoice in invoices)
    advices = [doc for doc in packet.by_type.get("payment_advice", ())
               if _field(doc, "Payment For") == "customer settlement"]
    advice_ids = Counter(_field(doc, "Advice Number") for doc in advices)
    currency = (record.metadata.get("functional_currency_code") or record.metadata.get("currency_code") or "").casefold()
    for invoice in invoices:
        if invoice.field("Exchange Rate") or invoice.field("Foreign Currency"):
            continue
        if currency and _field(invoice, "Currency") not in {"", currency}:
            continue
        job = ownership.by_proven_source.get(invoice.doc_id)
        if job and set(BILLING) <= set(record.allowed_accounts):
            yield ReceivableAction(PostingEvidence(
                "job_billing", invoice.doc_id, job.documents, *BILLING, job.amount,
                "The work order and invoice have the same explicit job reference, customer and billing basis.",
                (job.work_order,),
            ))
        reference = _field(invoice, "Invoice Number")
        party = _field(invoice, "Customer")
        matching = [doc for doc in advices if _field(doc, "Reference") == reference]
        # Multiple notices or bank lines may be installments or reversals. Preserve them.
        if not reference or invoice_ids[reference] != 1 or not party or len(matching) != 1:
            continue
        advice = matching[0]
        amount = advice.amount("Amount")
        advice_id = _field(advice, "Advice Number")
        if (not advice_id or advice_ids[advice_id] != 1 or _field(advice, "Counterparty") != party
                or amount is None or amount <= 0 or amount != invoice.amount("Total")
                or not set(COLLECTION) <= set(record.allowed_accounts)):
            continue
        if currency and _field(advice, "Currency") not in {"", currency}:
            continue
        movements = [(doc, row) for doc in packet.by_reference.get(reference.upper(), ())
                     if doc.kind == "bank_statement" for row in doc.rows
                     if f"description customer settlement {reference}" in (cell.casefold() for cell in row)]
        if len(movements) != 1:
            continue
        bank, row = movements[0]
        bank_amount = next((number(cell[7:]) for cell in row if cell.casefold().startswith("amount ")), None)
        bank_currency = _field(bank, "Statement Currency")
        invoice_currency = _field(invoice, "Currency")
        if bank_amount != amount or (bank_currency and bank_currency != (currency or invoice_currency)):
            continue
        yield ReceivableAction(PostingEvidence(
            "customer_collection", advice.doc_id, (advice.doc_id, invoice.doc_id), *COLLECTION, amount,
            "The unique customer settlement advice and positive bank movement match this invoice reference and amount.",
            (bank.doc_id,),
        ), (bank.doc_id,), " | ".join(row))


def matches_amount(entry: dict[str, Any], action: ReceivableAction) -> bool:
    refs = frozenset(entry.get("doc_refs", ()))
    return bool(refs and refs <= action.documents and entry_amount(entry) == action.posting.amount)
