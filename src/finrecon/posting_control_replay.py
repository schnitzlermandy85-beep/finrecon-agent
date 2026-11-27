"""Compare a single posting control against the previous frozen journal."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from finrecon.audit_replay import _analyze
from finrecon.evidence import PacketEvidence
from finrecon.evidence_trials import release_manufacturing
from finrecon.invariants import reconcile_with_allocation
from finrecon.posting_controls import CONTROLS
from finrecon.rubric import points
from finrecon.settlement_proof import plan_settlements

_METRICS = ("exact_entry_match_count", "extra_entry_count", "missing_entry_count", "doc_refs_mismatch_count",
            "wrong_account_count", "wrong_amount_count")


def replay_posting_control(records: dict[str, Any], answers: Path, tool: str, out: Path) -> dict:
    total, details = Counter(), {}
    counts = {phase: Counter() for phase in ("before", "after")}
    score_gain, baseline_points = 0.0, 0.0
    normal = 0
    tools = tuple(CONTROLS) if tool == "combined" else (tool,)
    for key, record in records.items():
        submission = json.loads((answers / f"{key}.json").read_text(encoding="utf-8"))
        if record.expected_inconsistency:
            baseline_points += points(_analyze(record, submission, submission["entries"], rebuild=False)["metrics"])
            continue
        normal += 1
        packet = PacketEvidence(record)
        _, checks = reconcile_with_allocation(packet)
        baseline = plan_settlements(record, packet, checks).merge(submission["entries"])
        baseline, _ = release_manufacturing(record, packet, baseline)
        base = _analyze(record, submission, baseline, rebuild=baseline != submission["entries"])
        baseline_points += points(base["metrics"])
        entries, previous, changes = baseline, base, []
        for name in tools:
            for control in CONTROLS[name](record, packet):
                total["proved_actions"] += 1
                updated = control.apply(entries)
                if updated == entries:
                    continue
                compared = _analyze(record, submission, updated, rebuild=True)
                a, b = previous["metrics"], compared["metrics"]
                delta = {metric: b[metric] - a[metric] for metric in _METRICS}
                harm = delta[_METRICS[0]] < 0 or any(delta[metric] > 0 for metric in _METRICS[1:])
                harm |= a["final_balance_sheet_matches"] and not b["final_balance_sheet_matches"]
                total["regressions"] += harm
                total["improved_actions"] += not harm and any(delta.values())
                total["neutral_actions"] += not harm and not any(delta.values())
                changes.append({"tool": name, "documents": control.documents, "basis": control.basis, "delta": delta,
                                "regression": harm})
                previous, entries = compared, updated
        for phase, evaluation in (("before", base), ("after", previous)):
            counts[phase].update((row["posting"]["label"], row["status"])
                                 for row in evaluation["entry_diagnostics"]["expected_entries"])
        if changes:
            total["changed_packets"] += 1
            a, b = base["metrics"], previous["metrics"]
            total.update({metric: b[metric] - a[metric] for metric in _METRICS})
            total["balance_sheets_restored"] += not a["final_balance_sheet_matches"] and b["final_balance_sheet_matches"]
            score_gain += points(b) - points(a)
            details[key] = changes
    result = {"tool": tool, "validation_packets": len(records), "normal_packets": normal,
              "overall_score_before": baseline_points / len(records),
              "overall_score_after": (baseline_points + score_gain) / len(records),
              "metrics_delta": dict(total), "overall_score_delta": score_gain / len(records),
              "normal_score_delta": score_gain / normal,
              "status_by_label_delta": [[label, status, counts["after"][label, status]-counts["before"][label, status]]
                                        for label, status in sorted(counts["before"].keys() | counts["after"].keys())
                                        if counts["before"][label, status] != counts["after"][label, status]],
              "details": details}
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{tool}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
