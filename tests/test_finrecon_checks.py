"""确定性勾稽检查的针对性测试。

前半部分是自包含 fixture（不依赖上游数据），后半部分在 `../finbalance` 存在时
用真实题包回归一次：A 包（可调和）必须 0 条，B 包必须命中 621.97 的付款分摊差额。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from finrecon.checks import (
    check_bank_closing,
    check_duplicate_reference,
    check_invoice_total,
    check_payment_allocation,
    check_schedule_rollforward,
    money_after,
    reconcile,
    to_float,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RECORDS = REPO_ROOT.parent / "finbalance" / "data" / "coverage" / "records.jsonl"


def doc(doc_id: str, doc_type: str, text: str, title: str = "") -> SimpleNamespace:
    return SimpleNamespace(doc_id=doc_id, doc_type=doc_type, title=title or doc_type, ocr_text=text)


def record(*documents: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(documents=list(documents))


PAYMENT_WITH_GAP = """
PAYMENT ADVICE
Payment Details
Advice Number: PAY-0003
Counterparty: Metro Edge Partners
Amount: $23,986.29

Allocation Details
Allocations:
  - Reference INV-0003 | Allocated Amount $7,912.65 | Status Closed
  - Reference INV-0004 | Allocated Amount $11,011.42 | Status Closed
  - Reference INV-0005 | Allocated Amount $5,684.19 | Status Closed
"""

PAYMENT_EXACT = """
PAYMENT ADVICE
Payment Details
Amount: $12,268.97

Allocation Details
Allocations:
  - Reference BILL-0001 | Allocated Amount $12,268.97 | Status Closed
"""


def test_to_float_strips_currency_and_separators():
    assert to_float("$11,153.61") == 11153.61
    assert to_float("$-8,219.84") == -8219.84
    assert to_float("n/a") is None


def test_money_after_does_not_confuse_subtotal_with_total():
    text = "Subtotal: $11,153.61\nTax Amount: $1,115.36\nTotal: $12,268.97"
    assert money_after(text, "Subtotal:") == 11153.61
    assert money_after(text, "Total:") == 12268.97


def test_payment_allocation_mismatch_is_found_with_exact_difference():
    findings = check_payment_allocation(record(doc("D016", "payment_advice", PAYMENT_WITH_GAP)))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.code == "payment_allocation_mismatch"
    assert finding.documents == ["D016"]
    assert finding.expected == pytest.approx(23986.29)
    assert finding.actual == pytest.approx(24608.26)
    assert finding.difference == pytest.approx(621.97)


def test_payment_allocation_matching_is_quiet():
    assert check_payment_allocation(record(doc("D006", "payment_advice", PAYMENT_EXACT))) == []


def test_invoice_total_mismatch_detected_and_correct_invoice_ignored():
    ok = "Subtotal: $9,008.12\nTax Amount: $1,801.62\nTotal: $10,809.74"
    broken = "Subtotal: $9,008.12\nTax Amount: $1,801.62\nTotal: $9,008.12"
    assert check_invoice_total(record(doc("D002", "customer_invoice", ok))) == []
    findings = check_invoice_total(record(doc("D009", "vendor_invoice", broken)))
    assert len(findings) == 1 and findings[0].difference == pytest.approx(-1801.62)


def test_bank_closing_mismatch():
    ok = (
        "Opening Balance: $100.00\nClosing Balance: $70.00\n"
        "Rows:\n- Date 2025-04-05 | Amount $-10.00\n- Date 2025-04-06 | Amount $-20.00"
    )
    broken = ok.replace("Closing Balance: $70.00", "Closing Balance: $60.00")
    assert check_bank_closing(record(doc("D1", "bank_statement", ok))) == []
    findings = check_bank_closing(record(doc("D1", "bank_statement", broken)))
    assert len(findings) == 1 and findings[0].code == "bank_closing_mismatch"


def test_schedule_rollforward_mismatch():
    ok = (
        "Opening Deferred: $17,778.88\nAdded Deferred: $0.00\n"
        "Released This Period: 8,889.44\nEnding Deferred: $8,889.44"
    )
    broken = ok.replace("Ending Deferred: $8,889.44", "Ending Deferred: $9,000.00")
    assert check_schedule_rollforward(record(doc("D012", "revenue_recognition_schedule", ok))) == []
    findings = check_schedule_rollforward(
        record(doc("D012", "revenue_recognition_schedule", broken))
    )
    assert len(findings) == 1 and findings[0].code == "schedule_rollforward_mismatch"


def test_duplicate_reference_conflict():
    first = "Invoice Number: INV-0009\nSubtotal: $100.00\nTotal: $100.00"
    second = "Invoice Number: INV-0009\nSubtotal: $200.00\nTotal: $200.00"
    findings = check_duplicate_reference(
        record(doc("D1", "customer_invoice", first), doc("D2", "customer_invoice", second))
    )
    assert len(findings) == 1
    assert findings[0].code == "duplicate_reference_conflict"
    assert findings[0].documents == ["D1", "D2"]


def test_reconcilable_packet_has_no_findings():
    packet = record(
        doc("D002", "customer_invoice", "Subtotal: $9,008.12\nTax Amount: $1,801.62\nTotal: $10,809.74"),
        doc("D006", "payment_advice", PAYMENT_EXACT),
    )
    assert reconcile(packet) == []


@pytest.mark.skipif(not RECORDS.exists(), reason="需要 ../finbalance 题包数据")
def test_real_packets_match_expected_findings():
    pytest.importorskip("finbalance")
    from finbalance.benchmark.dataset import load_records

    records = {record.record_id: record for record in load_records(RECORDS)}
    clean = records["COV_MAN_M3_0092"]
    conflict = records["COV_NEG_00_PAYMENT_ALLOCATION_MISMATCH"]

    assert reconcile(clean) == []

    findings = reconcile(conflict)
    assert [finding.code for finding in findings] == ["payment_allocation_mismatch"]
    assert findings[0].documents == ["D016"]
    assert findings[0].difference == pytest.approx(621.97)


@pytest.mark.skipif(not RECORDS.exists(), reason="需要 ../finbalance 题包数据")
def test_findings_serialize_for_prompt():
    pytest.importorskip("finbalance")
    from finbalance.benchmark.dataset import load_records

    records = {record.record_id: record for record in load_records(RECORDS)}
    findings = reconcile(records["COV_NEG_00_PAYMENT_ALLOCATION_MISMATCH"])
    payload = json.dumps([finding.to_dict() for finding in findings], ensure_ascii=False)
    assert "payment_allocation_mismatch" in payload
    assert "621.97" in payload
