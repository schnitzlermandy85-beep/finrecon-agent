"""Read packet-visible OCR once for matching and reconciliation."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

_FIELD = re.compile(r"^([A-Za-z][\w /()-]*):\s*(\S.*)$")
_ROW = re.compile(r"(?m)^\s*-\s+(?=\w)")
_NUMBER = re.compile(r"^[\sA-Z$€£₹¥]*(?P<number>[+-]?\s*\d[\d.,\s]*)(?:\s*[A-Z$€£₹¥%]*)$", re.I)


def number(value: str) -> Decimal | None:
    """Parse complete amounts in decimal-comma or decimal-point notation."""
    value = unicodedata.normalize("NFKC", value).strip().replace("−", "-")
    negative = value.startswith("(") and value.endswith(")")
    match = _NUMBER.fullmatch(value[1:-1] if negative else value)
    if not match:
        # Some sources place the sign before the currency marker.
        if value.startswith("-"):
            parsed = number(value[1:])
            return -parsed if parsed is not None and parsed >= 0 else None
        return None
    digits = "".join(match["number"].split())
    if "." in digits and "," in digits:
        decimal = "." if digits.rfind(".") > digits.rfind(",") else ","
        digits = digits.replace("," if decimal == "." else ".", "").replace(decimal, ".")
    elif "," in digits:
        whole, _, fraction = digits.rpartition(",")
        digits = whole.replace(",", "") + "." + fraction if len(fraction) in (1, 2) else digits.replace(",", "")
    elif digits.count(".") > 1:
        digits = digits.replace(".", "")
    try:
        parsed = Decimal(digits)
    except InvalidOperation:
        return None
    return -parsed if negative else parsed


@dataclass
class DocumentEvidence:
    doc_id: str
    kind: str
    title: str
    text: str
    fields: dict[str, tuple[str, ...]]
    rows: tuple[tuple[str, ...], ...]
    raw_text: str = ""

    @classmethod
    def read(cls, document: Any) -> DocumentEvidence:
        raw_text = document.ocr_text or ""
        text = unicodedata.normalize("NFKC", raw_text)
        fields: dict[str, list[str]] = defaultdict(list)
        for line in text.splitlines():
            match = _FIELD.fullmatch(line.strip())
            if match:
                label, value = match.groups()
                fields[label.casefold()].append(value)
        rows = []
        for row in _ROW.split(text)[1:]:
            # A wrapped OCR row continues until a paragraph break or the next row.
            rows.append(tuple(" ".join(cell.split()) for cell in row.split("\n\n", 1)[0].split("|")))
        return cls(document.doc_id, document.doc_type, document.title, text,
                   {label: tuple(dict.fromkeys(values)) for label, values in fields.items()}, tuple(rows), raw_text)

    def field(self, label: str) -> str | None:
        values = self.fields.get(label.casefold(), ())
        return values[0] if len(values) == 1 else None

    def amount(self, label: str) -> Decimal | None:
        value = self.field(label)
        return number(value) if value is not None else None

    def column(self, label: str) -> tuple[Decimal, ...]:
        prefix = label.casefold() + " "
        values = []
        for row in self.rows:
            cell = next((item for item in row if item.casefold().startswith(prefix)), None)
            if cell is None:
                return ()
            value = number(cell[len(prefix):])
            if value is None:
                return ()
            values.append(value)
        return tuple(values)


class PacketEvidence:
    def __init__(self, record: Any) -> None:
        self.documents = tuple(DocumentEvidence.read(doc) for doc in record.documents)
        self.by_type: dict[str, list[DocumentEvidence]] = defaultdict(list)
        self.by_reference: dict[str, list[DocumentEvidence]] = defaultdict(list)
        for doc in self.documents:
            self.by_type[doc.kind].append(doc)
            references = set(re.findall(r"\b[A-Z][A-Z0-9]*-[A-Z0-9-]*\d[A-Z0-9-]*\b", doc.text.upper()))
            for reference in references:
                self.by_reference[reference].append(doc)

    def related(self, doc: DocumentEvidence) -> list[DocumentEvidence]:
        candidates = {}
        for values in doc.fields.values():
            for value in values:
                for other in self.by_reference.get(value.upper(), ()):
                    if other.doc_id != doc.doc_id:
                        candidates[other.doc_id] = other
        return list(candidates.values())
