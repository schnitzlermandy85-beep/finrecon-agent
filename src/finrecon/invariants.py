"""Evaluate accounting identities over packet-visible evidence.

An identity abstains when a required operand cannot be read uniquely. Its finding
contains the OCR operands and the resulting discrepancy for audit and scoring.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from finrecon.checks import Finding
from finrecon.evidence import DocumentEvidence, PacketEvidence, number
from finrecon.payment_allocation import AllocationCheck, PAYMENT_ALLOCATION_CODE, check_payment_allocation

CENT = Decimal("0.01")
ZERO = Decimal(0)
INVOICES = {"customer_invoice", "vendor_invoice", "supplier_invoice"}


def _finding(
    doc: DocumentEvidence, code: str, expected: Decimal, actual: Decimal,
    operands: list[str], tolerance: Decimal = CENT,
) -> Finding | None:
    expected = expected.quantize(CENT, rounding=ROUND_HALF_UP)
    if abs(actual - expected) <= tolerance:
        return None
    return Finding(
        code, [doc.doc_id], f"{doc.doc_id}: {expected:.2f} expected, {actual:.2f} shown",
        float(expected), float(actual), float(actual - expected), operands,
    )


@dataclass(frozen=True)
class Identity:
    code: str
    target: str
    terms: tuple[tuple[str, int], ...]
    columns: tuple[tuple[str, int], ...] = ()

    def missing_operands(self, doc: DocumentEvidence) -> tuple[str, ...]:
        fields = (self.target, *(label for label, _ in self.terms))
        return tuple(label for label in fields if doc.amount(label) is None) + tuple(
            label for label, _ in self.columns if not doc.column(label)
        )

    def evaluate(self, doc: DocumentEvidence) -> Finding | None:
        target = doc.amount(self.target)
        operands = []
        expected = ZERO
        for label, sign in self.terms:
            value = doc.amount(label)
            if value is None:
                return None
            expected += sign * value
            operands.append(f"{label}: {doc.field(label)}")
        for label, sign in self.columns:
            values = doc.column(label)
            if not values:
                return None
            expected += sign * sum(values, ZERO)
            operands.append(f"{label}: {', '.join(str(value) for value in values)}")
        if target is None:
            return None
        operands.append(f"{self.target}: {doc.field(self.target)}")
        return _finding(doc, self.code, expected, target, operands)


IDENTITIES = {
    "payment_advice": (
        Identity("payment_allocation_mismatch", "Amount", (), (("Allocated Amount", 1),)),
    ),
    "bank_statement": (
        Identity("bank_closing_mismatch", "Closing Balance", (("Opening Balance", 1),), (("Amount", 1),)),
    ),
    "vendor_statement": (
        Identity("statement_balance_mismatch", "Closing Balance", (), (("Amount", 1),)),
    ),
    "ar_aging_summary": (
        Identity("statement_balance_mismatch", "Total Open", (), (("Current", 1), ("Past Due", 1))),
    ),
    "inventory_rollforward": (
        Identity("inventory_rollforward_mismatch", "Ending Balance", (
            ("Opening Balance", 1), ("Additions", 1), ("Usage Or Sales", -1), ("Write Down", -1),
        )),
    ),
    "revenue_recognition_schedule": (
        Identity("schedule_rollforward_mismatch", "Ending Deferred", (
            ("Opening Deferred", 1), ("Added Deferred", 1), ("Released This Period", -1),
        )),
    ),
    "deferred_tax_memo": (
        Identity("deferred_tax_rollforward_mismatch", "Deferred Tax Liability Ending", (
            ("Opening Deferred Tax Liability", 1), ("Current Period Deferred Tax Movement", 1),
        )),
    ),
    "asset_disposal_notice": (
        Identity("asset_disposal_mismatch", "Net Book Value", (("Original Cost", 1), ("Accumulated Depreciation", -1))),
    ),
    "lease_amortization_schedule": (
        Identity("lease_schedule_mismatch", "Principal Amount", (("Payment Amount", 1), ("Interest Amount", -1))),
        Identity("lease_schedule_mismatch", "Ending Liability Balance", (("Opening Liability Balance", 1), ("Principal Amount", -1))),
    ),
    "lease_modification_notice": (
        Identity("lease_remeasurement_mismatch", "Liability Remeasurement Delta Amount", (
            ("Remeasured Liability Balance", 1), ("Old Liability Balance", -1),
        )),
        Identity("lease_remeasurement_mismatch", "ROU Asset Adjustment Amount", (("Liability Remeasurement Delta Amount", 1),)),
    ),
}


def _product(
    doc: DocumentEvidence, code: str, source: str, rate_name: str, target: str, scale: int = 1,
) -> Finding | None:
    amount, rate, actual = (doc.amount(label) for label in (source, rate_name, target))
    if amount is None or rate is None or actual is None:
        return None
    # A published rate may be rounded independently from the converted total.
    uncertainty = abs(amount) * Decimal(5).scaleb(rate.as_tuple().exponent - 1) / scale
    return _finding(doc, code, amount * rate / scale, actual,
                    [f"{label}: {doc.field(label)}" for label in (source, rate_name, target)],
                    CENT + uncertainty)


def _invoice(doc: DocumentEvidence) -> Finding | None:
    subtotal, tax, total = (doc.amount(label) for label in ("Subtotal", "Tax Amount", "Total"))
    if subtotal is None or total is None:
        return None
    row_total = Identity("invoice_total_mismatch", "Subtotal", (), (("Amount", 1),)).evaluate(doc)
    if row_total:
        return row_total
    if tax is None:
        return None
    gross = Identity("invoice_total_mismatch", "Total", (("Subtotal", 1), ("Tax Amount", 1))).evaluate(doc)
    rate = _product(doc, "tax_rate_mismatch", "Subtotal", "Tax Rate", "Tax Amount", 100)
    if gross and rate and doc.kind in {"vendor_invoice", "supplier_invoice"}:
        # Two independent observations support the recoverable-tax discrepancy.
        expected_tax = total - subtotal
        if abs(Decimal(str(rate.expected)) - expected_tax) <= CENT:
            return _finding(doc, "input_tax_mismatch", expected_tax, tax, gross.evidence + rate.evidence)
    return gross or rate


def _exchange(doc: DocumentEvidence) -> Finding | None:
    return _product(doc, "exchange_rate_mismatch", "Source Amount", "Exchange Rate", "Functional Amount")


def _settlement(doc: DocumentEvidence) -> Finding | None:
    if doc.amount("FX Difference") is None:
        return None
    return _product(doc, "fx_settlement_mismatch", "Source Amount", "Exchange Rate", "Functional Amount")


def _remeasure(doc: DocumentEvidence) -> Finding | None:
    return _product(doc, "remeasurement_mismatch", "Source Amount", "Closing Rate", "Remeasured Amount")


def _disposal(doc: DocumentEvidence) -> Finding | None:
    labels = ("Proceeds Amount", "Net Book Value", "Gain Loss Amount")
    proceeds, carrying, actual = (doc.amount(label) for label in labels)
    if proceeds is None or carrying is None or actual is None:
        return None
    return _finding(doc, "asset_disposal_mismatch", abs(proceeds - carrying), abs(actual),
                    [f"{label}: {doc.field(label)}" for label in labels])


def _obligations(doc: DocumentEvidence) -> Finding | None:
    # Allocation is upstream of release. An invalid allocation cannot prove a release error.
    for identity in (
        Identity("ssp_allocation_mismatch", "Allocation Total", (("Transaction Price", 1),)),
        Identity("ssp_allocation_mismatch", "Allocation Total", (), (("Allocated Transaction Price", 1),)),
        Identity("performance_obligation_release_mismatch", "Released This Period", (), (("Released This Period", 1),)),
        Identity("performance_obligation_release_mismatch", "Ending Deferred", (("Allocation Total", 1), ("Released This Period", -1))),
    ):
        if finding := identity.evaluate(doc):
            return finding
    return None


def _link_match(doc: DocumentEvidence, packet: PacketEvidence) -> Finding | None:
    if doc.kind == "secondary_copy":
        reference, source_field = doc.field("Source Reference"), "Invoice Number"
        kinds, expected_label, actual_label, code = INVOICES, "Total", "Total", "duplicate_reference_conflict"
    else:
        reference, source_field = doc.field("Original Reference"), "Receipt Number"
        kinds, expected_label, actual_label, code = {"expense_receipt"}, "Total", "Amount", "reclassification_support_mismatch"
    if not reference:
        return None
    matches = [d for d in packet.by_reference.get(reference.upper(), ())
               if d.kind in kinds and d.field(source_field) == reference]
    if len(matches) != 1:
        return None
    source = matches[0]
    expected, actual = source.amount(expected_label), doc.amount(actual_label)
    if expected is None or actual is None:
        return None
    if code == "duplicate_reference_conflict":
        counterparty = source.field("Vendor") or source.field("Customer") or source.field("Supplier")
        if not counterparty or doc.field("Counterparty") != counterparty:
            return None
    finding = _finding(doc, code, expected, actual,
                       [reference, f"{source.doc_id} {expected_label}: {source.field(expected_label)}",
                        f"{doc.doc_id} {actual_label}: {doc.field(actual_label)}"])
    if finding:
        finding.documents.append(source.doc_id)
    return finding


def transfer_movements(packet: PacketEvidence, reference: str) -> dict[int, list[tuple[str, Decimal]]]:
    """Return the visible bank movements for an explicit transfer reference."""
    movements = {}
    for bank in packet.by_reference.get(reference.upper(), ()):
        if bank.kind != "bank_statement":
            continue
        for row in bank.rows:
            description = next((cell for cell in row if cell.startswith("Description Transfer ")), "")
            if not description.endswith(" " + reference):
                continue
            raw = next((cell[7:] for cell in row if cell.startswith("Amount ")), "")
            value = number(raw)
            if value is not None and value:
                movements.setdefault(1 if value > 0 else -1, []).append((bank.doc_id, value))
    return movements


def _transfer(doc: DocumentEvidence, packet: PacketEvidence) -> Finding | None:
    reference = doc.field("Reference")
    amount = doc.amount("Amount")
    if not reference or amount is None:
        return None
    movements = transfer_movements(packet, reference)
    if any(len(movements.get(sign, ())) != 1 for sign in (-1, 1)):
        return None
    outgoing, incoming = movements[-1][0], movements[1][0]
    evidence = [f"Transfer {reference}: {amount}", f"{outgoing[0]}: {outgoing[1]}", f"{incoming[0]}: {incoming[1]}"]
    finding = (_finding(doc, "transfer_mismatch", -outgoing[1], amount, evidence)
               or _finding(doc, "transfer_mismatch", incoming[1], amount, evidence))
    if finding:
        finding.documents.extend([outgoing[0], incoming[0]])
    return finding


def _exemption(doc: DocumentEvidence, packet: PacketEvidence) -> Finding | None:
    reference = doc.field("Exemption Certificate")
    if not reference or doc.amount("Tax Amount") != ZERO:
        return None
    certificates = [d for d in packet.by_reference.get(reference.upper(), ())
                    if d.kind == "tax_exemption_certificate" and d.field("Certificate Number") == reference]
    if len(certificates) != 1:
        return None
    certificate = certificates[0]
    customer = doc.field("Customer")
    status = certificate.field("Exemption Status")
    if not customer or certificate.field("Counterparty") != customer or status not in {"Expired", "Invalid", "Revoked"}:
        return None
    return Finding("tax_exemption_conflict", [doc.doc_id, certificate.doc_id],
                   f"{doc.doc_id}: zero tax relies on {status.lower()} certificate {reference}",
                   evidence=[f"Tax Amount: {doc.field('Tax Amount')}", f"Exemption Status: {status}"])


def purchase_tax_sources(doc: DocumentEvidence, packet: PacketEvidence) -> list[DocumentEvidence] | None:
    """Return possible purchase-tax sources, or None when this check does not apply."""
    treatment = (doc.field("Treatment") or "").casefold()
    if doc.field("Tax Regime") != "us_sales_tax" or "purchase" not in treatment:
        return None
    rate = doc.amount("Tax Rate")
    if rate is None or doc.amount("Jurisdiction Tax Amount") is None:
        return []
    return [invoice for invoice in packet.by_type.get("supplier_invoice", ())
            if (invoice.field("Tax Label") or "").casefold() in {"sales tax", "us sales tax"}
            and invoice.amount("Tax Rate") == rate and invoice.amount("Tax Amount") is not None]


def _jurisdiction(doc: DocumentEvidence, packet: PacketEvidence) -> Finding | None:
    matching = purchase_tax_sources(doc, packet)
    if matching is None or len(matching) != 1:
        return None
    invoice = matching[0]
    expected, actual = invoice.amount("Tax Amount"), doc.amount("Jurisdiction Tax Amount")
    if expected is None or actual is None:
        return None
    finding = _finding(doc, "jurisdiction_tax_mismatch", expected, actual,
                       [f"{invoice.doc_id} Tax Amount: {invoice.field('Tax Amount')}",
                        f"{doc.doc_id} Jurisdiction Tax Amount: {doc.field('Jurisdiction Tax Amount')}",
                        f"Tax Rate: {doc.field('Tax Rate')}"])
    if finding:
        finding.documents.append(invoice.doc_id)
    return finding


FORMULAS: dict[str, Callable[[DocumentEvidence], Finding | None]] = {
    **{kind: _invoice for kind in INVOICES},
    "asset_disposal_notice": _disposal,
    "exchange_rate_notice": _exchange,
    "fx_remeasurement_memo": _remeasure,
    "payment_advice": _settlement,
    "performance_obligation_schedule": _obligations,
}

LINKS: dict[str, Callable[[DocumentEvidence, PacketEvidence], Finding | None]] = {
    "secondary_copy": _link_match,
    "reclassification_memo": _link_match,
    "transfer_advice": _transfer,
    "tax_regime_notice": _jurisdiction,
    **{kind: _exemption for kind in INVOICES},
}


def reconcile_evidence(packet: PacketEvidence) -> list[Finding]:
    return _reconcile(packet, allocation_mode="legacy")[0]


def reconcile_with_allocation(
    packet: PacketEvidence, *, aliases: bool = True, strict: bool = True,
) -> tuple[list[Finding], list[AllocationCheck]]:
    mode = "strict" if strict else "aliases" if aliases else "traced"
    return _reconcile(packet, allocation_mode=mode)


def _reconcile(packet: PacketEvidence, *, allocation_mode: str) -> tuple[list[Finding], list[AllocationCheck]]:
    findings = {}
    allocation = []
    for doc in packet.documents:
        for identity in IDENTITIES.get(doc.kind, ()):
            if identity.code == PAYMENT_ALLOCATION_CODE and allocation_mode != "legacy":
                check = check_payment_allocation(doc, aliases=allocation_mode != "traced",
                                                 strict=allocation_mode == "strict")
                if check:
                    allocation.append(check)
                    if finding := check.finding():
                        findings.setdefault((doc.doc_id, finding.code), finding)
                continue
            finding = identity.evaluate(doc)
            if finding:
                findings.setdefault((doc.doc_id, finding.code), finding)
        formula = FORMULAS.get(doc.kind)
        if formula and (finding := formula(doc)):
            findings.setdefault((doc.doc_id, finding.code), finding)
        link = LINKS.get(doc.kind)
        if link and (finding := link(doc, packet)):
            findings.setdefault((doc.doc_id, finding.code), finding)
    return list(findings.values()), allocation
