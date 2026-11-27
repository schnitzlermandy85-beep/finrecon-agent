"""Compare deposit refund release and human review outcomes on frozen answers."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from finrecon.audit_replay import _analyze
from finrecon.clients import ChatClient
from finrecon.deposit_refund import apply_refund, discover_refunds, review_refund
from finrecon.evidence import PacketEvidence, number
from finrecon.evidence_trials import release_manufacturing
from finrecon.invariants import reconcile_with_allocation
from finrecon.posting_controls import CONTROLS, release_posting_controls
from finrecon.settlement_proof import plan_settlements

ARMS = ("baseline", "tools", "tools_and_agent")


def _strict(posting: dict, another: dict) -> bool:
    return (set(posting["doc_refs"]) == set(another["doc_refs"])
            and all(posting[key] == another[key] for key in ("debit_account", "credit_account", "amount")))


def replay_deposit_refunds(records: dict[str, Any], answers: Path, client: ChatClient, out: Path,
                           *, workers: int = 6) -> dict:
    def one(item: tuple[str, Any]) -> tuple[str, dict] | None:
        key, record = item
        if record.expected_inconsistency:
            return None
        packet = PacketEvidence(record)
        visible = replace(record, expected_entries=[], expected_balance_sheet=None, expected_inconsistency=False,
                          expected_inconsistency_codes=[], inconsistency_reasons=[], record_id="Packet")
        cases = discover_refunds(visible, packet)
        if not cases and not any(row.label == "security_deposit_refund" for row in record.expected_entries):
            return None
        submission = json.loads((answers / f"{key}.json").read_text(encoding="utf-8"))
        baseline = submission["entries"]
        _, checks = reconcile_with_allocation(packet)
        baseline = plan_settlements(visible, packet, checks).merge(baseline)
        baseline, _ = release_manufacturing(visible, packet, baseline)
        baseline, _ = release_posting_controls(visible, packet, baseline, tuple(CONTROLS))
        gold = [row["posting"] for row in _analyze(record, submission, baseline, rebuild=True)
                ["entry_diagnostics"]["expected_entries"] if row["posting"]["label"] == "security_deposit_refund"]
        base = _analyze(record, submission, baseline, rebuild=True)
        arms = {}
        for arm in ARMS:
            entries = baseline
            counts: Counter = Counter()
            bad_amounts = defaultdict(Decimal)
            pending_amounts = defaultdict(Decimal)
            treatment = []
            if arm != "baseline":
                for case in cases:
                    review = review_refund(case, packet, client if arm == "tools_and_agent" else None)
                    counts["unit_conflicts_approved"] += bool(review.accepted and case.issue == "unit_conflict")
                    counts["agent_calls"] += arm == "tools_and_agent" and case.issue == "unit_conflict"
                    counts["agent_tokens"] += review.tokens
                    current = _analyze(record, submission, entries, rebuild=True)
                    entries, removed, added = apply_refund(entries, case, review)
                    counts["accepted"] += review.accepted
                    counts["pending"] += not review.accepted
                    counts["unit_conflicts_pending"] += bool(not review.accepted and case.issue == "unit_conflict")
                    if not review.accepted and case.amount is not None:
                        pending_amounts[case.currency] += case.amount
                    for row in removed:
                        matches = [p for p in current["entry_diagnostics"]["predicted_entries"] if _strict(p["posting"], row)]
                        good = bool(matches) and all(p["status"] == "extra" for p in matches)
                        counts["correct_removals" if good else "incorrect_removals"] += 1
                    if added:
                        good = any(_strict(expected, added) for expected in gold)
                        counts["correct_additions" if good else "incorrect_additions"] += 1
                        if not good:
                            bad_amounts[case.currency] += case.amount
                    treatment.append({"case": asdict(case), "review": asdict(review),
                                      "removed": removed, "added": added})
            final = _analyze(record, submission, entries, rebuild=True)
            detail = final["entry_diagnostics"]
            counts["strict_match"] = sum(row["status"] == "exact" for row in detail["expected_entries"]
                                         if row["posting"]["label"] == "security_deposit_refund")
            counts["strict_gain"] = final["metrics"]["exact_entry_match_count"] - base["metrics"]["exact_entry_match_count"]
            counts["missed_refunds"] = len(gold) - counts["strict_match"]
            for row in detail["predicted_entries"]:
                if row["status"] != "extra":
                    continue
                entry = row["posting"]
                if (entry["debit_account"], entry["credit_account"]) != ("Cash", "Security Deposits Payable"):
                    continue
                matches = [case for case in cases if case.refund in entry["doc_refs"]
                           and case.amount == number(str(entry["amount"]))]
                if len(matches) == 1:
                    counts["reversed_extras_released"] += 1
                    bad_amounts[matches[0].currency] += matches[0].amount
            arms[arm] = {"counts": counts, "misreleased_amount_by_currency": bad_amounts,
                         "pending_amount_by_currency": pending_amounts, "treatment": treatment}
        return key, {"expected": gold, "cases": [asdict(case) for case in cases], "arms": arms}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        details = dict(row for row in pool.map(one, records.items()) if row is not None)
    summary = {}
    for arm in ARMS:
        counts = Counter()
        for data in details.values():
            counts.update(data["arms"][arm]["counts"])
        row = {"counts": dict(counts)}
        for field in ("misreleased_amount_by_currency", "pending_amount_by_currency"):
            totals = defaultdict(Decimal)
            for detail in details.values():
                for currency, amount in detail["arms"][arm][field].items():
                    totals[currency] += amount
            row[field] = {currency: str(amount) for currency, amount in totals.items()}
        summary[arm] = row
    result = {"validation_packets": len(records), "refund_expected": sum(len(d["expected"]) for d in details.values()),
              "unit_conflicts": sum(c["issue"] == "unit_conflict" for d in details.values() for c in d["cases"]),
              "arms": summary, "details": details}
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str)+"\n", encoding="utf-8")
    return result
