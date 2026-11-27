"""Prove a bank receipt and its invoice allocations before projecting journal entries."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

from finrecon.evidence import DocumentEvidence, PacketEvidence
from finrecon.payment_allocation import AllocationCheck, AmountEvidence, CheckState, SourceLine, amount_fields, read_amount

PAYMENT_ACCOUNTS = ("Cash", "Accounts Receivable")
_BULLET = re.compile(r"^\s*-\s+")
_REFERENCE = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", re.I)
_CURRENCIES = {"$": {"AUD", "CAD", "HKD", "NZD", "SGD", "USD"}, "€": {"EUR"}, "£": {"GBP"},
               "¥": {"CNY", "JPY"}, "₹": {"INR"}}


@dataclass(frozen=True)
class AllocationProof:
    invoice: str
    invoice_limit: AmountEvidence
    allocated: AmountEvidence


@dataclass(frozen=True)
class ReceiptProof:
    advice: str
    currency: str
    bank: AmountEvidence
    advice_total: AmountEvidence
    allocations: tuple[AllocationProof, ...]
    unallocated: str

    @property
    def key(self) -> tuple[str, int]:
        return self.bank.source.document, self.bank.source.start_line

    def accepts(self, proposal: Any) -> AllocationProof | None:
        """Accept only the amount and complete citation pair proven for one allocation."""
        if not isinstance(proposal, dict) or (proposal.get("debit_account"), proposal.get("credit_account")) != PAYMENT_ACCOUNTS:
            return None
        refs = proposal.get("doc_refs")
        if not isinstance(refs, list) or len(refs) != 2 or not all(isinstance(ref, str) for ref in refs):
            return None
        value, currency = read_amount(str(proposal.get("amount", "")))
        if value is None or not _currency_matches(currency, self.currency):
            return None
        return next((part for part in self.allocations if set(refs) == {self.advice, part.invoice}
                     and value == Decimal(part.allocated.amount)), None)

    def entries(self) -> list[dict[str, Any]]:
        return [{"debit_account": PAYMENT_ACCOUNTS[0], "credit_account": PAYMENT_ACCOUNTS[1],
                 "amount": float(Decimal(part.allocated.amount)), "doc_refs": [self.advice, part.invoice]}
                for part in self.allocations]


@dataclass
class SettlementPlan:
    verified: dict[str, ReceiptProof]
    held: dict[str, str]
    invoice_sources: frozenset[str] = frozenset()
    distinct_receipt_sources: frozenset[str] = frozenset()

    def to_dict(self) -> dict:
        return {"verified": {key: asdict(proof) for key, proof in self.verified.items()}, "held": self.held}

    def merge(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self.finalize(entries)[0]

    def finalize(self, entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Verify the accounting action at release, irrespective of the proposing document."""
        merged = []
        rejected = []
        seen = set()
        controlled = self.invoice_sources | self.held.keys() | self.verified.keys()
        for entry in entries:
            if (entry.get("debit_account"), entry.get("credit_account")) != PAYMENT_ACCOUNTS:
                merged.append(entry)
                continue
            refs = set(entry.get("doc_refs", ()))
            sources = refs & self.verified.keys()
            if not sources:
                if not refs.intersection(controlled) and (
                    refs.intersection(self.distinct_receipt_sources) or not controlled
                ):
                    merged.append(entry)
                else:
                    rejected.append({"entry": entry, "reason": "invoice_collection_has_no_verified_allocation"})
                continue
            if len(sources) != 1:
                rejected.append({"entry": entry, "reason": "multiple_verified_receipt_claims"})
                continue
            proof = self.verified[next(iter(sources))]
            if part := proof.accepts(entry):
                identity = proof.key, part.invoice
                if identity not in seen:
                    seen.add(identity)
                    merged.append(entry)
                else:
                    rejected.append({"entry": entry, "reason": "duplicate_verified_allocation"})
            else:
                rejected.append({"entry": entry, "reason": "amount_or_citations_disagree_with_verified_allocation"})
        for proof in self.verified.values():
            for part, entry in zip(proof.allocations, proof.entries(), strict=True):
                if (proof.key, part.invoice) not in seen:
                    merged.append(entry)
        return merged, rejected


def _field(doc: DocumentEvidence, label: str) -> str:
    return " ".join((doc.field(label) or "").upper().split())


def _currency_matches(mark: str | None, currency: str) -> bool:
    return not mark or currency in _CURRENCIES.get(mark, {mark})


def _one_amount(values: tuple[AmountEvidence, ...], currency: str) -> AmountEvidence | None:
    if (not values or any(v.amount is None or not _currency_matches(v.currency, currency) for v in values)
            or len({Decimal(v.amount) for v in values}) != 1):
        return None
    return values[0]


def _bank_rows(packet: PacketEvidence, currency: str) -> dict[str, list[AmountEvidence]]:
    movements = defaultdict(list)
    for doc in packet.by_type["bank_statement"]:
        if _field(doc, "Statement Currency") != currency:
            continue
        lines = (doc.raw_text or doc.text).splitlines()
        for i, line in enumerate(lines):
            if not _BULLET.match(line):
                continue
            j = i + 1
            while j < len(lines) and lines[j].strip() and not _BULLET.match(lines[j]):
                j += 1
            text = unicodedata.normalize("NFKC", " ".join(lines[i:j]))
            cells = [" ".join(c.split()) for c in text.split("|")]
            names = [c[len("Description "):].upper() for c in cells if c.casefold().startswith("description ")]
            amounts = [c[len("Amount "):] for c in cells if c.casefold().startswith("amount ")]
            if len(names) != 1 or len(amounts) != 1 or "CUSTOMER SETTLEMENT " not in names[0]:
                continue
            amount, mark = read_amount(amounts[0])
            if amount is not None and _currency_matches(mark, currency):
                movements[names[0]].append(AmountEvidence(
                    "Bank Amount", str(amount), mark, SourceLine(doc.doc_id, i + 1, j, "\n".join(lines[i:j])),
                ))
    return movements


def plan_settlements(record: Any, packet: PacketEvidence, checks: list[AllocationCheck]) -> SettlementPlan:
    currency = (record.metadata.get("functional_currency_code") or record.metadata.get("currency_code") or "").upper()
    plan = SettlementPlan({}, {})
    if not set(PAYMENT_ACCOUNTS) <= set(record.allowed_accounts):
        return plan
    by_invoice = defaultdict(list)
    for doc in packet.by_type["customer_invoice"]:
        by_invoice[_field(doc, "Invoice Number"), _field(doc, "Customer")].append(doc)
    plan.invoice_sources = frozenset(doc.doc_id for doc in packet.by_type["customer_invoice"]
                                     if not doc.field("Foreign Currency") and not doc.field("Exchange Rate")
                                     and (not currency or _field(doc, "Currency") in {"", currency}))
    invoice_references = {key for key, _ in by_invoice if key}
    rent_references = {_field(doc, "Roll Number") for doc in packet.by_type["rent_roll"]}
    plan.distinct_receipt_sources = frozenset(
        [doc.doc_id for kind in ("rent_roll", "copay_receipt", "insurer_remittance", "patient_invoice")
         for doc in packet.by_type[kind]]
        + [doc.doc_id for doc in packet.by_type["payment_advice"]
           if _field(doc, "Payment For") == "FOREIGN-CURRENCY RECEIVABLE SETTLEMENT"
           or _field(doc, "Reference") in rent_references - invoice_references]
    )
    bank = _bank_rows(packet, currency) if currency else {}
    check_by_doc = {check.document: check for check in checks}
    for advice in packet.by_type["payment_advice"]:
        payment_for = _field(advice, "Payment For")
        combined = payment_for == "COMBINED SETTLEMENT AGAINST SEVERAL INVOICES"
        if payment_for != "CUSTOMER SETTLEMENT" and not combined:
            continue
        reference = _field(advice, "Advice Number" if combined else "Reference")
        if reference and not combined and reference in rent_references - invoice_references:
            continue
        if not currency:
            plan.held[advice.doc_id] = "functional_currency_unverified"
            continue
        check = check_by_doc.get(advice.doc_id)
        if (combined and (not check or check.state != CheckState.PASS)) or (not combined and check):
            plan.held[advice.doc_id] = "allocation_advice_not_verified"
            continue
        party = _field(advice, "Counterparty")
        expected = _one_amount(amount_fields(advice, "Amount", "Payment Amount"), currency)
        if (not reference or not _REFERENCE.fullmatch(reference) or not party or expected is None
                or _field(advice, "Currency") not in {"", currency}
                or advice.field("Exchange Rate") or advice.field("Source Amount")):
            plan.held[advice.doc_id] = "payment_amount_reference_or_currency_unverified"
            continue
        key = ("COMBINED " if combined else "") + "CUSTOMER SETTLEMENT " + reference
        moves = bank.get(key, [])
        if len(moves) != 1 or Decimal(moves[0].amount) != Decimal(expected.amount) or Decimal(expected.amount) <= 0:
            plan.held[advice.doc_id] = "bank_receipt_missing_ambiguous_or_amount_mismatch"
            continue
        allocations = [(e.reference.upper(), e) for e in check.operands if e.reference] if check else [(reference, expected)]
        parts = []
        for invoice_ref, item in allocations:
            invoices = by_invoice.get((invoice_ref, party), [])
            if len(invoices) != 1 or not _currency_matches(item.currency, currency) or item.amount is None:
                break
            invoice = invoices[0]
            stated_open = amount_fields(invoice, "Outstanding Amount", "Open Balance", "Amount Due")
            limit = _one_amount(stated_open or amount_fields(invoice, "Total"), currency)
            if (not limit or not 0 < Decimal(item.amount) <= Decimal(limit.amount)
                    or _field(invoice, "Currency") not in {"", currency}
                    or invoice.field("Exchange Rate") or invoice.field("Foreign Currency")):
                break
            parts.append(AllocationProof(invoice.doc_id, limit, item))
        remainder = Decimal(check.unallocated) if check else Decimal(0)
        if (not parts or len(parts) != len(allocations)
                or sum((Decimal(p.allocated.amount) for p in parts), remainder) != Decimal(expected.amount)):
            plan.held[advice.doc_id] = "invoice_or_allocated_amount_unverified"
            continue
        plan.verified[advice.doc_id] = ReceiptProof(advice.doc_id, currency, moves[0], expected, tuple(parts), str(remainder))

    movement_claims = Counter(proof.key for proof in plan.verified.values())
    invoice_claims = defaultdict(list)
    for proof in plan.verified.values():
        for part in proof.allocations:
            invoice_claims[part.invoice].append(part)
    overallocated = {invoice for invoice, claims in invoice_claims.items()
                     if sum(Decimal(p.allocated.amount) for p in claims) > Decimal(claims[0].invoice_limit.amount)}
    for key, proof in list(plan.verified.items()):
        if movement_claims[proof.key] != 1 or any(part.invoice in overallocated for part in proof.allocations):
            plan.held[key] = "duplicate_receipt_claim_or_total_over_invoice_limit"
            del plan.verified[key]
    return plan
