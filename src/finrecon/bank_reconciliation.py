"""Associate statement movements with independently proved journal events."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from finrecon.evidence import DocumentEvidence, PacketEvidence
from finrecon.invariants import reconcile_with_allocation
from finrecon.journal import INVOICE_TYPES, JournalPlan, Posting
from finrecon.posting_controls import card_settlement, deposit_receipt, loan_repayment
from finrecon.settlement_proof import plan_settlements
from finrecon.source_checks import EvidenceState, check_source_documents, monetary_amount, source_rows
from finrecon.source_documents import OriginalDocuments


BANK_ACCOUNTS = {"Operating Account": "Cash", "Reserve Account": "Reserve Cash"}
_MOVEMENTS = {
    "payroll": ("payroll_summary", "Run Number"),
    "cash till": ("sales_summary", "Report ID"),
    "loan draw": ("loan_statement", "Loan Number"),
    "loan payment": ("loan_statement", "Loan Number"),
    "asset purchase": ("equipment_invoice", "Invoice Number"),
    "supplier settlement": ("payment_advice", "Reference"),
    "customer settlement": ("payment_advice", "Reference"),
    "card settlement": ("card_settlement_report", "Settlement ID"),
    "security deposit": ("security_deposit_notice", "Notice Number"),
}
_RELATED = {"sales_summary": {"pos_batch_report"}, "card_settlement_report": {"pos_batch_report"},
            "payment_advice": INVOICE_TYPES}
_ENTRY = re.compile(r"^(.+)\s+([A-Z][A-Z0-9]*-[A-Z0-9-]*\d[A-Z0-9-]*)$", re.I)
_DATE_FIELDS = {
    "payroll": ("Payment Date", "Date", "Document Date"),
    "asset purchase": ("Invoice Date", "Date", "Document Date"),
    "customer settlement": ("Payment Date", "Date", "Document Date"),
    "supplier settlement": ("Payment Date", "Date", "Document Date"),
    "card settlement": ("Deposit Date",),
    "security deposit": ("Payment Date",),
}


@dataclass(frozen=True)
class BankLine:
    document: str
    page: int
    line: int
    text: str
    account: str
    account_number: str
    currency: str
    day: str
    amount: Decimal
    description: str
    family: str
    reference: str


@dataclass(frozen=True)
class BankProof:
    movement: BankLine
    source: str
    postings: tuple[Posting, ...]


def _key(value: str | None) -> str:
    return " ".join((value or "").upper().split())


def _date(value: str, style: str) -> date | None:
    pattern = {"DD/MM/YYYY": "%d/%m/%Y", "MM/DD/YYYY": "%m/%d/%Y",
               "DD-MM-YYYY": "%d-%m-%Y", "MM-DD-YYYY": "%m-%d-%Y",
               "YYYY/MM/DD": "%Y/%m/%d"}.get(style)
    for fmt in ("%Y-%m-%d", pattern):
        if fmt:
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
    return None


def _net(row: dict, account: str) -> Decimal:
    sign = int(row["debit_account"] == account) - int(row["credit_account"] == account)
    return Decimal(str(row["amount"])) * sign if sign else Decimal(0)


def _bank_lines(record: Any, document: Any, pages: tuple, account: str, currency: str) -> list[BankLine] | None:
    """Require a complete in-period statement and keep an anchor for every parsed movement."""
    text = "\n\n".join(p.text for p in pages)
    original = replace(document, ocr_text=text)
    doc = DocumentEvidence.read(original)
    account_number = doc.field("Account Number")
    name = doc.field("Account Name") or ""
    period = record.metadata.get("period_label")
    opening = getattr(record.opening_balance, "assets", {}) or {}
    if (not account_number or BANK_ACCOUNTS.get(name, name) != account or doc.field("Period") != period
            or doc.field("Statement Currency") != currency or account not in opening
            or monetary_amount(doc.field("Opening Balance") or "", currency) != Decimal(str(opening[account]))):
        return None
    checks = check_source_documents([original], running_balances=True)
    if not checks or any(c.state is not EvidenceState.PASS for c in checks):
        return None
    start, end = _date(record.period_start, ""), _date(record.period_end, "")
    if not start or not end:
        return None
    line_map = [(page.page, line) for i, page in enumerate(pages) for line in (
        *range(1, len(page.text.split("\n")) + 1), *((0,) if i < len(pages) - 1 else ())
    )]
    rows = []
    for line, raw in source_rows(unicodedata.normalize("NFKC", text).splitlines(), currency):
        cells = [cell.strip() for cell in raw.split("|")]
        if not re.fullmatch(r"-\s+Date\s+\S+", cells[0], re.I):
            return None
        day = _date(cells[0].split()[-1], record.metadata.get("date_format", ""))
        descriptions = [cell[12:] for cell in cells if cell.casefold().startswith("description ")]
        amounts = [cell[7:] for cell in cells if cell.casefold().startswith("amount ")]
        amount = monetary_amount(amounts[0], currency) if len(amounts) == 1 else None
        if not day or not start <= day <= end or len(descriptions) != 1 or amount is None or not amount:
            return None
        memo = descriptions[0]
        match = _ENTRY.fullmatch(memo)
        family, reference = (match[1].casefold(), match[2].upper()) if match else ("", "")
        page, row = line_map[line - 1]
        rows.append(BankLine(doc.doc_id, page, row, raw, account, account_number, currency, day.isoformat(),
                             amount, memo, family, reference))
    return rows


def _payment_rows(movement: BankLine, source: DocumentEvidence, packet: PacketEvidence,
                  plan: JournalPlan) -> tuple[Posting, ...]:
    direction = _key(source.field("Payment For")).casefold()
    if movement.family != direction or source.field("FX Difference") or source.field("Exchange Rate"):
        return ()
    if direction == "customer settlement":
        return tuple(plan.deterministic(source)) if source.doc_id in plan.verified_receipts else ()
    if source.rows or not source.field("Counterparty"):
        return ()
    peers = [doc for doc in packet.by_reference[movement.reference] if doc.kind in INVOICE_TYPES - {"customer_invoice"}
             and _key(doc.field("Invoice Number")) == movement.reference
             and _key(doc.field("Vendor") or doc.field("Supplier")) == _key(source.field("Counterparty"))]
    amount = monetary_amount(source.field("Amount") or "", movement.currency)
    if len(peers) != 1 or amount is None:
        return ()
    row = plan.posting(source, "Accounts Payable", movement.account, amount, (peers[0].doc_id,))
    return (row,) if row else ()


def _direct_rows(movement: BankLine, source: DocumentEvidence, plan: JournalPlan) -> tuple[Posting, ...]:
    def amount(label: str) -> Decimal | None:
        return monetary_amount(source.field(label) or "", movement.currency)

    if movement.family == "loan draw":
        opening, draw, principal, closing = (amount(label) for label in
                                             ("Opening Principal", "Draw Amount", "Principal Paid", "Ending Principal"))
        if None in (opening, draw, principal, closing) or opening + draw - principal != closing:
            return ()
        row = plan.posting(source, movement.account, "Loans Payable", draw)
    else:
        cash, financed, total = (amount(label) for label in ("Paid Cash", "Financed Amount", "Total"))
        assets = plan.accounts.intersection({"Equipment", "Store Fixtures"})
        if len(assets) != 1 or None in (cash, financed, total) or cash + financed != total or not source.field("Asset Tag"):
            return ()
        row = plan.posting(source, next(iter(assets)), movement.account, cash)
    return (row,) if row else ()


def _proofs(record: Any, packet: PacketEvidence, movements: list[BankLine], incomplete: set[str]) -> list[BankProof]:
    _, allocations = reconcile_with_allocation(packet)
    settlements = plan_settlements(record, packet, allocations)
    plan = JournalPlan(packet, record, settlements.verified)
    controls = {name: {c.documents[0]: c for c in tool(record, packet)} for name, tool in (
        ("card settlement", card_settlement), ("loan payment", loan_repayment),
        ("security deposit", deposit_receipt),
    )}
    unique = Counter((m.family, m.reference) for m in movements)
    proven = []
    for movement in movements:
        if movement.family not in _MOVEMENTS or unique[movement.family, movement.reference] != 1:
            continue
        kind, label = _MOVEMENTS[movement.family]
        if ({kind} | _RELATED.get(kind, set())) & incomplete:
            continue
        matches = [source for source in packet.by_type[kind] if _key(source.field(label)) == movement.reference
                   and (kind != "payment_advice" or _key(source.field("Payment For")).casefold() == movement.family)]
        if len(matches) != 1:
            continue
        source = matches[0]
        dates = [source.field(label) for label in _DATE_FIELDS.get(movement.family, ()) if source.field(label)]
        if dates and any(_date(day, record.metadata.get("date_format", "")) != date.fromisoformat(movement.day)
                         for day in dates):
            continue
        if kind == "payment_advice":
            rows = _payment_rows(movement, source, packet, plan)
        elif movement.family in {"loan draw", "asset purchase"}:
            rows = _direct_rows(movement, source, plan)
        elif movement.family in controls:
            control = controls[movement.family].get(source.doc_id)
            rows = tuple(
                Posting(source.doc_id, debit, credit, amount, control.documents)
                for debit, credit, amount in control.postings if movement.account in (debit, credit)
            ) if control else ()
        else:
            rows = tuple(row for row in plan.deterministic(source) if movement.account in (row.debit, row.credit))
        if rows and sum((_net(row.to_dict(), movement.account) for row in rows), Decimal(0)) == movement.amount:
            proven.append(BankProof(movement, source.doc_id, rows))
    return proven


def _apply(entries: list[dict], proofs: list[BankProof]
           ) -> tuple[list[dict], list[dict], list[int], set[BankLine]]:
    owners = defaultdict(list)
    for i, proof in enumerate(proofs):
        for debit, credit in {(p.debit, p.credit) for p in proof.postings}:
            owners[proof.source, debit, credit].append(i)
    claimed = defaultdict(list)
    ambiguous = set()
    for i, entry in enumerate(entries):
        refs = entry["doc_refs"]
        if not refs:
            continue
        options = {owner for ref in refs for owner in owners[ref, entry["debit_account"], entry["credit_account"]]}
        if len(options) == 1:
            claimed[next(iter(options))].append(i)
        elif len(options) > 1:
            ambiguous.update(options)
    before_after = []
    replacements = {}
    removed = set()
    appended = []
    covered = []
    backed = set()
    unclaimed = {i for i in range(len(entries))} - {i for group in claimed.values() for i in group}
    for i, proof in enumerate(proofs):
        if i in ambiguous:
            continue
        indices = claimed[i]
        prior = [entries[index] for index in indices]
        # When a draft cites a different independent movement owner too, preserve
        # the draft until the case is resolved instead of taking ownership of it.
        permissible = {ref for row in proof.postings for ref in row.citations} | {proof.movement.document}
        if any(not set(row["doc_refs"]) <= permissible for row in prior):
            continue
        rows = [posting.to_dict() for posting in proof.postings]
        prior_keys = Counter((e["debit_account"], e["credit_account"], e["amount"]) for e in prior)
        added_keys = Counter((e["debit_account"], e["credit_account"], e["amount"]) for e in rows) - prior_keys
        if any((entries[j]["debit_account"], entries[j]["credit_account"], entries[j]["amount"]) in added_keys
               for j in unclaimed):
            # A possibly mis-cited existing entry must be resolved before adding
            # another cash posting of the same amount and direction.
            continue
        covered.extend(indices)
        backed.add(proof.movement)
        if prior == rows:
            continue
        before_after.append({"movement": asdict(proof.movement), "source": proof.source,
                             "before": prior, "after": rows})
        if indices:
            replacements[indices[0]] = rows
            removed.update(indices)
        else:
            appended.extend(rows)
    result = [row for i, current in enumerate(entries) for row in replacements.get(
        i, [] if i in removed else [current])] + appended
    return result, before_after, covered, backed


def reconcile_bank_movements(record: Any, entries: list[dict], controls: list[dict],
                             originals: OriginalDocuments, packet_id: str, *, page_budget: int = 48
                             ) -> tuple[list[dict], dict]:
    """Return auditable draft edits and the unresolved movements in scoped accounts."""
    metadata = record.metadata
    currency = metadata.get("functional_currency_code") or metadata.get("currency_code")
    documents = {doc.doc_id: doc for doc in record.documents}
    scope = {c["document"]: c["account"] for c in controls
             if c.get("document") in documents and documents[c["document"]].doc_type == "bank_statement"}
    closing = {c["document"]: Decimal(c["observed"]) for c in controls if c["document"] in scope}
    report: dict[str, Any] = {"pages_read": 0, "edits": [], "unresolved_movements": [], "unresolved_entries": []}
    if not currency or not scope or len(set(scope.values())) != len(scope):
        report["status"] = "unverified_statement_scope"
        return entries, report

    def read(doc: Any) -> tuple:
        left = page_budget - report["pages_read"]
        if left <= 0 or not originals.available(packet_id, doc.doc_id):
            return ()
        try:
            pages = originals.read(packet_id, doc.doc_id, "pdf_text", left)
        except (OSError, RuntimeError, ImportError, ValueError):
            return ()
        report["pages_read"] += len(pages)
        return pages if all(page.text.strip() for page in pages) else ()

    movements = []
    verified_docs = []
    for document, account in scope.items():
        doc = documents[document]
        pages = read(doc)
        lines = _bank_lines(record, doc, pages, account, currency) if pages else None
        confirmed = DocumentEvidence.read(replace(doc, ocr_text="\n\n".join(p.text for p in pages)))
        if (lines is None or monetary_amount(confirmed.field("Closing Balance") or "", currency)
                != closing[document]):
            report.update(status="unverified_statement", document=document)
            return entries, report
        movements.extend(lines)
        verified_docs.append(replace(doc, ocr_text="\n\n".join(page.text for page in pages)))
    if len({(line.account_number, line.account) for line in movements}) != len(
            {line.account_number for line in movements}):
        report["status"] = "unverified_statement_scope"
        return entries, report
    kinds = {_MOVEMENTS[m.family][0] for m in movements if m.family in _MOVEMENTS}
    needed = kinds | set().union(*(_RELATED.get(kind, set()) for kind in kinds))
    incomplete = set()
    for doc in record.documents:
        if doc.doc_type in needed:
            pages = read(doc)
            if pages:
                verified_docs.append(replace(doc, ocr_text="\n\n".join(page.text for page in pages)))
            else:
                incomplete.add(doc.doc_type)
    packet = PacketEvidence(replace(record, documents=verified_docs))
    proofs = _proofs(record, packet, movements, incomplete)
    updated, edits, covered, backed = _apply(entries, proofs)
    unresolved = [i for i, row in enumerate(entries) if i not in covered and any(_net(row, account) for account in scope.values())]
    report.update(status="proposed" if edits else "no_proven_edit", edits=edits,
                  verified_movements=len(backed), scoped_movements=len(movements),
                  verified_postings=[row.to_dict() for proof in proofs if proof.movement in backed
                                     for row in proof.postings],
                  unresolved_movements=[asdict(m) for m in movements if m not in backed],
                  unresolved_entries=unresolved, unread_source_types=sorted(incomplete))
    return updated, report
