"""Strict, traceable reads for invoice totals and statement balances."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Iterable


class EvidenceState(StrEnum):
    PASS = "pass"
    CONFLICT = "conflict"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class AmountRead:
    field: str
    text: str
    line: int | None
    amount: Decimal | None
    currency: str | None = None


@dataclass(frozen=True)
class SourceCheck:
    document_id: str
    code: str
    state: EvidenceState
    operands: tuple[AmountRead, ...]
    expected: Decimal | None = None
    observed: Decimal | None = None


_MARK = r"(?:USD|EUR|GBP|INR|CAD|AUD|JPY|CNY|RMB|CHF|HKD|SGD|\$|€|£|₹|¥)"
_AMOUNT = re.compile(
    rf"(?P<before>[+-])?\s*(?P<prefix>{_MARK})?\s*(?P<after>[+-])?\s*"
    rf"(?P<number>\d[\d., ]*)\s*(?P<suffix>{_MARK})?",
    re.IGNORECASE,
)
_DOT_DECIMAL = re.compile(r"(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,3}(?: \d{3})+)(?:\.\d{1,2})?")
_COMMA_DECIMAL = re.compile(r"(?:\d+|\d{1,3}(?:\.\d{3})+|\d{1,3}(?: \d{3})+),\d{1,2}")
_ROW = re.compile(r"^\s*-\s+")
_CELL = re.compile(r"(?:^|\|)\s*Amount(?:\s+|:\s*)([^|]*)", re.IGNORECASE)
_BALANCE_CELL = re.compile(r"(?:^|\|)\s*Running\s*Balance(?:\s+|:\s*)([^|]*)", re.IGNORECASE)
_CONTINUATION = re.compile(r"^(?:Amount\b|Running\b|Quantity\b|Unit Cost\b|\|)", re.IGNORECASE)
_SYMBOLS = {
    "$": {"USD", "CAD", "AUD", "HKD", "SGD"},
    "€": {"EUR"}, "£": {"GBP"}, "₹": {"INR"}, "¥": {"JPY", "CNY"},
}


def monetary_amount(raw: str, currency: str | None = None) -> Decimal | None:
    """Read a complete money token without stripping malformed separators."""
    text = unicodedata.normalize("NFKC", raw).strip().replace("−", "-")
    parenthesized = text.startswith("(") and text.endswith(")")
    match = _AMOUNT.fullmatch(text[1:-1].strip() if parenthesized else text)
    if not match:
        return None
    before, prefix, after, digits, suffix = match.groups()
    if (before and after) or (parenthesized and (before or after)) or (prefix and suffix):
        return None
    mark = (prefix or suffix or "").upper()
    if currency and mark and currency.upper() not in _SYMBOLS.get(mark, {mark}):
        return None
    digits = digits.rstrip()
    if _DOT_DECIMAL.fullmatch(digits):
        canonical = digits.replace(",", "").replace(" ", "")
    elif _COMMA_DECIMAL.fullmatch(digits):
        canonical = digits.replace(".", "").replace(" ", "").replace(",", ".")
    else:
        return None
    parsed = Decimal(canonical)
    return -parsed if parenthesized or (before or after) == "-" else parsed


def _fields(lines: list[str], label: str) -> list[tuple[int, str]]:
    name = r"\s*".join(re.escape(word) for word in label.split())
    pattern = re.compile(rf"^\s*{name}\s*:\s*(.*?)\s*$", re.IGNORECASE)
    return [(i, m[1]) for i, line in enumerate(lines, 1) if (m := pattern.match(line))]


def _field(lines: list[str], label: str, currency: str | None) -> AmountRead:
    matches = _fields(lines, label)
    if len(matches) != 1:
        return AmountRead(label, " | ".join(raw for _, raw in matches), None, None, currency)
    line, raw = matches[0]
    return AmountRead(label, raw, line, monetary_amount(raw, currency), currency)


def source_rows(lines: list[str], currency: str | None) -> tuple[tuple[int, str], ...]:
    """Keep the position and joined text of a statement or invoice row."""
    starts = [i for i, line in enumerate(lines) if _ROW.match(line)]
    result = []
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        fragments = [lines[start].strip()]
        for line in lines[start + 1:end]:
            if not line.strip():
                continue
            stripped = line.strip()
            wrapped_balance = fragments[-1].casefold().endswith("running") and re.match(r"^Balance\b", stripped, re.I)
            if (not wrapped_balance and not _CONTINUATION.match(stripped)
                    and monetary_amount(stripped.split("|", 1)[0], currency) is None):
                break
            fragments.append(stripped)
        result.append((start + 1, " ".join(fragments)))
    return tuple(result)


def _rows(lines: list[str], currency: str | None, *, empty_statement: bool,
          field: str = "row amount", cell: re.Pattern[str] = _CELL) -> tuple[AmountRead, ...]:
    result = []
    for line, row in source_rows(lines, currency):
        cells = cell.findall(row)
        raw = cells[0].strip() if len(cells) == 1 else ""
        result.append(AmountRead(field, raw, line, monetary_amount(raw, currency), currency))
    if not result and not empty_statement:
        result.append(AmountRead(field, "", None, None, currency))
    return tuple(result)


def _identity(
    document_id: str, code: str, target: AmountRead, terms: Iterable[AmountRead],
) -> SourceCheck:
    operands = (*terms, target)
    if any(item.amount is None for item in operands):
        return SourceCheck(document_id, code, EvidenceState.NEEDS_REVIEW, operands)
    expected = sum((item.amount for item in operands[:-1] if item.amount is not None), Decimal(0))
    observed = target.amount
    assert observed is not None
    state = EvidenceState.PASS if abs(expected - observed) <= Decimal("0.01") else EvidenceState.CONFLICT
    return SourceCheck(document_id, code, state, operands, expected, observed)


def _tax_check(document_id: str, lines: list[str], subtotal: AmountRead, tax: AmountRead) -> SourceCheck:
    match = _fields(lines, "Tax Rate")
    line, raw = match[0] if len(match) == 1 else (None, "")
    rate_text = raw.removesuffix("%").strip().replace(",", ".")
    rate = Decimal(rate_text) if re.fullmatch(r"\d+(?:\.\d+)?", rate_text) else None
    operand = AmountRead("Tax Rate", raw, line, rate)
    operands = (subtotal, operand, tax)
    if rate is None or subtotal.amount is None or tax.amount is None:
        return SourceCheck(document_id, "tax_rate_mismatch", EvidenceState.NEEDS_REVIEW, operands)
    expected = (subtotal.amount * rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rounding = abs(subtotal.amount) * Decimal(5).scaleb(rate.as_tuple().exponent - 1) / 100
    state = (EvidenceState.PASS if abs(expected - tax.amount) <= Decimal("0.01") + rounding
             else EvidenceState.CONFLICT)
    return SourceCheck(document_id, "tax_rate_mismatch", state, operands, expected, tax.amount)


def check_source_documents(documents: Iterable[object], *,
                           running_balances: bool = False) -> tuple[SourceCheck, ...]:
    """Check supported document types without choosing a value that balances the ledger."""
    checks = []
    for doc in documents:
        kind = doc.doc_type
        if kind not in {"bank_statement", "customer_invoice", "vendor_invoice", "supplier_invoice"}:
            continue
        lines = unicodedata.normalize("NFKC", doc.ocr_text or "").splitlines()
        currencies = _fields(lines, "Statement Currency" if kind == "bank_statement" else "Currency")
        currency = currencies[0][1].upper() if len(currencies) == 1 and currencies[0][1] else None
        row_fields = _fields(lines, "Rows") if kind == "bank_statement" else []
        empty_statement = len(row_fields) == 1 and row_fields[0][1].casefold() == "none"
        amounts = _rows(lines, currency, empty_statement=empty_statement)
        if kind == "bank_statement":
            closing = _field(lines, "Closing Balance", currency)
            opening = _field(lines, "Opening Balance", currency)
            checks.append(_identity(doc.doc_id, "bank_closing_mismatch", closing, (opening, *amounts)))
            # A correct closing balance can hide offsetting row errors. A statement
            # that does not publish running balances has no such optional check.
            if running_balances and re.search(r"\bRunning\s*Balance\b", "\n".join(lines), re.I):
                balances = _rows(lines, currency, empty_statement=empty_statement,
                                 field="running balance", cell=_BALANCE_CELL)
                prior = opening
                for amount, balance in zip(amounts, balances):
                    checks.append(_identity(doc.doc_id, "bank_running_balance_mismatch", balance, (prior, amount)))
                    prior = balance
            continue
        total = _field(lines, "Total", currency)
        taxed = any(_fields(lines, name) for name in ("Subtotal", "Tax Amount", "Tax Rate"))
        if taxed:
            subtotal = _field(lines, "Subtotal", currency)
            tax = _field(lines, "Tax Amount", currency)
            checks.append(_identity(doc.doc_id, "invoice_line_amounts", subtotal, amounts))
            checks.append(_identity(doc.doc_id, "invoice_total_mismatch", total, (subtotal, tax)))
            checks.append(_tax_check(doc.doc_id, lines, subtotal, tax))
        else:
            checks.append(_identity(doc.doc_id, "invoice_total_mismatch", total, amounts))
    return tuple(checks)
