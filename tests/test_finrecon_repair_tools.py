"""格式修复与工具层的针对性测试（不依赖网络与上游数据）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from finrecon.repair import repair_answer, safe_eval
from finrecon.tools import (
    SPECS,
    calculate,
    execute,
    protocol_instructions,
    reconcile_packet,
    resolve,
    search_documents,
)


def test_safe_eval_only_allows_arithmetic():
    assert safe_eval("37330.21 - 10981.21") == pytest.approx(26349.0)
    assert safe_eval("(1 + 2) * 3") == pytest.approx(9.0)
    assert safe_eval("__import__('os').system('echo hi')") is None
    assert safe_eval("1 / 0") is None
    assert safe_eval("abs(-1)") is None


def test_repair_evaluates_expressions_inside_json():
    raw = '```json\n{"amount": 37330.21 - 10981.21, "ok": 1}\n```'
    repaired, repairs = repair_answer(raw)
    assert '"amount": 26349.0' in repaired
    assert repairs == [{"expression": "37330.21 - 10981.21", "value": 26349.0}]
    assert repaired.startswith("{") and repaired.endswith("}")


def test_repair_leaves_valid_json_untouched():
    raw = '{"amount": 1.5, "name": "x"}'
    repaired, repairs = repair_answer(raw)
    assert repaired == raw
    assert repairs == []


def test_repair_ignores_non_arithmetic_text():
    raw = '{"note": "1 - 2 is not a value here", "amount": 5}'
    repaired, _ = repair_answer(raw)
    assert repaired == raw


def test_search_documents_returns_snippets_with_doc_ids():
    record = SimpleNamespace(
        documents=[
            SimpleNamespace(
                doc_id="D016",
                doc_type="payment_advice",
                title="Payment Advice",
                ocr_text="Allocations: Reference INV-0003 | Allocated Amount $7,912.65",
            ),
            SimpleNamespace(
                doc_id="D003",
                doc_type="vendor_invoice",
                title="Vendor Invoice",
                ocr_text="Invoice Number: BILL-0001",
            ),
        ]
    )
    result = search_documents(record, "INV-0003")
    assert result["ok"] and result["match_count"] == 1
    assert result["matches"][0]["doc_id"] == "D016"
    assert "Allocated Amount" in result["matches"][0]["snippet"]


def test_search_rejects_empty_query():
    result = search_documents(SimpleNamespace(documents=[]), "  ")
    assert result["ok"] is False


def test_reconcile_tool_serializes_findings():
    record = SimpleNamespace(
        documents=[
            SimpleNamespace(
                doc_id="D016",
                doc_type="payment_advice",
                title="Payment Advice",
                ocr_text=(
                    "Amount: $23,986.29\n"
                    "  - Reference INV-0003 | Allocated Amount $7,912.65\n"
                    "  - Reference INV-0004 | Allocated Amount $11,011.42\n"
                    "  - Reference INV-0005 | Allocated Amount $5,684.19"
                ),
            )
        ]
    )
    result = reconcile_packet(record)
    assert result["ok"] and result["finding_count"] == 1
    assert result["codes"] == ["payment_allocation_mismatch"]
    assert result["findings"][0]["difference"] == pytest.approx(621.97)


def test_calculate_tool():
    assert calculate("23986.29 - 7921.65 - 11011.42 - 5684.19")["result"] == pytest.approx(-631.0, abs=1)


def test_execute_unknown_tool_is_safe():
    result = execute(SimpleNamespace(documents=[]), "nope", {})
    assert result["ok"] is False and "available" in result


def test_protocol_instructions_list_only_enabled_tools():
    text = protocol_instructions(("search_documents", "reconcile_packet"))
    assert "search_documents" in text and "reconcile_packet" in text
    assert "check_ledger" not in text
    assert len(resolve(("search_documents",))) == 1
    assert set(SPECS) == {"search_documents", "reconcile_packet", "check_ledger", "calculate"}
