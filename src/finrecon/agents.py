"""三种作答条件的 Agent 实现（对齐课程方案的三组对照）。

- ``direct``     ：一次直接作答，模型只看到官方题面
- ``self_check`` ：作答 → 确定性自查（JSON/账务/科目）→ 一轮修订
- ``tool_agent`` ：作答前先做确定性勾稽，模型可用原生工具核对，再定稿

三者共享同一份预算与上下文管理，差别只在"给了模型什么信息"，
这样比较出来的增益才可以归因到工具，而不是提示词长度。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from finrecon.checks import Finding, reconcile
from finrecon.clients import ChatClient, Reply
from finrecon.guards import Guarded, coerce, parse_submission_object
from finrecon.prompts import assemble
from finrecon.tools import as_transcript, execute, tool_schemas

TOOL_SET: tuple[str, ...] = (
    "search_documents",
    "reconcile_packet",
    "check_ledger",
    "calculate",
)


@dataclass
class AgentConfig:
    temperature: float = 0.0
    max_tokens: int = 4096
    timeout: int = 1800
    max_steps: int = 6
    max_tool_calls: int = 4
    max_failures: int = 2
    context_char_budget: int = 14000
    revise_rounds: int = 1
    max_documents: int = 16
    decompose_max_tokens: int = 700
    tools: tuple[str, ...] = TOOL_SET


@dataclass
class AgentResult:
    condition: str
    text: str
    guarded: Guarded
    findings: list[Finding] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    truncated_context: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition": self.condition,
            "text": self.text,
            "guarded_text": self.guarded.text,
            "overrides": self.guarded.overrides,
            "notes": self.guarded.notes,
            "findings": [finding.to_dict() for finding in self.findings],
            "tool_calls": self.tool_calls,
            "steps": self.steps,
            "usage": self.usage,
            "truncated_context": self.truncated_context,
        }


def _add_usage(total: dict[str, int], usage: dict[str, int]) -> None:
    for key, value in (usage or {}).items():
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


def _trim(messages: list[dict[str, Any]], budget: int) -> tuple[list[dict[str, Any]], int]:
    """保留任务消息 + 最近若干轮，避免工具结果把上下文撑爆。"""
    if len(messages) <= 2:
        return messages, 0
    head = messages[:1]
    used = sum(len(str(message.get("content", ""))) for message in head)
    tail: list[dict[str, Any]] = []
    for message in reversed(messages[1:]):
        size = len(str(message.get("content", "")))
        if tail and used + size > budget:
            break
        tail.append(message)
        used += size
    trimmed = len(messages) - len(head) - len(tail)
    return head + list(reversed(tail)), trimmed


def draft_feedback(record: Any, text: str) -> list[str]:
    """确定性自查：只看格式、账务恒等式与科目合法性。"""
    submission = parse_submission_object(text)
    if submission is None:
        return ["输出不是合法的 JSON 对象，必须返回严格 JSON。"]
    feedback: list[str] = []
    entries = submission.get("entries") or []
    if not isinstance(entries, list):
        return ["entries 必须是列表。"]
    if entries:
        from finrecon.tools import check_ledger

        ledger = check_ledger(record, entries)
        if not ledger.get("ok"):
            problems = ledger.get("errors") or ledger.get("error")
            feedback.append(f"账务试算未通过：{problems}")
        try:
            from finbalance.accounts import ACCOUNT_TYPES

            unknown = sorted(
                {
                    str(account)
                    for entry in entries
                    if isinstance(entry, dict)
                    for account in (
                        entry.get("debit_account"),
                        entry.get("credit_account"),
                    )
                    if account and str(account) not in ACCOUNT_TYPES
                }
            )
            if unknown:
                feedback.append(f"使用了科目表外账户：{', '.join(unknown)}，必须换成允许的科目名。")
        except Exception:  # pragma: no cover - 上游可选
            pass
    if not entries and not submission.get("has_inconsistency"):
        feedback.append("既没有分录也没有冲突标记，请检查是否漏记或漏报冲突。")
    return feedback


def _finalize(
    condition: str,
    record: Any,
    text: str,
    findings: list[Finding],
    tool_calls: list[dict[str, Any]],
    steps: int,
    usage: dict[str, int],
    truncated: int = 0,
) -> AgentResult:
    guarded = coerce(record, findings, parse_submission_object(text))
    return AgentResult(
        condition=condition,
        text=text,
        guarded=guarded,
        findings=findings,
        tool_calls=tool_calls,
        steps=steps,
        usage=usage,
        truncated_context=truncated,
    )


def run_direct(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig
) -> AgentResult:
    messages = [{"role": "user", "content": base_prompt}]
    reply: Reply = client.chat(
        messages,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        timeout=config.timeout,
    )
    usage: dict[str, int] = {}
    _add_usage(usage, reply.usage)
    return _finalize("direct", record, reply.text, [], [], 1, usage)


def run_self_check(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig
) -> AgentResult:
    prompt = assemble(base_prompt, record=record)
    messages = [{"role": "user", "content": prompt}]
    reply: Reply = client.chat(
        messages,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        timeout=config.timeout,
    )
    usage: dict[str, int] = {}
    _add_usage(usage, reply.usage)
    text = reply.text
    steps = 1

    feedback = draft_feedback(record, text)
    rounds = 0
    while feedback and rounds < config.revise_rounds:
        rounds += 1
        messages = [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": text[:4000]},
            {
                "role": "user",
                "content": (
                    "自查发现以下问题，请据此修正并重新输出**完整**的最终 JSON：\n- "
                    + "\n- ".join(feedback)
                ),
            },
        ]
        reply = client.chat(
            messages,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout=config.timeout,
        )
        _add_usage(usage, reply.usage)
        text = reply.text
        steps += 1
        feedback = draft_feedback(record, text)

    return _finalize("self_check", record, text, [], [], steps, usage)


def run_tool_agent(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig
) -> AgentResult:
    findings = reconcile(record)
    prompt = assemble(base_prompt, record=record, findings=findings, tools=config.tools)
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]

    usage: dict[str, int] = {}
    tool_calls: list[dict[str, Any]] = []
    failures = 0
    truncated = 0
    text = ""
    steps = 0

    for step in range(config.max_steps):
        steps = step + 1
        reply = client.chat(
            messages,
            tools=tool_schemas(config.tools),
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout=config.timeout,
        )
        _add_usage(usage, reply.usage)

        if not reply.wants_tool:
            text = reply.text
            break

        if len(tool_calls) + len(reply.tool_calls) > config.max_tool_calls:
            messages.append(
                {
                    "role": "user",
                    "content": "工具调用次数已达上限。不要再调用工具，立即输出最终 JSON 答案。",
                }
            )
            reply = client.chat(
                messages,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                timeout=config.timeout,
            )
            _add_usage(usage, reply.usage)
            steps += 1
            text = reply.text
            break

        messages.append({"role": "assistant", "content": reply.text or "（调用工具）"})
        for call in reply.tool_calls:
            result = execute(record, call.name, call.arguments)
            tool_calls.append(
                {"tool": call.name, "arguments": call.arguments, "ok": result.get("ok")}
            )
            if not result.get("ok"):
                failures += 1
            messages.append({"role": "user", "content": as_transcript(call.name, result)})

        messages, removed = _trim(messages, config.context_char_budget)
        truncated += removed

        if failures >= config.max_failures:
            messages.append(
                {"role": "user", "content": "工具连续失败。停止调用工具，立即输出最终 JSON 答案。"}
            )
            reply = client.chat(
                messages,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                timeout=config.timeout,
            )
            _add_usage(usage, reply.usage)
            steps += 1
            text = reply.text
            break

    if not text:
        messages.append(
            {"role": "user", "content": "请立即输出最终 JSON 答案，不要再调用工具。"}
        )
        reply = client.chat(
            messages,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout=config.timeout,
        )
        _add_usage(usage, reply.usage)
        steps += 1
        text = reply.text

    return _finalize("tool_agent", record, text, findings, tool_calls, steps, usage, truncated)


CONDITIONS = {
    "direct": run_direct,
    "self_check": run_self_check,
    "tool_agent": run_tool_agent,
    "decompose": None,  # 在下方定义后回填
}


# 不需要单独出的单据类型：期初余额、银行流水、生产工单、说明/取消类
SUPPORT_ONLY = frozenset(
    {
        "opening_trial_balance",
        "bank_statement",
        "production_batch_sheet",
        "cancellation_note",
        "service_period_memo",
        "retainer_agreement_memo",
    }
)


def _parse_postings(text: str) -> list[dict[str, Any]]:
    submission = parse_submission_object(text)
    if submission is None:
        return []
    raw = submission.get("postings")
    if not isinstance(raw, list):
        return []
    postings: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        amount = item.get("amount")
        try:
            amount = round(abs(float(str(amount).replace("$", "").replace(",", ""))), 2)
        except (TypeError, ValueError):
            continue
        debit = str(item.get("debit_account", "")).strip()
        credit = str(item.get("credit_account", "")).strip()
        if not debit or not credit or amount <= 0:
            continue
        refs = item.get("doc_refs") or []
        if isinstance(refs, str):
            refs = [refs]
        postings.append(
            {
                "doc_refs": [str(ref) for ref in refs if str(ref).strip()],
                "debit_account": debit,
                "credit_account": credit,
                "amount": amount,
            }
        )
    return postings


def _merge_postings(postings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, float], dict[str, Any]] = {}
    for posting in postings:
        key = (posting["debit_account"], posting["credit_account"], posting["amount"])
        if key in merged:
            refs = merged[key]["doc_refs"]
            for ref in posting["doc_refs"]:
                if ref not in refs:
                    refs.append(ref)
        else:
            merged[key] = dict(posting)
    return list(merged.values())


def run_decompose(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig
) -> AgentResult:
    """逐单据抽取分录，再合并；报表交给账务引擎重建。

    针对 A 包的失败模式：13 笔业务只写 6 笔、金额写成负数、报表把损益科目塞进权益。
    一次只问一张单据，上下文小、职责单一，覆盖率显著高于一次性长 prompt。
    """
    from finrecon.prompts import decompose_prompt
    from finrecon.rules import apply_conventions, deterministic_entries, enrich

    findings = reconcile(record)
    usage: dict[str, int] = {}
    steps = 0

    if findings:
        # 冲突包：直接按契约输出，不做分录抽取（避免多记）
        text = json.dumps(coerce(record, findings, None).submission, ensure_ascii=False)
        return _finalize("decompose", record, text, findings, [], 0, usage)

    documents = [
        doc
        for doc in record.documents
        if doc.doc_type not in SUPPORT_ONLY and doc.doc_type != "payroll_summary"
    ]
    documents = documents[: config.max_documents]
    postings: list[dict[str, Any]] = []
    failures = 0

    for document in documents:
        steps += 1
        reply = client.chat(
            [{"role": "user", "content": decompose_prompt(record, document)}],
            temperature=config.temperature,
            max_tokens=config.decompose_max_tokens,
            timeout=config.timeout,
        )
        _add_usage(usage, reply.usage)
        parsed = _parse_postings(reply.text)
        if not parsed and "postings" not in (reply.text or ""):
            failures += 1
        postings.extend(parsed)
        if failures >= config.max_failures:
            break

    # 工资/完工转出/进项税按字段直接生成，再补凭证链与 COGS，最后纠正两类科目错误
    entries = enrich(record, _merge_postings(postings) + deterministic_entries(record))
    entries, convention_notes = apply_conventions(record, entries)
    submission = {
        "has_inconsistency": False,
        "inconsistency_codes": [],
        "inconsistency_notes": [],
        "entries": entries,
        "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
    }
    text = json.dumps(submission, ensure_ascii=False)
    result = _finalize("decompose", record, text, findings, [], steps, usage)
    result.guarded.notes.extend(convention_notes)
    return result


CONDITIONS["decompose"] = run_decompose


def run_condition(
    condition: str,
    client: ChatClient,
    record: Any,
    base_prompt: str,
    config: AgentConfig,
) -> AgentResult:
    runner = CONDITIONS.get(condition)
    if runner is None:
        raise ValueError(f"未知条件 {condition}，可选：{sorted(CONDITIONS)}")
    return runner(client, record, base_prompt, config)


def summarize(result: AgentResult) -> dict[str, Any]:
    return {
        "condition": result.condition,
        "steps": result.steps,
        "tool_calls": len(result.tool_calls),
        "usage": result.usage,
        "overrides": result.guarded.overrides,
        "notes": result.guarded.notes[:5],
        "findings": [finding.code for finding in result.findings],
        "submission_keys": sorted(result.guarded.submission),
        "entries": len(result.guarded.submission.get("entries") or []),
        "has_inconsistency": bool(result.guarded.submission.get("has_inconsistency")),
    }


def dump(result: AgentResult) -> str:
    return json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
