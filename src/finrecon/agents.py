"""三种作答条件的 Agent 实现（对齐课程方案的三组对照）。

- ``direct``     ：一次直接作答，模型只看到官方题面
- ``self_check`` ：作答 → 确定性自查（JSON/账务/科目）→ 一轮修订
- ``tool_agent`` ：作答前先做确定性勾稽，模型可用原生工具核对，再定稿

三者共享同一份预算与上下文管理，差别只在"给了模型什么信息"，
这样比较出来的增益才可以归因到工具，而不是提示词长度。
"""

from __future__ import annotations

import json
import math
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
    evidence_batch_size: int = 3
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
    extraction: list[dict[str, Any]] = field(default_factory=list)
    citation_changes: list[dict[str, Any]] = field(default_factory=list)
    ownership_changes: list[dict[str, Any]] = field(default_factory=list)
    audit: dict[str, Any] = field(default_factory=dict)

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
            "extraction": self.extraction,
            "citation_changes": self.citation_changes,
            "ownership_changes": self.ownership_changes,
            "audit": self.audit,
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
    return _decompose(client, record, config, "decompose", reconcile(record))


def run_indexed_decompose(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    """Resolve posted evidence first and retain the per-document posting extractor."""
    return _decompose(client, record, config, "indexed_decompose", _indexed_findings(record))


def _indexed_findings(record: Any) -> list[Finding]:
    from finrecon.evidence import PacketEvidence
    from finrecon.invariants import reconcile_evidence

    return reconcile_evidence(PacketEvidence(record))


def _decompose(
    client: ChatClient, record: Any, config: AgentConfig, condition: str, findings: list[Finding],
) -> AgentResult:
    from finrecon.prompts import decompose_prompt
    from finrecon.rules import apply_conventions, deterministic_entries, enrich

    usage: dict[str, int] = {}
    steps = 0

    if findings:
        # 冲突包：直接按契约输出，不做分录抽取（避免多记）
        text = json.dumps(coerce(record, findings, None).submission, ensure_ascii=False)
        return _finalize(condition, record, text, findings, [], 0, usage)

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
    result = _finalize(condition, record, text, findings, [], steps, usage)
    result.guarded.notes.extend(convention_notes)
    return result


CONDITIONS["decompose"] = run_decompose
CONDITIONS["indexed_decompose"] = run_indexed_decompose


def run_evidence_agent(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    """Check indexed evidence, extract bounded batches, then post to the shared ledger."""
    from finrecon.evidence import DocumentEvidence, PacketEvidence
    from finrecon.invariants import reconcile_evidence
    from finrecon.prompts import evidence_prompt
    from finrecon.rules import apply_conventions, deterministic_entries

    if config.evidence_batch_size < 1:
        raise ValueError("evidence_batch_size must be positive")
    packet = PacketEvidence(record)
    findings = reconcile_evidence(packet)
    usage: dict[str, int] = {}
    steps = 0
    notes: list[str] = []
    if findings:
        text = coerce(record, findings, None).text
        return _finalize("evidence_agent", record, text, findings, [], steps, usage)

    deterministic = deterministic_entries(record)
    payroll_covered = {
        entry["doc_refs"][0] for entry in deterministic if entry["debit_account"] == "Salaries Expense"
    }
    support_only = SUPPORT_ONLY | {"secondary_copy", "memo", "tax_exemption_certificate", "ssp_rate_card"}
    sources = [doc for doc in packet.documents if doc.kind not in support_only and doc.doc_id not in payroll_covered]
    all_doc_ids = {doc.doc_id for doc in packet.documents}
    accounts = set(record.allowed_accounts)

    def extract(documents: list[DocumentEvidence]) -> list[dict[str, Any]]:
        nonlocal steps
        steps += 1
        reply = client.chat(
            [{"role": "user", "content": evidence_prompt(record, packet, documents)}],
            temperature=config.temperature,
            max_tokens=min(config.max_tokens, config.decompose_max_tokens * len(documents)),
            timeout=config.timeout,
        )
        _add_usage(usage, reply.usage)
        parsed = parse_submission_object(reply.text) or {}
        supplied = parsed.get("documents")
        ids = {doc.doc_id for doc in documents}
        groups = {}
        if isinstance(supplied, list):
            for group in supplied:
                if not isinstance(group, dict) or not isinstance(group.get("doc_id"), str):
                    continue
                doc_id, postings = group["doc_id"], group.get("postings")
                if doc_id in ids and isinstance(postings, list):
                    groups[doc_id] = postings

        result = []
        for doc in documents:
            if doc.doc_id not in groups:
                if len(documents) > 1:
                    result.extend(extract([doc]))
                else:
                    notes.append(f"Missing valid extraction for {doc.doc_id}")
                continue
            for entry in _parse_postings(json.dumps({"postings": groups[doc.doc_id]})):
                debit, credit = entry["debit_account"], entry["credit_account"]
                if debit not in accounts or credit not in accounts or debit == credit or not math.isfinite(entry["amount"]):
                    continue
                entry["doc_refs"] = list(dict.fromkeys([doc.doc_id] + [ref for ref in entry["doc_refs"] if ref in all_doc_ids]))
                result.append(entry)
        return result

    postings = []
    for start in range(0, len(sources), config.evidence_batch_size):
        postings.extend(extract(sources[start:start + config.evidence_batch_size]))
    postings.extend(entry for entry in deterministic if {entry["debit_account"], entry["credit_account"]} <= accounts)
    unique = {}
    for entry in postings:
        # Equal amounts on different source documents can be distinct transactions.
        key = (entry["doc_refs"][0], entry["debit_account"], entry["credit_account"], entry["amount"])
        if key not in unique:
            unique[key] = entry
        else:
            saved = unique[key]
            saved["doc_refs"] = list(dict.fromkeys(saved["doc_refs"] + entry["doc_refs"]))
    entries, convention_notes = apply_conventions(record, list(unique.values()))
    text = json.dumps({
        "has_inconsistency": False, "inconsistency_codes": [], "inconsistency_notes": [],
        "entries": entries, "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
    }, ensure_ascii=False)
    result = _finalize("evidence_agent", record, text, [], [], steps, usage)
    result.guarded.notes.extend(notes + convention_notes)
    return result


CONDITIONS["evidence_agent"] = run_evidence_agent


def run_indexed_decompose_v2(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_v2")


def run_indexed_decompose_citations(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_citations")


def run_indexed_decompose_ownership(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_ownership")


def run_indexed_decompose_audit(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_audit")


def run_indexed_decompose_receivables(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_receivables", receivables="rules")


def run_indexed_decompose_receivables_model(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_receivables_model", receivables="model")


def run_indexed_decompose_event_ownership(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_event_ownership",
                                receivables="rules", event_ownership=True)


def run_indexed_decompose_payment_evidence(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_payment_evidence",
                                receivables="rules", event_ownership=True, payment_evidence=True)


def run_indexed_decompose_settlement_proof(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_settlement_proof", receivables="rules",
                                event_ownership=True, payment_evidence=True, settlement_proof=True)


def run_indexed_decompose_ranked_omissions(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_ranked_omissions", receivables="rules",
                                event_ownership=True, payment_evidence=True, settlement_proof=True,
                                ranked_omissions=True)


def run_indexed_decompose_posting_evidence(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_posting_evidence", receivables="rules",
                                event_ownership=True, payment_evidence=True, settlement_proof=True,
                                ranked_omissions=True, manufacturing_release=True)


def run_indexed_decompose_posting_controls(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_posting_controls", receivables="rules",
                                event_ownership=True, payment_evidence=True, settlement_proof=True,
                                ranked_omissions=True, manufacturing_release=True, posting_controls=True)


def run_indexed_decompose_deposit_refunds(
    client: ChatClient, record: Any, base_prompt: str, config: AgentConfig,
) -> AgentResult:
    return _run_indexed_journal(client, record, config, "indexed_decompose_deposit_refunds", receivables="rules",
                                event_ownership=True, payment_evidence=True, settlement_proof=True,
                                ranked_omissions=True, manufacturing_release=True, posting_controls=True,
                                deposit_refund_release=True)


def _run_indexed_journal(
    client: ChatClient, record: Any, config: AgentConfig, condition: str, *, receivables: str = "off",
    event_ownership: bool = False, payment_evidence: bool = False, settlement_proof: bool = False,
    ranked_omissions: bool = False, manufacturing_release: bool = False, posting_controls: bool = False,
    deposit_refund_release: bool = False, reconciliation: Any = None,
) -> AgentResult:
    from finrecon.evidence import PacketEvidence
    from finrecon.invariants import reconcile_evidence, reconcile_with_allocation
    from finrecon.journal import JournalPlan
    from finrecon.payment_allocation import CheckState
    from finrecon.settlement_proof import plan_settlements

    packet = PacketEvidence(record)
    if reconciliation is not None:
        findings, allocation = reconciliation
    else:
        findings, allocation = (reconcile_with_allocation(packet) if payment_evidence else (reconcile_evidence(packet), []))
    held = {check.document for check in allocation if check.state == CheckState.NEEDS_REVIEW}
    allocation_trace = [check.to_dict() for check in allocation]
    if findings:
        text = coerce(record, findings, None).text
        result = _finalize(condition, record, text, findings, [], 0, {})
        if payment_evidence:
            result.audit["payment_allocation"] = allocation_trace
        return result

    settlement = plan_settlements(record, packet, allocation) if settlement_proof else None
    if settlement:
        held.update(settlement.held)
    plan = JournalPlan(packet, record, settlement.verified if settlement else None)
    usage: dict[str, int] = {}
    trace = []
    postings = {}
    steps, remaining_retries = 0, config.max_failures
    for source in plan.sources:
        if source.doc_id in held:
            trace.append({"source": source.doc_id, "document_type": source.kind, "mode": "needs_review",
                          "entries": 0, "attempts": 0, "valid": True, "controls": ()})
            continue
        entries = plan.deterministic(source)
        mode = "deterministic" if entries else "model"
        valid = True
        attempts = 0
        if not entries:
            linked = plan.links(source)[:5]
            prompt = plan.prompt(source, linked)
            while True:
                reply = client.chat(
                    [{"role": "user", "content": prompt}], temperature=config.temperature,
                    max_tokens=min(config.max_tokens, config.decompose_max_tokens * (2 if attempts else 1)),
                    timeout=config.timeout,
                )
                steps += 1
                attempts += 1
                _add_usage(usage, reply.usage)
                decoded, valid = plan.decode(source, parse_submission_object(reply.text), linked)
                if valid or not entries:
                    entries = decoded
                if valid or attempts > 1 or remaining_retries <= 0:
                    break
                remaining_retries -= 1
                prompt += "\nYour previous reply did not fully validate. Return only a complete postings JSON object."
        trace.append({"source": source.doc_id, "document_type": source.kind, "mode": mode,
                      "entries": len(entries), "attempts": attempts, "valid": valid,
                      "controls": plan.event_controls.get(source.doc_id, ())})
        for index, entry in enumerate(entries):
            identity = (entry.source, entry.debit, entry.credit, entry.amount, frozenset(entry.citations),
                        index if mode == "deterministic" else None)
            postings.setdefault(identity, entry)

    entries = [entry.to_dict() for entry in postings.values()]
    citation_changes = []
    ownership_changes = []
    audit_enabled = condition == "indexed_decompose_audit" or receivables != "off"
    ownership_enabled = audit_enabled or condition == "indexed_decompose_ownership"
    if ownership_enabled or condition == "indexed_decompose_citations":
        from finrecon.citations import CitationResolver

        resolver = CitationResolver(packet)
        if ownership_enabled:
            sources = [posting.source for posting in postings.values()]
            entries, ownership_changes = resolver.work_order_ownership.assign(entries, sources)
        for index, entry in enumerate(entries):
            refs, reason = resolver.resolve(entry)
            if reason:
                citation_changes.append({"posting_index": index, "reason": reason,
                                         "before": entry["doc_refs"], "after": refs})
                entry["doc_refs"] = list(refs)
    audit = {}
    if audit_enabled:
        from finrecon.audit import apply_reviews, omission_queue_trace, review_journal, review_trace

        reviews = review_journal(client, record, entries, packet=packet, timeout=config.timeout,
                                 receivables=receivables, event_ownership=event_ownership,
                                 ranked_omissions=ranked_omissions)
        entries, applied = apply_reviews(entries, reviews, tuple(reviews))
        for review in reviews.values():
            steps += review.calls
            _add_usage(usage, review.usage)
        audit = {"reviews": review_trace(reviews), "applied": applied}
        if ranked_omissions:
            audit["omission_queue"] = omission_queue_trace(reviews["omission"], applied)
    if payment_evidence:
        audit["payment_allocation"] = allocation_trace
        if held:
            # A held advice can still occur as corroboration in a proposal from
            # another document. Prevent release of those settlement rows too.
            held_entries = [entry for entry in entries if "Cash" in (entry["debit_account"], entry["credit_account"])
                            and held.intersection(entry["doc_refs"])]
            entries = [entry for entry in entries if entry not in held_entries]
            audit["held_payment_entries"] = held_entries
    if settlement:
        entries, rejected = settlement.finalize(entries)
        audit["settlement_proof"] = settlement.to_dict()
        audit["settlement_proof"]["release_rejections"] = rejected
    if manufacturing_release:
        from finrecon.evidence_trials import release_manufacturing

        entries, audit["manufacturing_release"] = release_manufacturing(record, packet, entries)
    if posting_controls:
        from finrecon.posting_controls import CONTROLS, release_posting_controls

        entries, audit["posting_controls"] = release_posting_controls(record, packet, entries, tuple(CONTROLS))
    if deposit_refund_release:
        from finrecon.deposit_refund import release_deposit_refunds

        entries, audit["deposit_refunds"] = release_deposit_refunds(record, packet, entries)
    text = json.dumps({
        "has_inconsistency": False, "inconsistency_codes": [], "inconsistency_notes": [],
        "entries": entries,
        "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
    }, ensure_ascii=False)
    result = _finalize(condition, record, text, [], [], steps, usage)
    result.extraction = trace
    result.citation_changes = citation_changes
    result.ownership_changes = ownership_changes
    result.audit = audit
    if invalid := [item["source"] for item in trace if not item["valid"]]:
        result.guarded.notes.append(f"Incomplete extraction for documents: {', '.join(invalid)}")
    return result


CONDITIONS["indexed_decompose_v2"] = run_indexed_decompose_v2
CONDITIONS["indexed_decompose_citations"] = run_indexed_decompose_citations
CONDITIONS["indexed_decompose_ownership"] = run_indexed_decompose_ownership
CONDITIONS["indexed_decompose_audit"] = run_indexed_decompose_audit
CONDITIONS["indexed_decompose_receivables"] = run_indexed_decompose_receivables
CONDITIONS["indexed_decompose_receivables_model"] = run_indexed_decompose_receivables_model
CONDITIONS["indexed_decompose_event_ownership"] = run_indexed_decompose_event_ownership
CONDITIONS["indexed_decompose_payment_evidence"] = run_indexed_decompose_payment_evidence
CONDITIONS["indexed_decompose_settlement_proof"] = run_indexed_decompose_settlement_proof
CONDITIONS["indexed_decompose_ranked_omissions"] = run_indexed_decompose_ranked_omissions
CONDITIONS["indexed_decompose_posting_evidence"] = run_indexed_decompose_posting_evidence
CONDITIONS["indexed_decompose_posting_controls"] = run_indexed_decompose_posting_controls
CONDITIONS["indexed_decompose_deposit_refunds"] = run_indexed_decompose_deposit_refunds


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
