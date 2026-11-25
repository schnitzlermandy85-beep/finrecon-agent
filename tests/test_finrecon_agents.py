"""Agent 循环的离线测试：工具调用、预算、上下文裁剪、守卫改写。

全部使用 ScriptedClient，不联网、不依赖真实模型。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from finrecon.agents import AgentConfig, draft_feedback, run_condition, run_tool_agent
from finrecon.clients import Reply, ScriptedClient, ToolCall
from finrecon.guards import coerce

PAYMENT_WITH_GAP = """
PAYMENT ADVICE
Amount: $23,986.29
Allocations:
  - Reference INV-0003 | Allocated Amount $7,912.65 | Status Closed
  - Reference INV-0004 | Allocated Amount $11,011.42 | Status Closed
  - Reference INV-0005 | Allocated Amount $5,684.19 | Status Closed
"""


def doc(doc_id: str, doc_type: str, text: str) -> SimpleNamespace:
    return SimpleNamespace(doc_id=doc_id, doc_type=doc_type, title=doc_type, ocr_text=text)


def record(*documents: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        documents=list(documents),
        record_id="TEST",
        opening_balance={},
        period_start="2025-04-01",
        period_end="2025-06-30",
        metadata={"currency_code": "USD"},
        allowed_accounts=["Cash", "Accounts Receivable", "Accounts Payable", "Sales Revenue"],
    )


CONFLICT_RECORD = record(doc("D016", "payment_advice", PAYMENT_WITH_GAP))
CLEAN_RECORD = record(doc("D001", "opening_trial_balance", "Cash $100.00"))

VALID_SUBMISSION = json.dumps(
    {
        "has_inconsistency": False,
        "inconsistency_codes": [],
        "inconsistency_notes": [],
        "entries": [],
        "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
    },
    ensure_ascii=False,
)


def test_direct_uses_single_call_and_keeps_model_text():
    client = ScriptedClient([VALID_SUBMISSION])
    result = run_condition("direct", client, CLEAN_RECORD, "PROMPT", AgentConfig())
    assert result.condition == "direct"
    assert result.steps == 1
    assert result.text == VALID_SUBMISSION
    assert result.findings == []
    assert result.guarded.submission["has_inconsistency"] is False


def test_tool_agent_executes_tool_and_feeds_result_back():
    tool_call = Reply(tool_calls=[ToolCall(name="search_documents", arguments={"query": "D016"})])
    client = ScriptedClient([tool_call, Reply(text=VALID_SUBMISSION)])
    result = run_tool_agent(client, CONFLICT_RECORD, "PROMPT", AgentConfig())

    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["tool"] == "search_documents"
    assert result.tool_calls[0]["ok"] is True
    # 第二轮请求里必须能看到工具结果
    second_messages = client.calls[1]["messages"]
    assert any("Tool result" in str(message.get("content")) for message in second_messages)
    assert result.steps == 2


def test_tool_agent_respects_tool_budget():
    def call() -> Reply:
        return Reply(tool_calls=[ToolCall(name="search_documents", arguments={"query": "x"})])

    client = ScriptedClient([call(), call(), call(), call(), Reply(text=VALID_SUBMISSION)])
    config = AgentConfig(max_tool_calls=2, max_steps=6)
    result = run_tool_agent(client, CLEAN_RECORD, "PROMPT", config)
    assert len(result.tool_calls) == 2
    assert result.steps <= config.max_steps + 1


def test_tool_agent_stops_after_repeated_failures():
    bad = Reply(tool_calls=[ToolCall(name="unknown_tool", arguments={})])
    client = ScriptedClient([bad, bad, bad, Reply(text=VALID_SUBMISSION)])
    config = AgentConfig(max_failures=2)
    result = run_tool_agent(client, CLEAN_RECORD, "PROMPT", config)
    assert len(result.tool_calls) == 2
    assert all(call["ok"] is False for call in result.tool_calls)


def test_context_is_trimmed_when_tool_results_are_large():
    big_tool_call = Reply(
        tool_calls=[ToolCall(name="search_documents", arguments={"query": "e", "max_results": 10})]
    )
    client = ScriptedClient([big_tool_call, big_tool_call, big_tool_call, Reply(text=VALID_SUBMISSION)])
    config = AgentConfig(context_char_budget=120, max_tool_calls=3)
    result = run_tool_agent(client, CONFLICT_RECORD, "PROMPT", config)
    assert result.truncated_context > 0


def test_reconcile_findings_override_a_denying_model():
    denial = json.dumps(
        {
            "has_inconsistency": False,
            "inconsistency_codes": [],
            "inconsistency_notes": [],
            "entries": [
                {
                    "doc_refs": ["D016"],
                    "debit_account": "Cash",
                    "credit_account": "Accounts Receivable",
                    "amount": 23986.29,
                }
            ],
            "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
        },
        ensure_ascii=False,
    )
    client = ScriptedClient([Reply(text=denial)])
    result = run_tool_agent(client, CONFLICT_RECORD, "PROMPT", AgentConfig())
    submission = result.guarded.submission
    assert submission["has_inconsistency"] is True
    assert submission["inconsistency_codes"] == ["payment_allocation_mismatch"]
    assert submission["entries"] == []
    assert result.guarded.overrides


def test_self_check_revises_after_invalid_draft():
    client = ScriptedClient(["这不是 JSON", Reply(text=VALID_SUBMISSION)])
    result = run_condition("self_check", client, CLEAN_RECORD, "PROMPT", AgentConfig())
    assert result.steps == 2
    assert result.text == VALID_SUBMISSION
    assert any("不是合法的 JSON" in str(m.get("content")) for m in client.calls[1]["messages"])


def test_draft_feedback_flags_missing_entries_and_conflict():
    feedback = draft_feedback(CLEAN_RECORD, VALID_SUBMISSION)
    assert any("既没有分录也没有冲突标记" in item for item in feedback)


def test_coerce_fills_missing_keys_and_normalizes_amounts():
    guarded = coerce(
        CLEAN_RECORD,
        [],
        {
            "entries": [
                {
                    "doc_refs": "D001",
                    "debit_account": "Cash",
                    "credit_account": "Share Capital",
                    "amount": "$1,234.56",
                }
            ]
        },
    )
    assert guarded.submission["has_inconsistency"] is False
    assert guarded.submission["entries"][0]["doc_refs"] == ["D001"]
    assert guarded.submission["entries"][0]["amount"] == pytest.approx(1234.56)
    assert set(guarded.submission["balance_sheet"]) == {"assets", "liabilities", "equity"}
    assert any("缺少" in note for note in guarded.notes)


def test_unknown_condition_raises():
    with pytest.raises(ValueError):
        run_condition("nope", ScriptedClient([]), CLEAN_RECORD, "PROMPT", AgentConfig())


def test_decompose_extracts_per_document_and_merges():
    invoice = doc("D002", "customer_invoice", "Invoice Number: INV-0001 Total: $10,809.74")
    receipt = doc("D004", "expense_receipt", "Receipt Number: RCPT-0001 Total: $344.57")
    packet = record(invoice, receipt)
    replies = [
        Reply(
            text=json.dumps(
                {
                    "postings": [
                        {
                            "doc_refs": ["D002"],
                            "debit_account": "Accounts Receivable",
                            "credit_account": "Sales Revenue",
                            "amount": 10809.74,
                        }
                    ]
                }
            )
        ),
        Reply(
            text=json.dumps(
                {
                    "postings": [
                        {
                            "doc_refs": ["D004"],
                            "debit_account": "Cash",
                            "credit_account": "Accounts Payable",
                            "amount": "-344.57",
                        }
                    ]
                }
            )
        ),
    ]
    client = ScriptedClient(replies)
    result = run_condition("decompose", client, packet, "PROMPT", AgentConfig())
    entries = result.guarded.submission["entries"]
    assert len(entries) == 2
    assert {entry["doc_refs"][0] for entry in entries} == {"D002", "D004"}
    # 负金额被归一成正数
    assert all(entry["amount"] > 0 for entry in entries)
    assert result.findings == []


def test_decompose_skips_support_only_documents():
    opening = doc("D001", "opening_trial_balance", "Cash $100.00")
    bank = doc("D021", "bank_statement", "Opening Balance: $100.00")
    packet = record(opening, bank)
    client = ScriptedClient([])
    result = run_condition("decompose", client, packet, "PROMPT", AgentConfig())
    assert result.steps == 0
    assert result.guarded.submission["entries"] == []


def test_decompose_short_circuits_on_conflict():
    client = ScriptedClient([])
    result = run_condition("decompose", client, CONFLICT_RECORD, "PROMPT", AgentConfig())
    assert result.guarded.submission["has_inconsistency"] is True
    assert result.guarded.submission["entries"] == []
    assert client.calls == []
