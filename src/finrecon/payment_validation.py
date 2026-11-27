"""Paired validation replay for successive payment-allocation evidence controls."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from statistics import mean
from typing import Any

from finrecon.evidence import PacketEvidence
from finrecon.guards import coerce
from finrecon.invariants import reconcile_evidence, reconcile_with_allocation
from finrecon.payment_allocation import CheckState, PAYMENT_ALLOCATION_CODE
from finrecon.rubric import score_answer


def _changes(record: Any, *, renamed: bool = False, noise: float = 0) -> Any:
    from finbalance.benchmark.ocr_noise import perturb_ocr_text

    documents = []
    for doc in record.documents:
        text = doc.ocr_text
        if doc.doc_type == "payment_advice" and renamed:
            text = re.sub(r"(?m)^(\s*)Amount:", r"\1Payment Amount:", text)
        if noise:
            text = perturb_ocr_text(text, rate=noise, seed_key=f"{record.record_id}:{doc.doc_id}:{noise}")
        documents.append(replace(doc, ocr_text=text))
    return replace(record, documents=documents)


def _score_replay(record: Any, source: dict, findings: list, held: set[str]) -> float:
    if findings:
        text = coerce(record, findings, None).text
    elif not held and not source["has_inconsistency"]:
        text = json.dumps(source, ensure_ascii=False)
    else:
        entries = [e for e in source["entries"] if not (
            "Cash" in (e["debit_account"], e["credit_account"]) and held.intersection(e["doc_refs"])
        )]
        text = coerce(record, [], {"has_inconsistency": False, "inconsistency_codes": [],
                                  "inconsistency_notes": [], "entries": entries}).text
    return score_answer(record, text)["points"]


def audit_payment_validation(records: dict[str, Any], answers: Path, out: Path) -> dict:
    stages = ("legacy", "traced_exact", "traced_aliases", "traced_strict")
    frozen = {key: json.loads((answers / f"{key}.json").read_text(encoding="utf-8")) for key in records}

    def conditions(variant: dict[str, Any]) -> dict:
        reports = {}
        for stage in stages:
            counts: Counter[str] = Counter()
            scores = {"normal": [], "conflict": []}
            states = Counter()
            elapsed = 0.0
            packets = {}
            for key, changed in variant.items():
                original = records[key]
                start = time.perf_counter()
                packet = PacketEvidence(changed)
                if stage == "legacy":
                    findings, checks = reconcile_evidence(packet), []
                else:
                    findings, checks = reconcile_with_allocation(
                        packet, aliases=stage != "traced_exact", strict=stage == "traced_strict",
                    )
                elapsed += time.perf_counter() - start
                expected = set(original.expected_inconsistency_codes)
                detected = {f.code for f in findings}
                held = {c.document for c in checks if c.state == CheckState.NEEDS_REVIEW}
                status = "conflict" if detected else "needs_review" if held else "pass"
                states.update(c.state.value for c in checks)
                counts["normal"] += not expected
                counts["conflict"] += bool(expected)
                counts["false_alarm"] += bool(detected and not expected)
                counts["missed"] += bool(expected and status == "pass")
                counts["exact_conflict"] += bool(expected and detected == expected)
                counts["wrong_code"] += bool(expected and detected and detected != expected)
                counts["review"] += status == "needs_review"
                counts["review_normal"] += not expected and status == "needs_review"
                counts["review_conflict"] += bool(expected) and status == "needs_review"
                counts["any_advice_review"] += bool(held)
                counts["allocation_conflicts"] += PAYMENT_ALLOCATION_CODE in expected
                counts["allocation_detected"] += PAYMENT_ALLOCATION_CODE in expected & detected
                counts["allocation_false_alarm"] += (PAYMENT_ALLOCATION_CODE in detected and
                                                      PAYMENT_ALLOCATION_CODE not in expected)
                counts["allocation_review"] += PAYMENT_ALLOCATION_CODE in expected and bool(held)
                counts["allocation_detected_or_review"] += (PAYMENT_ALLOCATION_CODE in expected and
                                                           (PAYMENT_ALLOCATION_CODE in detected or bool(held)))
                score = _score_replay(original, frozen[key], findings, held)
                scores["conflict" if expected else "normal"].append(score)
                packets[key] = {"status": status, "expected_codes": sorted(expected), "observed_codes": sorted(detected),
                                "score": score, "payment_checks": [check.to_dict() for check in checks]}
            reports[stage] = {"counts": dict(counts), "advice_states": dict(states),
                              "review_rate": counts["review"] / len(variant), "seconds": round(elapsed, 4),
                              "score": round(mean(scores["normal"] + scores["conflict"]), 4),
                              "normal_score": round(mean(scores["normal"]), 4) if scores["normal"] else None,
                              "conflict_score": round(mean(scores["conflict"]), 4) if scores["conflict"] else None,
                              "packets": packets}
        return reports

    renamed = {key: _changes(row, renamed=True) for key, row in records.items()
               if PAYMENT_ALLOCATION_CODE in row.expected_inconsistency_codes}
    if not renamed:
        raise ValueError("The validation set does not contain any payment allocation conflicts")
    changed_labels = conditions(renamed)
    if changed_labels["traced_strict"]["counts"]["allocation_detected_or_review"] != len(renamed):
        raise ValueError("A renamed payment amount bypassed both detection and review")
    result = {"packets": len(records), "noise_rate": 0.02,
              "score_method": "FinBalance percentage score replaying reconciliation over the same frozen answers",
              "renamed": changed_labels, "original": conditions(records),
              "ocr_2pct": conditions({key: _changes(row, noise=0.02) for key, row in records.items()})}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
