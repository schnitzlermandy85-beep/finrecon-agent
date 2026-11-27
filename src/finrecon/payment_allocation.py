"""Trace the reconciliation of a payment advice to its allocated amounts."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum

from finrecon.checks import Finding
from finrecon.evidence import DocumentEvidence, number

PAYMENT_ALLOCATION_CODE = "payment_allocation_mismatch"
CENT = Decimal("0.01")
_CAPTION = re.compile(r"^\s*([\w \t]+)\s*:\s*(\S.*)$")
_ROW = re.compile(r"^\s*[-•]\s*")
_REF = re.compile(r"[A-Z][A-Z0-9]*-[A-Z0-9-]*\d[A-Z0-9-]*", re.I)
_MONEY = re.compile(
    r"(?P<prefix>[A-Z]{3}|[$€£₹¥])?\s*"
    r"(?P<digits>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
    r"|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?"
    r"|\d+(?:[.,]\d{1,2})?)\s*(?P<suffix>[A-Z]{3}|[$€£₹¥])?"
)


class CheckState(StrEnum):
    PASS = "pass"
    CONFLICT = "conflict"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class SourceLine:
    """One-based line range in the original OCR, including wrapped table rows."""

    document: str
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class AmountEvidence:
    field: str
    amount: str | None
    currency: str | None
    source: SourceLine
    reference: str | None = None


@dataclass(frozen=True)
class AllocationCheck:
    document: str
    state: CheckState
    operands: tuple[AmountEvidence, ...] = ()
    issues: tuple[str, ...] = ()
    payment: str | None = None
    allocated: str | None = None
    unallocated: str | None = None
    difference: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def finding(self) -> Finding | None:
        if self.state != CheckState.CONFLICT:
            return None
        assert self.allocated is not None and self.unallocated is not None
        assert self.payment is not None and self.difference is not None
        return Finding(
            PAYMENT_ALLOCATION_CODE, [self.document],
            f"{self.document}: allocated {self.allocated} plus unallocated {self.unallocated}, payment {self.payment}",
            float(Decimal(self.allocated) + Decimal(self.unallocated)), float(self.payment), -float(self.difference),
            [f"{e.source.document}:{e.source.start_line}-{e.source.end_line} {e.source.text}" for e in self.operands],
        )


def _key(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def read_amount(raw: str, strict: bool = True) -> tuple[Decimal | None, str | None]:
    match = _MONEY.fullmatch(raw.strip())
    if strict and (not match or match["prefix"] and match["suffix"]):
        return None, None
    currency = (match["prefix"] or match["suffix"]) if match else None
    digits = match["digits"] if strict and match else raw
    if strict and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", digits):
        digits = digits.replace(".", "")
    value = number(digits)
    return (value if value is not None and value >= 0 else None), currency


def _rows(lines: list[str], start: int, end: int) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for i in range(start, end):
        line = lines[i].strip()
        if not line or _key(line) in {"allocations", "allocationdetails"} or set(line) == {"-"}:
            continue
        field = _CAPTION.fullmatch(line)
        if field and _key(field[1]) == "unallocatedamount":
            continue
        if _ROW.match(line) or _key(line).startswith("reference") or not result:
            result.append((i, i))
        else:
            result[-1] = (result[-1][0], i)
    return result


def check_payment_allocation(doc: DocumentEvidence, *, aliases: bool = True,
                             strict: bool = True) -> AllocationCheck | None:
    """Check applicable allocation advice, preserving uncertainty at the field level."""
    raw = (doc.raw_text or doc.text).splitlines()
    lines = [unicodedata.normalize("NFKC", line) for line in raw]
    markers = {"allocationdetails", "allocations"}
    keys = [_key(line) for line in lines]
    row_starts = [i for i, line in enumerate(lines)
                  if "allocatedamount" in keys[i] and ("|" in line or _ROW.match(line))]
    headings = [i for i, key in enumerate(keys) if key in markers]
    if not (headings or row_starts or any("multipleinvoiceallocation" in key or
                                         "combinedsettlementagainstseveralinvoices" in key for key in keys)):
        return None
    start = min([*headings, *row_starts], default=len(lines))
    end = next((i for i in range(start, len(lines)) if keys[i] == "footer" or keys[i].startswith("pagemarker")),
               len(lines))
    details = [i for i in range(start) if keys[i] == "paymentdetails"]
    first = details[0] + 1 if len(details) == 1 else 0
    operands = []
    issues = []

    def operand(field: str, value: str, a: int, b: int, reference: str | None = None) -> AmountEvidence:
        amount, currency = read_amount(value, strict)
        ref = SourceLine(doc.doc_id, a + 1, b + 1, "\n".join(raw[a:b + 1]))
        item = AmountEvidence(field, str(amount) if amount is not None else None, currency, ref, reference)
        operands.append(item)
        return item

    totals = []
    unallocated = []
    total_keys = {"amount", "paymentamount"} if aliases else {"amount"}
    for i, line in enumerate(lines[:end]):
        match = _CAPTION.fullmatch(line)
        if not match:
            continue
        label, value = match.groups()
        key = _key(label)
        if first <= i < start and key in total_keys:
            totals.append(operand(label.strip(), value, i, i))
        elif first <= i and key == "unallocatedamount":
            unallocated.append(operand(label.strip(), value, i, i))
    allocated = []
    for a, b in _rows(lines, start, end):
        text = " ".join(_ROW.sub("", line.strip()) for line in lines[a:b + 1])
        cells = [cell.strip() for cell in text.split("|")]
        refs = [cell.split(maxsplit=1)[1] for cell in cells if cell.casefold().startswith("reference ")]
        reference = refs[0] if len(refs) == 1 and _REF.fullmatch(refs[0]) else None
        amounts = []
        for cell in cells:
            match = re.fullmatch(r"(allocated\s*amount)\s*:?\s*(\S.*)", cell, re.I)
            if match:
                amounts.append((match[1], match[2]))
        if reference is None or len(amounts) != 1:
            operand("Allocated Amount", "", a, b, reference)
            issues.append(f"allocation_row_unreadable_at_line_{a + 1}")
            continue
        label, value = amounts[0]
        amount = operand(label, value, a, b, reference)
        allocated.append(amount)
        if amount.amount is None:
            issues.append(f"allocated_amount_unreadable_at_line_{a + 1}")
    if not allocated:
        issues.append("allocation_rows_missing")
    elif len({e.reference.upper() for e in allocated if e.reference}) != len(allocated):
        issues.append("allocation_invoice_reference_repeated")
    if not totals:
        issues.append("payment_amount_missing")
    elif any(e.amount is None for e in totals) or len({Decimal(e.amount) for e in totals if e.amount is not None}) != 1:
        issues.append("payment_amount_unreadable_or_ambiguous")
    if unallocated and (any(e.amount is None for e in unallocated)
                        or len({Decimal(e.amount) for e in unallocated if e.amount is not None}) != 1):
        issues.append("unallocated_amount_unreadable_or_ambiguous")
    if strict and len({e.currency for e in operands if e.currency}) > 1:
        issues.append("amount_currencies_disagree")
    if issues:
        return AllocationCheck(doc.doc_id, CheckState.NEEDS_REVIEW, tuple(operands), tuple(issues))
    payment = Decimal(totals[0].amount)
    remainder = Decimal(unallocated[0].amount) if unallocated else Decimal(0)
    total = sum((Decimal(e.amount) for e in allocated), Decimal(0))
    difference = total + remainder - payment
    return AllocationCheck(doc.doc_id, CheckState.CONFLICT if abs(difference) > CENT else CheckState.PASS,
                           tuple(operands), payment=str(payment), allocated=str(total),
                           unallocated=str(remainder), difference=str(difference))


def amount_fields(doc: DocumentEvidence, *labels: str) -> tuple[AmountEvidence, ...]:
    """Locate exact named monetary fields using the same strict parser."""
    wanted = {_key(label) for label in labels}
    fields = []
    for line, raw in enumerate((doc.raw_text or doc.text).splitlines(), 1):
        match = _CAPTION.fullmatch(unicodedata.normalize("NFKC", raw))
        if match and _key(match[1]) in wanted:
            value, currency = read_amount(match[2])
            fields.append(AmountEvidence(match[1].strip(), str(value) if value is not None else None,
                                         currency, SourceLine(doc.doc_id, line, line, raw)))
    return tuple(fields)
