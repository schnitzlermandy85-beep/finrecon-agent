"""Deterministic checks behind the final review and its release decision."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from finrecon.evidence import PacketEvidence
from finrecon.guards import EMPTY_BALANCE_SHEET
from finrecon.invariants import FORMULAS, IDENTITIES, LINKS, purchase_tax_sources
from finrecon.journal import INVOICE_TYPES, JournalPlan
from finrecon.source_checks import EvidenceState, SourceCheck, monetary_amount
from finrecon.tools import check_ledger

CENT = Decimal("0.01")
_FORMULA_FIELDS = {
    "asset_disposal_notice": ("Proceeds Amount", "Net Book Value", "Gain Loss Amount"),
    "exchange_rate_notice": ("Source Amount", "Exchange Rate", "Functional Amount"),
    "fx_remeasurement_memo": ("Source Amount", "Closing Rate", "Remeasured Amount"),
    "performance_obligation_schedule": ("Transaction Price", "Allocation Total",
                                        "Released This Period", "Ending Deferred"),
}
_DOCUMENT_LINKS = {
    "secondary_copy": ("Source Reference", "Invoice Number", INVOICE_TYPES, "Total", "Total"),
    "reclassification_memo": ("Original Reference", "Receipt Number", {"expense_receipt"}, "Amount", "Total"),
}
_BANK_ACCOUNTS = {"Operating Account": "Cash", "Reserve Account": "Reserve Cash"}
_CONTROL_ACCOUNTS = {"Accounts Receivable", "Accounts Payable"}


def _check(doc: str, code: str, state: str, missing: tuple[str, ...] = (), **evidence: Any) -> dict:
    return {"document": doc, "check": code, "state": state, "missing": list(missing), **evidence}


def inspect_purchase_tax_links(packet: PacketEvidence) -> list[dict]:
    checks = []
    for doc in packet.by_type["tax_regime_notice"]:
        matches = purchase_tax_sources(doc, packet)
        if matches is None:
            continue
        missing = () if len(matches) == 1 else ("unique supplier invoice for the purchase-tax notice",)
        problem = LINKS[doc.kind](doc, packet) if not missing else None
        checks.append(_check(doc.doc_id, "purchase_tax_source_link",
                             "needs_review" if missing else "conflict" if problem else "pass", missing,
                             related_documents=[item.doc_id for item in matches],
                             finding=problem.to_dict() if problem else None))
    return checks


def inspect_packet(packet: PacketEvidence, source: tuple[SourceCheck, ...],
                   accepted: set[str], *, resolved_transfers: set[str] | None = None) -> list[dict]:
    """Account for checks even when the draft is empty or cites no related documents."""
    checks = [_check(c.document_id, c.code,
                     "needs_review" if c.state is EvidenceState.CONFLICT and c.document_id not in accepted else c.state,
                     tuple(dict.fromkeys(p.field for p in c.operands if p.amount is None)),
                     operands=[asdict(p) for p in c.operands], expected=c.expected, observed=c.observed)
              for c in source]
    source_keys = {(c.document_id, c.code) for c in source}
    for doc in packet.documents:
        for identity in IDENTITIES.get(doc.kind, ()):
            if (doc.doc_id, identity.code) in source_keys or doc.kind == "payment_advice":
                continue
            missing = identity.missing_operands(doc)
            problem = identity.evaluate(doc) if not missing else None
            checks.append(_check(doc.doc_id, identity.code,
                                 "needs_review" if missing else "conflict" if problem else "pass", missing,
                                 finding=problem.to_dict() if problem else None))
        fields = _FORMULA_FIELDS.get(doc.kind)
        if doc.kind == "payment_advice" and any(doc.field(x) for x in ("Source Amount", "Exchange Rate", "FX Difference")):
            fields = ("Source Amount", "Exchange Rate", "Functional Amount", "FX Difference")
        if fields:
            missing = tuple(field for field in fields if doc.amount(field) is None)
            if doc.kind == "performance_obligation_schedule":
                missing += tuple("rows: " + field for field in ("Allocated Transaction Price", "Released This Period")
                                 if not doc.column(field))
            problem = FORMULAS[doc.kind](doc) if not missing else None
            checks.append(_check(doc.doc_id, f"{doc.kind}_formula",
                                 "needs_review" if missing else "conflict" if problem else "pass", missing,
                                 finding=problem.to_dict() if problem else None))
        if link := _DOCUMENT_LINKS.get(doc.kind):
            label, peer_label, kinds, amount_label, peer_amount = link
            ref = doc.field(label)
            peers = [peer for peer in packet.by_reference.get((ref or "").upper(), ())
                     if peer.kind in kinds and (peer.field(peer_label) or "").casefold() == (ref or "").casefold()]
            missing = []
            if len(peers) != 1:
                missing.append(label + " → unique source " + peer_label)
            elif peers[0].amount(peer_amount) is None:
                missing.append(f"{peers[0].doc_id}: {peer_amount}")
            elif doc.kind == "secondary_copy":
                party = next((peers[0].field(name) for name in ("Vendor", "Customer", "Supplier")
                              if peers[0].field(name)), None)
                if not party or (doc.field("Counterparty") or "").casefold() != party.casefold():
                    missing.append("matching counterparty on both documents")
            if doc.amount(amount_label) is None:
                missing.append(amount_label)
            problem = LINKS[doc.kind](doc, packet) if not missing else None
            checks.append(_check(doc.doc_id, f"{doc.kind}_source_link",
                                 "needs_review" if missing else "conflict" if problem else "pass", tuple(missing),
                                 related_documents=[peer.doc_id for peer in peers],
                                 finding=problem.to_dict() if problem else None))
        if doc.kind == "transfer_advice" and doc.doc_id in (resolved_transfers or ()):
            checks.append(_check(doc.doc_id, "transfer_source_link", "pass"))
    return checks


def _rows(entry: dict) -> tuple[str, str, Decimal]:
    return entry["debit_account"], entry["credit_account"], Decimal(str(entry["amount"]))


def verify_postings(packet: PacketEvidence, entries: list[dict], plan: JournalPlan,
                    audit: dict, verified_transfers: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Match a posting to a proven event, using each proven row only once."""
    proofs = defaultdict(list)
    for source in plan.sources:
        # Customer cash receipts require the independent bank/allocation proof below.
        if source.kind == "payment_advice":
            continue
        for item in plan.deterministic(source):
            body = item.to_dict()
            proofs[_rows(body)].append((source.doc_id, body["doc_refs"], "document_event"))
    for advice, proof in audit.get("settlement_proof", {}).get("verified", {}).items():
        for part in proof["allocations"]:
            key = ("Cash", "Accounts Receivable", Decimal(part["allocated"]["amount"]))
            proofs[key].append((advice, [advice, part["invoice"]], "bank_allocation"))
    for document, body in verified_transfers.items():
        proofs[_rows(body)].append((document, body["doc_refs"], "bank_pair"))

    documents = {doc.doc_id: doc for doc in packet.documents}
    assessments, events = [], []
    matched = set()
    for i, entry in enumerate(entries):
        row = _rows(entry)
        refs = set(entry["doc_refs"])
        candidates = [(row, index) for index, (_, refs_needed, _) in enumerate(proofs.get(row, ()))
                      if set(refs_needed).issubset(refs)]
        preferred = [c for c in candidates if tuple(proofs[c[0]][c[1]][1]) == tuple(entry["doc_refs"])]
        candidates = preferred or candidates
        # Repeated equal allocations can legitimately occupy multiple rows.
        available = [c for c in candidates if c not in matched]
        owners = {proofs[key][index][0] for key, index in available}
        if len(owners) == 1:
            chosen = available[0]
            matched.add(chosen)
            document, refs_needed, basis = proofs[chosen[0]][chosen[1]]
            assessments.append({"entry": i, "state": "pass", "basis": basis, "event": document,
                                "documents": refs_needed, "amount": str(row[2]),
                                "accounts": list(row[:2])})
        elif candidates and not available:
            assessments.append({"entry": i, "state": "needs_review", "basis": "reused_proven_event_row"})
        else:
            cites = [documents[doc] for doc in entry["doc_refs"] if doc in documents]
            matching_rows = [{"document": doc.doc_id, "line": line_no, "text": line.strip()}
                             for doc in cites for line_no, line in enumerate(doc.text.splitlines(), 1)
                             if any(monetary_amount(re.sub(r"(?i)^amount\s+", "", part.strip())) == row[2]
                                    for part in line.split("|"))
                             or (":" in line and monetary_amount(line.split(":", 1)[1]) == row[2])]
            assessments.append({"entry": i, "state": "partial", "basis": "no_complete_event_proof",
                                "matching_amount_locations": matching_rows[:5]})
    for key, items in proofs.items():
        for index, (source, refs, basis) in enumerate(items):
            events.append(_check(source, "posting_event_coverage",
                                 "pass" if (key, index) in matched else "needs_review",
                                 related_documents=refs, basis=basis, accounts=list(key[:2]), amount=str(key[2])))
    return assessments, events


def reconcile_ledger(record: Any, packet: PacketEvidence, entries: list[dict],
                     submitted: dict, trusted: set[str]) -> dict:
    """Rebuild the report and tie explicit same-period control balances to the draft."""
    ledger = check_ledger(record, entries)
    reconstructed = ledger.get("reconstructed_balance_sheet") or {}
    sections = {name: reconstructed[name] for name in EMPTY_BALANCE_SHEET if name in reconstructed}
    balances = {name: value for section in sections.values() for name, value in section.items()}
    opening = getattr(record, "opening_balance", None)
    opening_assets = getattr(opening, "assets", {}) or {}
    metadata = getattr(record, "metadata", {})
    currency = metadata.get("functional_currency_code") or metadata.get("currency_code")
    period = metadata.get("period_label")
    controls = []
    if currency and period:
        for doc in packet.documents:
            if doc.doc_id not in trusted or doc.field("Period") != period:
                continue
            if doc.kind == "bank_statement":
                name = doc.field("Account Name") or ""
                account = _BANK_ACCOUNTS.get(name, name)
                if (doc.field("Statement Currency") != currency or account not in opening_assets
                        or monetary_amount(doc.field("Opening Balance") or "", currency) !=
                        Decimal(str(opening_assets[account]))):
                    continue
            else:
                # A vendor statement or aging report can cover only a subset. Tie
                # only an explicitly scoped general-ledger control account.
                account = doc.field("Control Account") or ""
                if account not in _CONTROL_ACCOUNTS or doc.field("Currency") != currency:
                    continue
            raw = doc.field("Closing Balance") or ""
            shown = monetary_amount(raw, currency)
            if shown is None or account not in balances:
                continue
            month_end = Decimal(str(balances[account]))
            impacts = [i for i, entry in enumerate(entries) if account in _rows(entry)[:2]]
            controls.append(_check(doc.doc_id, "ledger_control_balance",
                                   "pass" if abs(month_end - shown) <= CENT else "needs_review",
                                   account=account, observed=str(shown), reconstructed=str(month_end),
                                   difference=str(month_end - shown), participating_entries=impacts))
    return {"ok": bool(ledger.get("ok")), "errors": ledger.get("errors") or ledger.get("error"),
            "report_matches": len(sections) == len(EMPTY_BALANCE_SHEET) and sections == submitted,
            "controls": controls}
