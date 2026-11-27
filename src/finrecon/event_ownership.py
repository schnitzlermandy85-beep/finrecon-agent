"""Prove which source documents own an inventory, billing or receipt action."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterator

from finrecon.audit_evidence import PostingEvidence, entry_amount, inventory_rollforward_proofs
from finrecon.evidence import DocumentEvidence, PacketEvidence


@dataclass(frozen=True)
class OwnedAction:
    posting: PostingEvidence
    required: frozenset[str]
    verify_other_amount: bool = False
    prior_version: str | None = None
    prior_amount: Decimal | None = None
    gross: Decimal | None = None

    def matches(self, entry: dict[str, Any]) -> bool:
        return (entry.get("debit_account"), entry.get("credit_account")) == (self.posting.debit, self.posting.credit)

    def can_retain(self, entry: dict[str, Any]) -> bool:
        refs = set(entry.get("doc_refs", ()))
        return (self.matches(entry) and entry_amount(entry) == self.posting.amount
                and self.required <= refs <= set(self.posting.documents))

    def reason(self, drop: dict[str, Any], keep: dict[str, Any]) -> str | None:
        refs = set(drop.get("doc_refs", ()))
        amount = entry_amount(drop)
        if (not refs or not refs <= set(self.posting.documents) or not self.matches(drop)
                or not self.can_retain(keep) or amount is None or amount <= 0
                or any((drop.get(key) or "") != (keep.get(key) or "") for key in ("posting_date", "label"))):
            return None
        if self.prior_version is not None:
            # A same-amount replacement is useful only when the old and new versions
            # can still be distinguished by their actual invoice citations.
            if refs == {self.prior_version}:
                return "superseded_stage" if amount == self.prior_amount else None
            if self.posting.owner not in refs:
                return None
        if amount == self.posting.amount:
            return "duplicate"
        if self.verify_other_amount:
            return "gross_tax_stage" if amount == self.gross else "alternate_amount"
        return None


def _field(doc: DocumentEvidence, label: str) -> str:
    return " ".join((doc.field(label) or "").casefold().split())


def _keyed(docs: list[DocumentEvidence], label: str) -> dict[str, list[DocumentEvidence]]:
    groups = defaultdict(list)
    for doc in docs:
        if key := _field(doc, label):
            groups[key].append(doc)
    return groups


def _only(docs: list[DocumentEvidence]) -> DocumentEvidence | None:
    return docs[0] if len(docs) == 1 else None


def _shrinkage(packet: PacketEvidence) -> Iterator[OwnedAction]:
    sheets = _keyed(packet.by_type["stock_count_sheet"], "Sheet ID")
    adjustments = _keyed(packet.by_type["inventory_adjustment_note"], "Reference Sheet")
    for key, matching in adjustments.items():
        sheet, adjustment = _only(sheets.get(key, [])), _only(matching)
        if not sheet or not adjustment or "shrinkage" not in _field(adjustment, "Reason"):
            continue
        if not adjustment.field("Note ID"):
            continue
        book, counted, unit = (sheet.column(label) for label in ("System Qty", "Counted Qty", "Unit Cost"))
        if (not book or not (len(book) == len(counted) == len(unit))
                or any(not 0 <= counted_qty <= book_qty or cost <= 0
                       for book_qty, counted_qty, cost in zip(book, counted, unit, strict=True))):
            continue
        amount = sum(((a - b) * c for a, b, c in zip(book, counted, unit, strict=True)), Decimal(0))
        if amount > 0 and amount == adjustment.amount("Amount"):
            proof = PostingEvidence(
                "count_adjustment", adjustment.doc_id, (sheet.doc_id, adjustment.doc_id),
                "Inventory Shrinkage Expense", "Inventory", amount,
                "Unique adjustment references this count sheet and equals the physical shortfall times unit costs.",
            )
            yield OwnedAction(proof, frozenset({adjustment.doc_id}), verify_other_amount=True)
    # Where a packet has no direct adjustment, the existing rollforward proof is
    # also authoritative. Require the rollforward to appear in the surviving row.
    for proof in inventory_rollforward_proofs(packet):
        count = next(doc for doc in packet.by_type["stock_count_sheet"] if doc.doc_id == proof.owner)
        if _field(count, "Sheet ID") not in adjustments:
            yield OwnedAction(proof, frozenset(proof.alternate_origins), verify_other_amount=True)


def _invoice_basis(invoice: DocumentEvidence) -> tuple[Decimal, Decimal] | None:
    gross = invoice.amount("Total")
    if gross is None or gross <= 0:
        return None
    if not invoice.field("Subtotal"):
        return (gross, gross) if not invoice.field("Tax Amount") else None
    net, tax = invoice.amount("Subtotal"), invoice.amount("Tax Amount")
    if net is not None and tax is not None and net > 0 and tax >= 0 and net + tax == gross:
        return net, gross
    return None


def _in_currency(invoice: DocumentEvidence, currency: str) -> bool:
    return (not invoice.field("Exchange Rate") and not invoice.field("Foreign Currency")
            and (not currency or _field(invoice, "Currency") in {"", currency}))


def _shipment_billing(packet: PacketEvidence, currency: str) -> Iterator[OwnedAction]:
    deliveries = _keyed(packet.by_type["delivery_note"], "Shipment Ref")
    invoices = _keyed(packet.by_type["customer_invoice"], "Shipment Ref")
    for reference, matching in invoices.items():
        invoice, delivery = _only(matching), _only(deliveries.get(reference, []))
        if not invoice or not delivery or not _in_currency(invoice, currency):
            continue
        if (not invoice.field("Invoice Number") or not _field(invoice, "Customer")
                or _field(invoice, "Customer") != _field(delivery, "Customer")):
            continue
        basis = _invoice_basis(invoice)
        if basis and delivery.amount("Billed Amount") == basis[1]:
            docs = (delivery.doc_id, invoice.doc_id)
            yield OwnedAction(PostingEvidence(
                "shipment_billing", invoice.doc_id, docs, "Accounts Receivable", "Sales Revenue", basis[0],
                "Unique shipment and invoice agree on customer and gross billing, with a reconciled net amount.",
            ), frozenset(docs), verify_other_amount=True, gross=basis[1])


def _receipt_billing(packet: PacketEvidence, currency: str) -> Iterator[OwnedAction]:
    receipts = _keyed(packet.by_type["goods_receipt_note"], "GRN Number")
    invoices = _keyed(packet.by_type["supplier_invoice"], "Goods Receipt Ref")
    for reference, matching in invoices.items():
        bill, receipt = _only(matching), _only(receipts.get(reference, []))
        if not bill or not receipt or not _in_currency(bill, currency):
            continue
        if (not bill.field("Invoice Number") or not _field(bill, "Supplier")
                or _field(bill, "Supplier") != _field(receipt, "Supplier")):
            continue
        qty, cost = receipt.column("Quantity"), receipt.column("Unit Cost")
        basis = _invoice_basis(bill)
        if (basis is None or not qty or len(qty) != len(cost)
                or min(qty) <= 0 or min(cost) <= 0 or sum(q*c for q, c in zip(qty, cost, strict=True)) != basis[0]):
            continue
        docs = (receipt.doc_id, bill.doc_id)
        yield OwnedAction(PostingEvidence(
            "receipt_billing", bill.doc_id, docs, "Inventory", "Accounts Payable", basis[0],
            "One invoice explicitly bills this supplier receipt and receipt quantities times unit costs equal net billing.",
        ), frozenset(docs), verify_other_amount=True, gross=basis[1])


def _reissued_billing(packet: PacketEvidence, currency: str) -> Iterator[OwnedAction]:
    invoices = _keyed(packet.by_type["customer_invoice"], "Invoice Number")
    replacements = _keyed(packet.by_type["cancellation_note"], "Replacement Reference")
    withdrawals = _keyed(packet.by_type["cancellation_note"], "Withdrawn Reference")
    for reference, matching in replacements.items():
        note, new = _only(matching), _only(invoices.get(reference, []))
        if not note or not new or reference in withdrawals or not _in_currency(new, currency):
            continue
        previous = _field(note, "Withdrawn Reference")
        old = _only(invoices.get(previous, []))
        if (not old or len(withdrawals[previous]) != 1 or previous in replacements
                or not _field(new, "Customer") or _field(new, "Customer") != _field(old, "Customer")
                or not _field(new, "Contract Ref") or _field(new, "Contract Ref") != _field(old, "Contract Ref")):
            continue
        basis = _invoice_basis(new)
        prior_basis = _invoice_basis(old)
        if basis is not None and prior_basis is not None and _in_currency(old, currency):
            yield OwnedAction(PostingEvidence(
                "reissued_billing", new.doc_id, (old.doc_id, note.doc_id, new.doc_id),
                "Accounts Receivable", "Sales Revenue", basis[0],
                "The cancellation explicitly names the withdrawn and replacement invoices for one customer and contract.",
            ), frozenset({old.doc_id, new.doc_id}), prior_version=old.doc_id, prior_amount=prior_basis[0])


def owned_actions(record: Any, packet: PacketEvidence) -> Iterator[OwnedAction]:
    currency = (record.metadata.get("functional_currency_code") or record.metadata.get("currency_code") or "").casefold()
    allowed = set(record.allowed_accounts)
    for group in (_shrinkage(packet), _shipment_billing(packet, currency),
                  _receipt_billing(packet, currency), _reissued_billing(packet, currency)):
        for action in group:
            if {action.posting.debit, action.posting.credit} <= allowed:
                yield action
