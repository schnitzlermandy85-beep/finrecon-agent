"""Enumerate bounded, posting-level audit hypotheses using only visible OCR."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Any, Iterable

from finrecon.evidence import DocumentEvidence, PacketEvidence, number
from finrecon.events import identify_event


@dataclass(frozen=True)
class PostingEvidence:
    action: str
    owner: str
    documents: tuple[str, ...]
    debit: str
    credit: str
    amount: Decimal
    basis: str
    alternate_origins: tuple[str, ...] = ()

    @property
    def origins(self) -> frozenset[str]:
        return frozenset((self.owner, *self.alternate_origins))

    def to_entry(self) -> dict[str, Any]:
        return {"doc_refs": list(self.documents), "debit_account": self.debit,
                "credit_account": self.credit, "amount": float(self.amount)}


def _name(doc: DocumentEvidence, field: str) -> str:
    return " ".join((doc.field(field) or "").casefold().split())


def _unique(list_: list[DocumentEvidence]) -> DocumentEvidence | None:
    return list_[0] if len(list_) == 1 else None


def _goods_receipt(invoice: DocumentEvidence, packet: PacketEvidence) -> PostingEvidence | None:
    reference = _name(invoice, "Goods Receipt Ref")
    supplier = _name(invoice, "Supplier")
    amount = invoice.amount("Subtotal" if invoice.field("Subtotal") else "Total")
    if not reference or not supplier or amount is None or amount <= 0:
        return None
    receipt = _unique([doc for doc in packet.by_reference.get(reference.upper(), ())
                       if doc.kind == "goods_receipt_note" and _name(doc, "GRN Number") == reference
                       and _name(doc, "Supplier") == supplier])
    if receipt is None:
        return None
    quantities, costs = receipt.column("Quantity"), receipt.column("Unit Cost")
    if not quantities or len(quantities) != len(costs) or sum(q * c for q, c in zip(quantities, costs)) != amount:
        return None
    return PostingEvidence("received_goods_billed", invoice.doc_id, (receipt.doc_id, invoice.doc_id),
                           "Inventory", "Accounts Payable", amount,
                           "Supplier and receipt reference agree. The received quantities × unit costs equal the invoice basis.",
                           (receipt.doc_id,))


def inventory_rollforward_proofs(packet: PacketEvidence) -> Iterable[PostingEvidence]:
    candidates: dict[Decimal, list[DocumentEvidence]] = {}
    for count in packet.by_type.get("stock_count_sheet", ()):
        book, physical, costs = (count.column(label) for label in ("System Qty", "Counted Qty", "Unit Cost"))
        if not book or len(book) != len(physical) or len(book) != len(costs):
            continue
        if any(a < b or c <= 0 for a, b, c in zip(book, physical, costs)):
            continue
        amount = sum((a - b) * c for a, b, c in zip(book, physical, costs))
        if amount > 0:
            candidates.setdefault(amount, []).append(count)
    rollforwards = packet.by_type.get("inventory_rollforward", ())
    for roll in rollforwards:
        amount = roll.amount("Write Down")
        count = _unique(candidates.get(amount, [])) if amount is not None else None
        if not count or sum(doc.amount("Write Down") == amount for doc in rollforwards) != 1:
            continue
        count_id = re.fullmatch(r"count-([a-z0-9-]+)", _name(count, "Sheet ID"))
        roll_id = re.fullmatch(r"invroll-([a-z0-9-]+)", _name(roll, "Rollforward ID"))
        if not count_id or not roll_id or count_id[1] != roll_id[1]:
            continue
        yield PostingEvidence("inventory_shortage", count.doc_id, (count.doc_id, roll.doc_id),
                              "Inventory Shrinkage Expense", "Inventory", amount,
                              "Physical shortage × unit cost agrees uniquely with the inventory rollforward write down.",
                              (roll.doc_id,))


def _accrual_memos(packet: PacketEvidence, allowed: set[str]) -> Iterable[PostingEvidence]:
    for doc in packet.by_type.get("service_period_memo", ()):
        if _name(doc, "Subject") != "month-end expense accrual":
            continue
        text = _name(doc, "Narrative").rstrip(".")
        match = re.fullmatch(r"accrue unpaid (.+ expense) incurred before (?:the )?period end", text)
        amount = doc.amount("Recognized Amount")
        if not match or amount is None or amount <= 0:
            continue
        debit = next((account for account in allowed if account.casefold() == match[1]), None)
        if debit:
            yield PostingEvidence("unpaid_period_expense", doc.doc_id, (doc.doc_id,), debit,
                                  "Accrued Expenses", amount,
                                  "The memo explicitly names an unpaid expense and states the period-end recognized amount.")


def _loan_activity(packet: PacketEvidence) -> Iterable[PostingEvidence]:
    fields = ("Opening Principal", "Draw Amount", "Principal Paid", "Interest Paid", "Ending Principal")
    for doc in packet.by_type.get("loan_statement", ()):
        opening, draw, paid, interest, closing = (doc.amount(label) for label in fields)
        if not doc.field("Loan Number") or any(value is None or value < 0 for value in (opening, draw, paid, interest, closing)):
            continue
        if opening + draw - paid != closing:
            continue
        for label, value, debit, credit in (
            ("loan_draw", draw, "Cash", "Loans Payable"),
            ("loan_principal_paid", paid, "Loans Payable", "Cash"),
            ("loan_interest_paid", interest, "Interest Expense", "Cash"),
        ):
            if value > 0:
                yield PostingEvidence(label, doc.doc_id, (doc.doc_id,), debit, credit, value,
                                      "The period's lender statement names this movement and its principal rollforward balances.")


def enumerate_postings(record: Any, packet: PacketEvidence) -> list[PostingEvidence]:
    """Read unposted business actions without consulting the generated journal."""
    currency = record.metadata.get("functional_currency_code") or record.metadata.get("currency_code", "")
    allowed = set(record.allowed_accounts)
    proposals = [*_accrual_memos(packet, allowed), *_loan_activity(packet), *inventory_rollforward_proofs(packet)]
    for source in packet.documents:
        if source.kind == "supplier_invoice":
            if purchase := _goods_receipt(source, packet):
                proposals.append(purchase)
        event = identify_event(source, packet, currency)
        if event is None:
            continue
        # Only routes that describe an unambiguously scoped posting component qualify.
        # An order form, bank record or batch can be relevant without owning every row.
        refs = (source.doc_id, *(doc.doc_id for doc in event.evidence))
        for index, (debit, credit, amount) in enumerate(event.rows):
            if amount > 0:
                proposals.append(PostingEvidence(f"{source.kind}:{index + 1}", source.doc_id, refs,
                                                 debit, credit, amount,
                                                 "The linked documents support this component of the accounting event.",
                                                 event.owned))
    return [proof for proof in proposals if {proof.debit, proof.credit} <= allowed]


def entry_amount(entry: dict[str, Any]) -> Decimal | None:
    return number(str(entry.get("amount", "")))
