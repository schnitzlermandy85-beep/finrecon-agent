"""建议性守卫：把模型输出整理成"可评分"的结构，并记录每一处改动。

守卫只做两类事：
1. **强制一致性**：勾稽检查已经证明冲突时，不允许模型说"没问题"；
2. **结构补全**：缺 key、金额是字符串、重复字段等格式问题。

任何语义修正（改科目、改金额、补分录）都不做——那会污染实验结果。
每一处改动都写进 ``overrides``，报告里必须列出。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from finrecon.checks import Finding
from finrecon.repair import extract_json_text

EMPTY_BALANCE_SHEET = {"assets": {}, "liabilities": {}, "equity": {}}
REQUIRED_KEYS = ("has_inconsistency", "inconsistency_codes", "inconsistency_notes", "entries", "balance_sheet")


@dataclass
class Guarded:
    submission: dict[str, Any]
    text: str
    overrides: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_submission_object(text: str) -> dict[str, Any] | None:
    """从模型输出里取 JSON 对象；不做任何语义修复。"""
    body = extract_json_text(text)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").strip()
        try:
            return round(float(cleaned), 2)
        except ValueError:
            return None
    return None


def _normalize_entries(entries: Any) -> tuple[list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    if not isinstance(entries, list):
        return [], ["entries 不是列表，已置空"]
    cleaned: list[dict[str, Any]] = []
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            notes.append(f"entries[{index}] 不是对象，已丢弃")
            continue
        amount = _number(item.get("amount"))
        if amount is None:
            notes.append(f"entries[{index}] 金额不可解析（{item.get('amount')!r}），已丢弃")
            continue
        refs = item.get("doc_refs") or []
        if isinstance(refs, str):
            refs = [refs]
        cleaned.append(
            {
                "doc_refs": [str(ref) for ref in refs if str(ref).strip()],
                "debit_account": str(item.get("debit_account", "")).strip(),
                "credit_account": str(item.get("credit_account", "")).strip(),
                "amount": amount,
            }
        )
    return cleaned, notes


def _allowed_accounts() -> set[str]:
    try:
        from finbalance.accounts import ACCOUNT_TYPES
    except Exception:  # pragma: no cover - 上游可选
        return set()
    return set(ACCOUNT_TYPES)


def coerce(record: Any, findings: list[Finding], submission: dict[str, Any] | None) -> Guarded:
    """把模型输出整理成可评分结构。"""
    overrides: list[str] = []
    notes: list[str] = []
    payload: dict[str, Any] = dict(submission or {})

    for key in REQUIRED_KEYS:
        if key not in payload:
            payload[key] = [] if key in ("inconsistency_codes", "inconsistency_notes", "entries") else False
            notes.append(f"缺少 {key}，已补默认值")

    entries, entry_notes = _normalize_entries(payload.get("entries"))
    notes.extend(entry_notes)
    payload["entries"] = entries

    balance_sheet = payload.get("balance_sheet")
    if not isinstance(balance_sheet, dict):
        payload["balance_sheet"] = dict(EMPTY_BALANCE_SHEET)
        notes.append("balance_sheet 结构非法，已置空")
    else:
        payload["balance_sheet"] = {
            section: dict(balance_sheet.get(section) or {})
            if isinstance(balance_sheet.get(section), dict)
            else {}
            for section in ("assets", "liabilities", "equity")
        }

    codes = payload.get("inconsistency_codes")
    if isinstance(codes, str):
        codes = [codes]
    payload["inconsistency_codes"] = [str(code) for code in codes] if isinstance(codes, list) else []

    payload["has_inconsistency"] = bool(payload.get("has_inconsistency"))

    allowed = _allowed_accounts()
    if allowed:
        unknown = sorted(
            {
                account
                for entry in entries
                for account in (entry["debit_account"], entry["credit_account"])
                if account not in allowed
            }
        )
        if unknown:
            notes.append(f"使用了科目表外账户：{', '.join(unknown)}")

    # ---- 报表由账务引擎重建：资产负债表是机械计算，不该让 7B 心算
    if entries and not findings:
        from finrecon.tools import check_ledger

        ledger = check_ledger(record, entries)
        reconstructed = (ledger or {}).get("reconstructed_balance_sheet")
        if isinstance(reconstructed, dict) and all(
            section in reconstructed for section in ("assets", "liabilities", "equity")
        ):
            payload["balance_sheet"] = {
                section: dict(reconstructed.get(section) or {})
                for section in ("assets", "liabilities", "equity")
            }
            overrides.append("balance_sheet 由账务引擎按分录重建")
        elif (ledger or {}).get("ok") is False:
            notes.append(f"账务引擎拒绝这些分录：{ledger.get('errors') or ledger.get('error')}")

    # ---- 强制一致性：勾稽已证明冲突，模型不能否认
    if findings:
        expected_codes = [finding.code for finding in findings]
        if not payload["has_inconsistency"]:
            overrides.append("勾稽检查已判定冲突，模型的 has_inconsistency=false 被改写为 true")
        payload["has_inconsistency"] = True
        if not set(expected_codes).issubset(set(payload["inconsistency_codes"])):
            overrides.append(
                f"冲突代码被改写为勾稽结论：{payload['inconsistency_codes']} -> {expected_codes}"
            )
            payload["inconsistency_codes"] = expected_codes
        if entries:
            overrides.append("冲突包必须停止入账，模型给出的分录被清空")
        payload["entries"] = []
        payload["balance_sheet"] = dict(EMPTY_BALANCE_SHEET)
        if not payload["inconsistency_notes"]:
            payload["inconsistency_notes"] = [finding.detail for finding in findings]

    text = json.dumps(payload, ensure_ascii=False)
    return Guarded(submission=payload, text=text, overrides=overrides, notes=notes)
