"""暴露给模型的最小工具集。

四个工具，各自只解决一类失败，不做"万能提示词"：

- ``search_documents``  按单号/对手方/金额检索原文，返回单据 ID 与命中片段（解决"引用错误凭证"）
- ``reconcile_packet``  确定性勾稽检查，直接给出冲突代码与差额（解决"冲突漏报"）
- ``check_ledger``      候选分录交给账务引擎试算，返回重建报表与错误（解决"分录不自洽"）
- ``calculate``         四则运算（解决"模型心算错"）

工具只访问题面可见信息；标准答案与生成器标签不进入任何工具。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from finrecon.checks import reconcile
from finrecon.repair import safe_eval

MAX_SEARCH_RESULTS = 10


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    example: str
    handler: Callable[..., dict[str, Any]]


# ------------------------------------------------------------------ 实现
def search_documents(record: Any, query: str, max_results: int = 5) -> dict[str, Any]:
    """按关键词检索本包单据，返回命中的 doc_id 与上下文片段。"""
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "query 不能为空"}
    try:
        pattern = re.compile(re.escape(query), re.IGNORECASE)
    except re.error as exc:
        return {"ok": False, "error": f"非法查询：{exc}"}

    matches: list[dict[str, Any]] = []
    for document in record.documents:
        haystack = f"{document.title}\n{document.ocr_text}"
        found = pattern.search(haystack)
        if not found:
            continue
        start = max(found.start() - 90, 0)
        end = min(found.end() + 130, len(haystack))
        matches.append(
            {
                "doc_id": document.doc_id,
                "doc_type": document.doc_type,
                "title": document.title,
                "snippet": haystack[start:end].replace("\n", " ").strip(),
            }
        )
        if len(matches) >= max(1, min(int(max_results or 5), MAX_SEARCH_RESULTS)):
            break
    return {"ok": True, "query": query, "match_count": len(matches), "matches": matches}


def reconcile_packet(record: Any, codes: list[str] | None = None) -> dict[str, Any]:
    """跑全部勾稽检查，返回冲突代码、涉及单据与差额。"""
    findings = reconcile(record, codes)
    return {
        "ok": True,
        "finding_count": len(findings),
        "findings": [finding.to_dict() for finding in findings],
        "codes": sorted({finding.code for finding in findings}),
    }


def check_ledger(record: Any, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """把候选分录灌进上游账务引擎，返回是否平衡与重建报表。

    上游对畸形输入可能直接抛异常（例如期初余额结构不对），这里统一收成 ok=False，
    让守卫记一条 note，而不是把整条链路打断。
    """
    try:
        from finbalance.benchmark.tools import ledger_check_tool
    except Exception as exc:  # pragma: no cover - 上游缺失时给出可读错误
        return {"ok": False, "error": f"账务引擎不可用：{exc}"}
    try:
        return dict(ledger_check_tool({"entries": entries}, record))
    except Exception as exc:
        return {"ok": False, "error": f"账务引擎异常：{exc}"}


def calculate(expression: str) -> dict[str, Any]:
    """四则运算，供模型核对加总。"""
    value = safe_eval(expression or "")
    if value is None:
        return {"ok": False, "error": f"无法求值：{expression!r}"}
    return {"ok": True, "expression": expression, "result": value}


HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "search_documents": lambda record, **kw: search_documents(record, **kw),
    "reconcile_packet": lambda record, **kw: reconcile_packet(record, **kw),
    "check_ledger": lambda record, **kw: check_ledger(record, **kw),
    "calculate": lambda record, **kw: calculate(**kw),
}

# 原生 function calling 用的 JSON Schema
SCHEMAS: dict[str, dict[str, Any]] = {
    "search_documents": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "单号、对手方或金额等关键词"},
            "max_results": {"type": "integer", "description": "最多返回条数，默认 5"},
        },
        "required": ["query"],
    },
    "reconcile_packet": {
        "type": "object",
        "properties": {
            "codes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "只看这些冲突代码；省略表示全部检查",
            }
        },
    },
    "check_ledger": {
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {"type": "object"},
                "description": "候选分录列表，每笔含 doc_refs/debit_account/credit_account/amount",
            }
        },
        "required": ["entries"],
    },
    "calculate": {
        "type": "object",
        "properties": {"expression": {"type": "string", "description": "四则运算表达式"}},
        "required": ["expression"],
    },
}


def tool_schemas(enabled: tuple[str, ...]) -> list[dict[str, Any]]:
    """转成 Ollama / OpenAI 兼容的 tools 参数。"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": SCHEMAS[spec.name],
            },
        }
        for spec in resolve(enabled)
    ]

SPECS: dict[str, ToolSpec] = {
    "search_documents": ToolSpec(
        name="search_documents",
        description="在本包单据原文中检索关键词（单号、对手方、金额），返回 doc_id 与命中片段。",
        example='{"tool": "search_documents", "arguments": {"query": "INV-0003", "max_results": 5}}',
        handler=HANDLERS["search_documents"],
    ),
    "reconcile_packet": ToolSpec(
        name="reconcile_packet",
        description=(
            "确定性勾稽检查：付款分摊、发票合计、银行流水、摊销表、重复单号。"
            "返回 finding_count 与 findings（含 code / documents / difference）。"
        ),
        example='{"tool": "reconcile_packet", "arguments": {}}',
        handler=HANDLERS["reconcile_packet"],
    ),
    "check_ledger": ToolSpec(
        name="check_ledger",
        description="把候选分录灌进账务引擎试算，返回重建资产负债表与错误列表。",
        example=(
            '{"tool": "check_ledger", "arguments": {"entries": '
            '[{"doc_refs": ["D003"], "debit_account": "Cash", '
            '"credit_account": "Sales Revenue", "amount": 100.0}]}}'
        ),
        handler=HANDLERS["check_ledger"],
    ),
    "calculate": ToolSpec(
        name="calculate",
        description="精确计算四则运算表达式。",
        example='{"tool": "calculate", "arguments": {"expression": "23986.29 - 7921.65"}}',
        handler=HANDLERS["calculate"],
    ),
}


def resolve(enabled: tuple[str, ...]) -> list[ToolSpec]:
    return [SPECS[name] for name in enabled if name in SPECS]


def execute(record: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    spec = SPECS.get(name)
    if spec is None:
        return {"ok": False, "error": f"未知工具 {name!r}", "available": sorted(SPECS)}
    try:
        return spec.handler(record, **(arguments or {}))
    except TypeError as exc:
        return {"ok": False, "error": f"参数不匹配：{exc}"}


def protocol_instructions(enabled: tuple[str, ...]) -> str:
    """拼进 prompt 的工具协议说明。"""
    lines = [
        "你可以先调用工具，再给最终答案。调用工具时只返回严格 JSON：",
        '{"tool": "<name>", "arguments": {...}}',
        "",
        "可用工具：",
    ]
    for spec in resolve(enabled):
        lines.append(f"- {spec.name}：{spec.description}\n  例：{spec.example}")
    lines.append("")
    lines.append("工具返回后，再输出最终 benchmark JSON（含 has_inconsistency / entries / balance_sheet）。")
    return "\n".join(lines)


def as_transcript(tool_name: str, result: dict[str, Any]) -> str:
    return f"Tool result ({tool_name}):\n" + json.dumps(result, ensure_ascii=False, sort_keys=True)
