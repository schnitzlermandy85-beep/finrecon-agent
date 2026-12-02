"""Recover a held transfer from its original advice and two bank statements."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable

from finrecon.evidence import DocumentEvidence, PacketEvidence
from finrecon.source_checks import monetary_amount
from finrecon.source_documents import OriginalDocuments, OriginalPage

# Account labels used by the document-packet benchmark.
_BANK_ACCOUNTS = {"Operating Account": "Cash", "Reserve Account": "Reserve Cash"}
_ROW_START = re.compile(r"^\s*-\s+Date\s+", re.I)
_ROW_TAIL = re.compile(r"^(?:Description\b|Amount\b|Running Balance\b|\|)", re.I)
_REF = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", re.I)


@dataclass(frozen=True)
class EvidenceLine:
    document: str
    page: int
    line: int
    text: str
    backend: str


@dataclass(frozen=True)
class BankMovement:
    account: str
    account_number: str
    currency: str
    direction: str
    date: str
    amount: Decimal
    lines: tuple[EvidenceLine, ...]


@dataclass
class TransferDecision:
    document: str
    status: str
    reason: str
    reference: str = ""
    currency: str = ""
    amount: Decimal | None = None
    accounts: tuple[str, str] | None = None
    notice: tuple[EvidenceLine, ...] = ()
    movements: tuple[BankMovement, ...] = ()
    pages_read: int = 0
    attempts: tuple[dict[str, Any], ...] = ()

    def posting(self) -> dict[str, Any]:
        assert self.status == "verified" and self.amount is not None and self.accounts
        return {"doc_refs": [self.document], "debit_account": self.accounts[0],
                "credit_account": self.accounts[1], "amount": float(self.amount)}

    def trace(self) -> dict[str, Any]:
        return asdict(self)


def _lines(document: str, pages: tuple[OriginalPage, ...]) -> list[EvidenceLine]:
    return [EvidenceLine(document, page.page, i, line, page.backend) for page in pages
            for i, line in enumerate(page.text.splitlines(), 1)]


def _document(document: DocumentEvidence, pages: tuple[OriginalPage, ...]) -> DocumentEvidence:
    return DocumentEvidence.read(SimpleNamespace(doc_id=document.doc_id, doc_type=document.kind,
        title=document.title, ocr_text="\n\n".join(page.text for page in pages)))


def _bank_rows(lines: list[EvidenceLine]) -> list[tuple[EvidenceLine, ...]]:
    rows = []
    current: list[EvidenceLine] = []
    for line in lines:
        text = line.text.strip()
        if _ROW_START.match(text):
            if current:
                rows.append(tuple(current))
            current = [line]
        elif current and (_ROW_TAIL.match(text) or monetary_amount(text.split("|", 1)[0]) is not None):
            current.append(line)
        elif current and text:
            rows.append(tuple(current))
            current = []
    if current:
        rows.append(tuple(current))
    return rows


def _matching_movements(
    doc: DocumentEvidence, pages: tuple[OriginalPage, ...], reference: str,
) -> tuple[BankMovement | None, ...]:
    source = _document(doc, pages)
    account = _BANK_ACCOUNTS.get(source.field("Account Name") or "")
    account_no = source.field("Account Number")
    currency = source.field("Statement Currency")
    header = tuple(line for line in _lines(doc.doc_id, pages)
                   if line.text.strip().startswith(("Account Name:", "Account Number:", "Statement Currency:")))
    findings = []
    for row in _bank_rows(_lines(doc.doc_id, pages)):
        cells = [" ".join(cell.split()) for cell in " ".join(line.text for line in row).split("|")]
        description = next((cell[12:] for cell in cells if cell.startswith("Description ")), "")
        event = re.fullmatch(r"(Transfer out|Transfer in) (" + _REF.pattern + r")", description, re.I)
        if event is None or event[2].upper() != reference:
            continue
        raw = [cell[7:] for cell in cells if cell.startswith("Amount ")]
        amount = monetary_amount(raw[0], currency) if len(raw) == 1 and currency else None
        direction = "out" if event[1].lower().endswith("out") else "in"
        date = re.sub(r"^\s*-\s+Date\s+", "", cells[0], flags=re.I)
        if (amount is None or not account or not account_no or not currency or not date
                or (amount >= 0 if direction == "out" else amount <= 0)):
            findings.append(None)
        else:
            findings.append(BankMovement(account, account_no, currency.upper(), direction, date, amount, (*header, *row)))
    text = " ".join(source.text.split())
    anchors = re.findall(rf"\bTransfer (?:out|in) {re.escape(reference)}(?![\w-])", text, re.I)
    findings.extend([None] * max(0, len(anchors) - len(findings)))
    return tuple(findings)


class TransferSupplementAgent:
    """Read originals with a bounded search. A model may rank document IDs only."""

    def __init__(self, originals: OriginalDocuments, packet_id: str, *, page_budget: int = 12,
                 rank: Callable[[str, object], dict[str, Any]] | None = None) -> None:
        self.originals = originals
        self.packet_id = packet_id
        self.page_budget = page_budget
        self.rank = rank

    def review(self, packet: PacketEvidence, advice: DocumentEvidence) -> TransferDecision:
        remaining = self.page_budget
        attempts = []

        def read(doc: DocumentEvidence) -> tuple[OriginalPage, ...]:
            nonlocal remaining
            if remaining <= 0 or not self.originals.available(self.packet_id, doc.doc_id):
                return ()
            for backend in ("pdf_text", "page_ocr"):
                if remaining <= 0:
                    break
                pages = ()
                try:
                    pages = self.originals.read(self.packet_id, doc.doc_id, backend, remaining)
                except (OSError, RuntimeError, ValueError, ImportError, NotImplementedError) as error:
                    attempts.append({"document": doc.doc_id, "backend": backend, "error": type(error).__name__})
                    continue
                remaining -= len(pages)
                attempts.append({"document": doc.doc_id, "backend": backend, "pages": len(pages)})
                if pages and all(page.text.strip() for page in pages):
                    return pages
                if not pages:
                    break
            return ()

        def finish(status: str, reason: str, **kwargs: Any) -> TransferDecision:
            return TransferDecision(advice.doc_id, status, reason, pages_read=self.page_budget - remaining,
                                    attempts=tuple(attempts), **kwargs)

        advice_pages = read(advice)
        if not advice_pages:
            return finish("unresolved", "transfer_advice_original_unavailable")
        notice = _document(advice, advice_pages)
        ref = (notice.field("Reference") or "").upper()
        date = notice.field("Transfer Date")
        source, target = notice.field("From Account"), notice.field("To Account")
        raw_amount = notice.field("Amount")
        fields = ("Reference:", "Transfer Date:", "From Account:", "To Account:", "Amount:")
        citations = tuple(x for x in _lines(advice.doc_id, advice_pages) if x.text.strip().startswith(fields))
        base = {"reference": ref, "notice": citations}
        if not _REF.fullmatch(ref) or not date or not source or not target or source == target or not raw_amount:
            return finish("unresolved", "transfer_advice_has_incomplete_fields", **base)

        banks = list(packet.by_type["bank_statement"])
        if len(banks) > 2 and self.rank:
            options = [{"document": bank.doc_id, "name": bank.field("Account Name"),
                        "has_reference": bank in packet.by_reference.get(ref, [])} for bank in banks]
            answer = self.rank('Rank these bank statement IDs to locate both sides of a transfer. '
                               'Return only {"documents":["document id"]}.', {"reference": ref, "banks": options})
            ordered = answer.get("documents")
            if isinstance(ordered, list):
                priority = {key: i for i, key in enumerate(ordered) if isinstance(key, str)}
                banks.sort(key=lambda bank: priority.get(bank.doc_id, len(ordered)))
        movements = []
        all_read = True
        for bank in banks:
            pages = read(bank)
            if not pages:
                all_read = False
                continue
            movements.extend(_matching_movements(bank, pages, ref))
        visible_rows = tuple(row for row in movements if row is not None)
        base["movements"] = visible_rows
        if not all_read or len(movements) != 2 or len(visible_rows) != 2:
            return finish("unresolved", "two_unique_complete_bank_rows_required", **base)
        sided = {row.direction: row for row in visible_rows}
        if set(sided) != {"out", "in"}:
            return finish("unresolved", "bank_rows_have_ambiguous_directions", **base)
        outgoing, incoming = sided["out"], sided["in"]
        if ((outgoing.account, incoming.account) != (source, target)
                or outgoing.account_number == incoming.account_number
                or outgoing.currency != incoming.currency or outgoing.date != date or incoming.date != date):
            return finish("unresolved", "bank_accounts_dates_or_currencies_do_not_verify", **base)
        amount = monetary_amount(raw_amount, outgoing.currency)
        if amount is None or amount <= 0:
            return finish("unresolved", "advice_amount_or_currency_unverified", **base)
        base.update(currency=outgoing.currency, amount=amount, accounts=(target, source))
        if amount != -outgoing.amount or amount != incoming.amount:
            return finish("conflict", "transfer_amounts_disagree", **base)
        return finish("verified", "notice_and_both_bank_rows_agree", **base)
