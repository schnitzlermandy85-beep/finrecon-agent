"""Connect billing proposals to the business event that owns the posting."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from finrecon.evidence import DocumentEvidence, PacketEvidence, number


@dataclass(frozen=True)
class JobBilling:
    work_order: str
    invoice: str
    amount: Decimal

    @property
    def documents(self) -> tuple[str, str]:
        return self.work_order, self.invoice


def _customer(doc: DocumentEvidence) -> str:
    return " ".join((doc.field("Customer") or "").casefold().split())


def _same_job(order: DocumentEvidence, invoice: DocumentEvidence) -> bool:
    order_number = (order.field("Work Order Number") or "").strip().upper()
    explicit_refs = {(invoice.field(label) or "").strip().upper()
                     for label in ("Work Order Number", "Work Order Ref", "Work Order Reference")}
    explicit_refs.discard("")
    if explicit_refs:
        return explicit_refs == {order_number}
    # The OCR schema prefixes the same job identifier according to each document's role.
    work_key = re.fullmatch(r"WO-([A-Z0-9-]+)", order_number)
    invoice_key = re.fullmatch(r"JOB-([A-Z0-9-]+)", (invoice.field("Job Code") or "").strip().upper())
    return bool(work_key and invoice_key and work_key[1] == invoice_key[1])


class WorkOrderOwnership:
    """Match unambiguous billing documents and emit the receivable once per event."""

    def __init__(self, packet: PacketEvidence) -> None:
        orders: dict[tuple[str, Decimal], list[DocumentEvidence]] = defaultdict(list)
        invoices: dict[tuple[str, Decimal], list[DocumentEvidence]] = defaultdict(list)
        for doc in packet.by_type.get("work_order", ()):
            party, amount = _customer(doc), doc.amount("Approved Amount")
            if party and amount is not None and amount > 0:
                orders[party, amount].append(doc)
        for doc in packet.by_type.get("customer_invoice", ()):
            party = _customer(doc)
            amount = doc.amount("Subtotal" if doc.field("Subtotal") else "Total")
            if party and amount is not None and amount > 0:
                invoices[party, amount].append(doc)

        self.by_source: dict[str, JobBilling] = {}
        self.by_proven_source: dict[str, JobBilling] = {}
        for key, work_orders in orders.items():
            bills = invoices.get(key, [])
            job_bills = [bill for bill in bills if bill.field("Job Code")]
            if len(work_orders) == len(job_bills) == 1:
                event = JobBilling(work_orders[0].doc_id, job_bills[0].doc_id, key[1])
                for doc_id in event.documents:
                    self.by_source[doc_id] = event
            candidates: dict[str, list[JobBilling]] = defaultdict(list)
            for order in work_orders:
                for invoice in bills:
                    if _same_job(order, invoice):
                        event = JobBilling(order.doc_id, invoice.doc_id, key[1])
                        for doc_id in event.documents:
                            candidates[doc_id].append(event)
            for doc_id, events in candidates.items():
                if len(events) == 1 and all(len(candidates[ref]) == 1 for ref in events[0].documents):
                    self.by_proven_source[doc_id] = events[0]

    def billing(self, source: str, amount: Decimal) -> JobBilling | None:
        event = self.by_proven_source.get(source) or self.by_source.get(source)
        return event if event and event.amount == amount else None

    def assign(self, entries: list[dict[str, Any]], sources: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        proposals: dict[JobBilling, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        for index, (entry, source) in enumerate(zip(entries, sources, strict=True)):
            if (entry["debit_account"], entry["credit_account"]) != ("Accounts Receivable", "Service Revenue"):
                continue
            amount = number(str(entry["amount"]))
            event = self.by_proven_source.get(source)
            if event and amount == event.amount:
                proposals[event][source].append(index)

        dropped = set()
        changes = []
        for event, by_source in proposals.items():
            order_rows = by_source.get(event.work_order, [])
            invoice_rows = by_source.get(event.invoice, [])
            # With no invoice proposal the work order can still cover the event.
            if len(order_rows) != 1 or len(invoice_rows) != 1:
                continue
            dropped.add(order_rows[0])
            changes.append({"event_documents": event.documents, "owner": event.invoice,
                            "kept_index": invoice_rows[0], "dropped_index": order_rows[0]})
        kept = [entry for index, entry in enumerate(entries) if index not in dropped]
        return kept, changes
