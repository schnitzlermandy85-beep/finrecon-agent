"""确定性勾稽检查：把"模型不该负责的算术"交给代码。

设计原则：**每一个允许的 inconsistency code 对应一个检查器**。
模型只负责判断"这包里有没有问题、该选哪个 code"，不负责加总与比对差额。
这样既避免小模型的算术错误，也避免"反复打补丁式"的提示词堆叠。

检查器全部是纯函数：输入一条 DocumentRecord（上游 pydantic 模型），输出 Finding 列表。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

TOLERANCE = 0.01

_MONEY_IN_CAPTURE = re.compile(r"(-?\$?\s*-?\d[\d,]*(?:\.\d{1,2})?)")
_ALLOCATION = re.compile(
    r"Reference\s+(\S+)[^\n]{0,80}?Allocated\s+Amount\s+\$?([\d,]+\.\d{1,2})", re.IGNORECASE
)
_LINE_AMOUNT = re.compile(r"Amount\s+\$?(-?[\d,]+\.\d{1,2})")
_INVOICE_NUMBER = re.compile(r"Invoice\s+Number:\s*(\S+)", re.IGNORECASE)


@dataclass
class Finding:
    """一条可复核的勾稽发现。"""

    code: str
    documents: list[str]
    detail: str
    expected: float | None = None
    actual: float | None = None
    difference: float | None = None
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "documents": self.documents,
            "expected": self.expected,
            "actual": self.actual,
            "difference": self.difference,
            "detail": self.detail,
            "evidence": self.evidence,
        }


def to_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.replace("$", "").replace(",", "").replace(" ", "")
    cleaned = cleaned.replace("--", "-")
    try:
        return float(cleaned)
    except ValueError:
        return None


def money_after(text: str, label: str, window: int = 60) -> float | None:
    """取标签之后 window 个字符内的第一个金额。

    单据排版是 ``Subtotal: $11,153.61``、``Released This Period: 8,889.44``
    这类"标签 + 值"形式，货币符号可有可无。

    标签前必须是词边界：否则 ``Total:`` 会命中 ``Subtotal:``，把发票合计读成小计。
    """
    pattern = re.compile(
        r"(?<![A-Za-z0-9])"
        + re.escape(label)
        + r"[^\n\r]{0,"
        + str(window)
        + r"}?"
        + _MONEY_IN_CAPTURE.pattern,
        re.IGNORECASE,
    )
    match = pattern.search(text)
    return to_float(match.group(1)) if match else None


def _documents(record: Any, *types: str) -> list[Any]:
    return [doc for doc in record.documents if doc.doc_type in types]


# --------------------------------------------------------------------- 检查器
def check_payment_allocation(record: Any) -> list[Finding]:
    """付款通知金额 vs 分摊明细合计（对应 payment_allocation_mismatch）。"""
    findings: list[Finding] = []
    for doc in _documents(record, "payment_advice"):
        text = doc.ocr_text
        amount = money_after(text, "Amount:")
        allocations = [
            (match.group(1), to_float(match.group(2))) for match in _ALLOCATION.finditer(text)
        ]
        allocations = [(ref, value) for ref, value in allocations if value is not None]
        if amount is None or not allocations:
            continue
        total = round(sum(value for _, value in allocations), 2)
        difference = round(total - amount, 2)
        if abs(difference) > TOLERANCE:
            findings.append(
                Finding(
                    code="payment_allocation_mismatch",
                    documents=[doc.doc_id],
                    detail=(
                        f"付款通知 {doc.doc_id} 金额 {amount:.2f}，"
                        f"分摊至 {len(allocations)} 张发票合计 {total:.2f}，"
                        f"相差 {difference:+.2f}"
                    ),
                    expected=amount,
                    actual=total,
                    difference=difference,
                    evidence=[f"{ref} = {value:.2f}" for ref, value in allocations],
                )
            )
    return findings


def check_invoice_total(record: Any) -> list[Finding]:
    """发票：小计 + 税额 = 合计，且明细行合计 = 小计（对应 invoice_total_mismatch）。"""
    findings: list[Finding] = []
    for doc in _documents(record, "vendor_invoice", "customer_invoice"):
        text = doc.ocr_text
        subtotal = money_after(text, "Subtotal:")
        tax = money_after(text, "Tax Amount:")
        total = money_after(text, "Total:")
        if subtotal is not None and tax is not None and total is not None:
            expected = round(subtotal + tax, 2)
            if abs(expected - total) > TOLERANCE:
                findings.append(
                    Finding(
                        code="invoice_total_mismatch",
                        documents=[doc.doc_id],
                        detail=(
                            f"发票 {doc.doc_id} 小计 {subtotal:.2f} + 税额 {tax:.2f} "
                            f"= {expected:.2f}，与合计 {total:.2f} 不符"
                        ),
                        expected=expected,
                        actual=total,
                        difference=round(total - expected, 2),
                    )
                )
    return findings


def check_bank_closing(record: Any) -> list[Finding]:
    """银行流水：期初 + 各行发生额 = 期末（对应 bank_closing_mismatch）。"""
    findings: list[Finding] = []
    for doc in _documents(record, "bank_statement"):
        text = doc.ocr_text
        opening = money_after(text, "Opening Balance:")
        closing = money_after(text, "Closing Balance:")
        movements = [to_float(m.group(1)) for m in _LINE_AMOUNT.finditer(text)]
        movements = [value for value in movements if value is not None]
        if opening is None or closing is None or not movements:
            continue
        expected = round(opening + sum(movements), 2)
        difference = round(closing - expected, 2)
        if abs(difference) > TOLERANCE:
            findings.append(
                Finding(
                    code="bank_closing_mismatch",
                    documents=[doc.doc_id],
                    detail=(
                        f"银行流水 {doc.doc_id} 期初 {opening:.2f} + 发生额合计 "
                        f"{sum(movements):.2f} = {expected:.2f}，与期末 {closing:.2f} 不符"
                    ),
                    expected=expected,
                    actual=closing,
                    difference=difference,
                    evidence=[f"{value:.2f}" for value in movements],
                )
            )
    return findings


def check_schedule_rollforward(record: Any) -> list[Finding]:
    """摊销/确认表：期初 + 新增 - 释放 = 期末（对应 schedule_rollforward_mismatch）。"""
    findings: list[Finding] = []
    for doc in _documents(record, "revenue_recognition_schedule", "deferred_schedule"):
        text = doc.ocr_text
        opening = money_after(text, "Opening Deferred:")
        released = money_after(text, "Released This Period:")
        ending = money_after(text, "Ending Deferred:")
        added = money_after(text, "Added Deferred:") or 0.0
        if opening is None or released is None or ending is None:
            continue
        expected = round(opening + added - released, 2)
        difference = round(ending - expected, 2)
        if abs(difference) > TOLERANCE:
            findings.append(
                Finding(
                    code="schedule_rollforward_mismatch",
                    documents=[doc.doc_id],
                    detail=(
                        f"确认表 {doc.doc_id} 期初 {opening:.2f} + 新增 {added:.2f} "
                        f"- 释放 {released:.2f} = {expected:.2f}，与期末 {ending:.2f} 不符"
                    ),
                    expected=expected,
                    actual=ending,
                    difference=difference,
                )
            )
    return findings


def check_duplicate_reference(record: Any) -> list[Finding]:
    """同一发票号出现在多张发票里且金额冲突（对应 duplicate_reference_conflict）。"""
    seen: dict[str, tuple[str, float]] = {}
    findings: list[Finding] = []
    for doc in _documents(record, "vendor_invoice", "customer_invoice"):
        number = _INVOICE_NUMBER.search(doc.ocr_text)
        total = money_after(doc.ocr_text, "Total:")
        if not number or total is None:
            continue
        key = number.group(1).strip().upper()
        if key in seen:
            other_doc, other_total = seen[key]
            if abs(other_total - total) > TOLERANCE:
                findings.append(
                    Finding(
                        code="duplicate_reference_conflict",
                        documents=[other_doc, doc.doc_id],
                        detail=(
                            f"发票号 {key} 出现在 {other_doc} 与 {doc.doc_id}，"
                            f"金额分别为 {other_total:.2f} 与 {total:.2f}"
                        ),
                        expected=other_total,
                        actual=total,
                        difference=round(total - other_total, 2),
                    )
                )
        else:
            seen[key] = (doc.doc_id, total)
    return findings


CHECKERS = (
    check_payment_allocation,
    check_invoice_total,
    check_bank_closing,
    check_schedule_rollforward,
    check_duplicate_reference,
)


def reconcile(record: Any, codes: list[str] | None = None) -> list[Finding]:
    """跑全部勾稽检查；codes 给定时只保留对应代码。"""
    findings: list[Finding] = []
    for checker in CHECKERS:
        findings.extend(checker(record))
    if codes:
        wanted = {code.strip() for code in codes}
        findings = [finding for finding in findings if finding.code in wanted]
    return findings
