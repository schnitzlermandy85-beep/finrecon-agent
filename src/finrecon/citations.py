"""Resolve posting-level evidence from visible packet fields and document roles."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from finrecon.evidence import DocumentEvidence, PacketEvidence, number


INVOICE_AMOUNTS = ("Total", "Subtotal", "Tax Amount", "CGST Amount", "SGST Amount", "IGST Amount")
CONTEXT_ONLY = frozenset({"bank_statement", "vendor_statement", "secondary_copy"})


def _unique(documents: Iterable[DocumentEvidence]) -> DocumentEvidence | None:
    candidates = iter(documents)
    first = next(candidates, None)
    return first if next(candidates, None) is None else None


def _party(doc: DocumentEvidence, label: str) -> str:
    return " ".join((doc.field(label) or "").casefold().split())


def _has_amount(doc: DocumentEvidence, amount: Decimal, labels: tuple[str, ...]) -> bool:
    return any(doc.amount(label) == amount for label in labels)


class CitationResolver:
    """Keep the assembled posting intact and replace references only with a supported set."""

    def __init__(self, packet: PacketEvidence) -> None:
        self.packet = packet
        self.documents = {doc.doc_id: doc for doc in packet.documents}

    def _linked(self, kind: str, field: str, value: str | None) -> DocumentEvidence | None:
        if not value:
            return None
        return _unique(doc for doc in self.packet.by_reference.get(value.upper(), ())
                       if doc.kind == kind and _party(doc, field) == value.strip().casefold())

    def _field_job(self, source: DocumentEvidence, amount: Decimal) -> tuple[str, ...] | None:
        customer = _party(source, "Customer")
        if not customer:
            return None
        order = _unique(doc for doc in self.packet.by_type.get("work_order", ())
                        if _party(doc, "Customer") == customer and doc.amount("Approved Amount") == amount)
        invoice = _unique(doc for doc in self.packet.by_type.get("customer_invoice", ())
                          if _party(doc, "Customer") == customer and doc.field("Job Code")
                          and (doc.amount("Subtotal") if doc.field("Subtotal") else doc.amount("Total")) == amount)
        if order and invoice and source.doc_id in {order.doc_id, invoice.doc_id}:
            return (order.doc_id, invoice.doc_id)
        return None

    def _material_issue(self, cited: list[DocumentEvidence], amount: Decimal) -> tuple[str, ...] | None:
        issue = _unique(doc for doc in cited if doc.kind == "material_requisition_slip"
                        and doc.amount("Issue Value") == amount)
        if not issue:
            return None
        batch = self._linked("production_batch_sheet", "Batch ID", issue.field("Batch ID"))
        material = _party(issue, "Material")
        quantity = issue.amount("Quantity Issued")
        if not batch or not material or quantity is None or quantity <= 0:
            return None
        invoice = _unique(doc for doc in self.packet.by_type.get("supplier_invoice", ())
                          if any(
                              f"description {material}" in (cell.casefold() for cell in row)
                              and any(cell.startswith("Quantity ") and (purchased := number(cell[9:])) is not None
                                      and purchased >= quantity for cell in row)
                              for row in doc.rows
                          ))
        return (issue.doc_id, batch.doc_id, invoice.doc_id) if invoice else None

    def _goods_purchase(self, source: DocumentEvidence, amount: Decimal) -> tuple[str, ...] | None:
        if source.kind == "supplier_invoice":
            invoice = source
            receipt = self._linked("goods_receipt_note", "GRN Number", invoice.field("Goods Receipt Ref"))
        else:
            receipt = source
            invoice = self._linked("supplier_invoice", "Goods Receipt Ref", receipt.field("GRN Number"))
        if not receipt or not invoice or not _party(invoice, "Supplier"):
            return None
        if _party(invoice, "Supplier") == _party(receipt, "Supplier") and _has_amount(invoice, amount, ("Total", "Subtotal")):
            return (receipt.doc_id, invoice.doc_id)
        return None

    def _primary_proves_amount(self, source: DocumentEvidence, debit: str, credit: str,
                               amount: Decimal) -> frozenset[str]:
        if source.kind in {"expense_receipt", "fuel_receipt"} and credit == "Cash":
            if _has_amount(source, amount, ("Total", "Amount")):
                return CONTEXT_ONLY
        if source.kind == "equipment_invoice" and debit == "Equipment" and credit == "Cash":
            if _has_amount(source, amount, ("Paid Cash", "Cash Paid")) or (
                source.amount("Financed Amount") in (None, Decimal(0)) and source.amount("Total") == amount
            ):
                return CONTEXT_ONLY
        if source.kind == "direct_labor_record" and (debit, credit) == ("Work In Process", "Cash"):
            if source.amount("Labor Cash Paid") == amount:
                return CONTEXT_ONLY
        if source.kind in {"supplier_invoice", "vendor_invoice"} and credit == "Accounts Payable":
            if _has_amount(source, amount, INVOICE_AMOUNTS):
                return CONTEXT_ONLY | {"payment_advice"}
        if source.kind in {"patient_invoice", "customer_invoice"} and debit == "Accounts Receivable":
            if _has_amount(source, amount, INVOICE_AMOUNTS):
                return CONTEXT_ONLY
        return frozenset()

    def resolve(self, posting: dict[str, Any]) -> tuple[tuple[str, ...], str | None]:
        refs = tuple(posting["doc_refs"])
        if not refs or any(ref not in self.documents for ref in refs):
            return refs, None
        cited = [self.documents[ref] for ref in refs]
        source = cited[0]
        debit, credit = posting["debit_account"], posting["credit_account"]
        amount = number(str(posting["amount"]))
        if amount is None or amount <= 0:
            return refs, None
        proved, reason = None, None
        if (debit, credit) == ("Accounts Receivable", "Service Revenue") and source.kind in {"work_order", "customer_invoice"}:
            proved, reason = self._field_job(source, amount), "work_order_and_invoice"
        elif (debit, credit) == ("Work In Process", "Raw Materials Inventory"):
            proved, reason = self._material_issue(cited, amount), "material_issue_and_purchase"
        elif (debit, credit) == ("Inventory", "Accounts Payable") and source.kind in {"goods_receipt_note", "supplier_invoice"}:
            proved, reason = self._goods_purchase(source, amount), "receipt_and_supplier_invoice"
        elif source.kind == "customer_invoice" and (
            (debit == "Accounts Receivable" and credit in {"Sales Revenue", "Sales Tax Payable"}
             and _has_amount(source, amount, INVOICE_AMOUNTS))
            or (debit, credit) == ("Cost of Goods Sold", "Finished Goods Inventory")
        ):
            transfer = self._linked("finished_goods_transfer_note", "Transfer Number", source.field("Contract Ref"))
            if transfer and (debit != "Cost of Goods Sold" or transfer.amount("Transfer Value") == amount):
                proved, reason = (source.doc_id, transfer.doc_id), "manufacturing_sale_and_transfer"
        if proved:
            return (proved, reason) if set(proved) != set(refs) else (refs, None)
        excluded = self._primary_proves_amount(source, debit, credit, amount)
        kept = tuple(doc.doc_id for doc in cited if doc.kind not in excluded)
        return (kept, "source_establishes_posting") if kept != refs else (refs, None)
