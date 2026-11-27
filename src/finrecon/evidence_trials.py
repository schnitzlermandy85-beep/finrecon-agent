"""Apply narrowly evidenced journal changes for frozen-answer experiments."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterator

from finrecon.audit_evidence import PostingEvidence, entry_amount
from finrecon.evidence import DocumentEvidence, PacketEvidence
from finrecon.payment_allocation import amount_fields, read_amount
from finrecon.settlement_proof import _currency_matches


def _field(doc: DocumentEvidence, label: str) -> str:
    return " ".join((doc.field(label) or "").casefold().split())


def _money(doc: DocumentEvidence, label: str, currency: str) -> Decimal | None:
    values = amount_fields(doc, label)
    if len(values) != 1 or values[0].amount is None or not _currency_matches(values[0].currency, currency):
        return None
    return Decimal(values[0].amount)


def _currency(record: Any) -> str:
    return (record.metadata.get("functional_currency_code") or record.metadata.get("currency_code") or "").upper()


def purchase_proofs(record: Any, packet: PacketEvidence) -> Iterator[PostingEvidence]:
    """Prove straightforward local invoices with an explicit expense classification."""
    currency = _currency(record)
    accounts = {name.casefold(): name for name in record.allowed_accounts}
    if not currency or "accounts payable" not in accounts:
        return
    invoices = [*packet.by_type["supplier_invoice"], *packet.by_type["vendor_invoice"]]
    numbers = Counter(_field(doc, "Invoice Number") for doc in invoices)
    canceled = {_field(doc, label) for doc in packet.by_type["cancellation_note"]
                for label in ("Withdrawn Reference", "Replacement Reference")}
    for doc in invoices:
        number = _field(doc, "Invoice Number")
        purchase_shape = doc.kind == "supplier_invoice"
        debit = accounts.get(_field(doc, "Expense Category" if purchase_shape else "Expense Label"))
        party = _field(doc, "Supplier" if purchase_shape else "Vendor")
        if (not number or numbers[number] != 1 or number in canceled or not party
                or not debit or debit == "Accounts Payable" or _field(doc, "Currency").upper() != currency):
            continue
        # Leave tax, credits, receipt ownership and foreign currency to their own routes.
        if any(doc.fields.get(label) for label in ("goods receipt ref", "tax amount", "tax rate", "tax label",
                                                    "cgst amount", "sgst amount", "igst amount", "exchange rate",
                                                    "foreign currency", "credit note number", "original invoice")):
            continue
        total = _money(doc, "Total", currency)
        if total is None or total <= 0 or (doc.fields.get("subtotal") and _money(doc, "Subtotal", currency) != total):
            continue
        rows = []
        for row in doc.rows:
            amounts = [read_amount(cell[7:]) for cell in row if cell.lower().startswith("amount ")]
            if len(amounts) != 1 or amounts[0][0] is None or not _currency_matches(amounts[0][1], currency):
                break
            rows.append(amounts[0][0])
        if rows and len(rows) == len(doc.rows) and sum(rows) == total:
            yield PostingEvidence("supplier_invoice_payable", doc.doc_id, (doc.doc_id,), debit, "Accounts Payable",
                                  total, "Explicit debit classification and complete invoice lines reconcile to total.")


@dataclass(frozen=True)
class BatchAction:
    proof: PostingEvidence
    context: frozenset[str]


def manufacturing_proofs(record: Any, packet: PacketEvidence) -> Iterator[BatchAction]:
    kinds = {
        "direct_labor_record": ("labor_paid", "Work In Process", "Cash", "Labor Cash Paid", "Labor Value"),
        "overhead_accrual_memo": ("overhead_accrual", "Work In Process", "Accrued Expenses",
                                 "Accrued Overhead", "Overhead Value"),
        "finished_goods_transfer_note": ("finished_transfer", "Finished Goods Inventory", "Work In Process",
                                         "Transfer Value", "Transfer Value"),
    }
    groups = defaultdict(lambda: defaultdict(list))
    for kind in (*kinds, "production_batch_sheet", "material_requisition_slip"):
        for doc in packet.by_type[kind]:
            if batch := _field(doc, "Batch ID"):
                groups[batch][kind].append(doc)
    currency = _currency(record)
    accounts = set(record.allowed_accounts)
    if not currency:
        return
    for group in groups.values():
        if len(group["production_batch_sheet"]) != 1:
            continue
        batch = group["production_batch_sheet"][0]
        context = frozenset(d.doc_id for docs in group.values() for d in docs)
        for kind, (action, debit, credit, label, corroboration) in kinds.items():
            if len(group[kind]) != 1 or not {debit, credit} <= accounts:
                continue
            source = group[kind][0]
            if not _field(source, "Product") or _field(source, "Product") != _field(batch, "Product"):
                continue
            if kind == "finished_goods_transfer_note" and not _field(source, "Transfer Number"):
                continue
            amount = _money(source, label, currency)
            if amount is not None and amount > 0 and amount == _money(source, corroboration, currency):
                yield BatchAction(PostingEvidence(action, source.doc_id, (source.doc_id, batch.doc_id),
                                                  debit, credit, amount,
                                                  "Primary document identifies the manufacturing action and batch."),
                                  context)


@dataclass(frozen=True)
class EvidenceChange:
    proof: PostingEvidence
    removed: tuple[int, ...]
    add: bool = False

    def apply(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        updated = [row for i, row in enumerate(entries) if i not in self.removed]
        if self.add:
            updated.insert(self.removed[0] if self.removed else len(updated), self.proof.to_entry())
        return updated


def _exact(row: dict, proof: PostingEvidence) -> bool:
    return ((row["debit_account"], row["credit_account"]) == (proof.debit, proof.credit)
            and entry_amount(row) == proof.amount and set(row["doc_refs"]) == set(proof.documents))


def purchase_change(proof: PostingEvidence, entries: list[dict[str, Any]]) -> EvidenceChange | None:
    rows = [i for i, row in enumerate(entries) if row["credit_account"] == proof.credit and proof.owner in row["doc_refs"]]
    if any(set(entries[i]["doc_refs"]) != {proof.owner} for i in rows):
        return None
    exact = [i for i in rows if _exact(entries[i], proof)]
    if exact:
        extras = tuple(i for i in rows if i != exact[0])
        return EvidenceChange(proof, extras) if extras else None
    return EvidenceChange(proof, tuple(rows), add=True)


def manufacturing_change(action: BatchAction, entries: list[dict[str, Any]]) -> EvidenceChange | None:
    proof = action.proof
    keep = next((i for i, row in enumerate(entries) if _exact(row, proof)), None)
    if keep is None:
        return None
    remove = []
    for i, row in enumerate(entries):
        refs = set(row["doc_refs"])
        if (i != keep and set(proof.documents) <= refs <= action.context
                and (row["debit_account"], row["credit_account"]) == (proof.debit, proof.credit)
                and entry_amount(row) == proof.amount
                and all((row.get(field) or "") == (entries[keep].get(field) or "") for field in ("posting_date", "label"))):
            remove.append(i)
    return EvidenceChange(proof, tuple(remove)) if remove else None


def release_manufacturing(
    record: Any, packet: PacketEvidence, entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    removals = []
    for action in manufacturing_proofs(record, packet):
        if change := manufacturing_change(action, entries):
            removals.extend({"action": action.proof.action, "evidence": action.proof.documents,
                             "entry": entries[i]} for i in change.removed)
            entries = change.apply(entries)
    return entries, removals
