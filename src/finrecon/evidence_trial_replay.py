"""Report fixed-answer impacts and payment review workload on validation only."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from finrecon.audit_replay import _analyze
from finrecon.evidence import PacketEvidence
from finrecon.evidence_trials import manufacturing_change, manufacturing_proofs, purchase_change, purchase_proofs
from finrecon.invariants import reconcile_with_allocation
from finrecon.payment_allocation import CheckState
from finrecon.payment_validation import _changes
from finrecon.rubric import points
from finrecon.settlement_proof import plan_settlements

_KEYS = ("exact_entry_match_count", "extra_entry_count", "missing_entry_count", "doc_refs_mismatch_count",
         "wrong_amount_count", "wrong_account_count")


def _visible(record: Any) -> Any:
    return replace(record, record_id="Packet", expected_entries=[], expected_balance_sheet=None,
                   expected_inconsistency=False, expected_inconsistency_codes=[], inconsistency_reasons=[])


def _delta(old: dict, new: dict) -> dict:
    return {key: new[key] - old[key] for key in _KEYS}


def _good_change(before: dict, after: dict) -> bool:
    delta = _delta(before, after)
    signs = [delta[_KEYS[0]], *(-delta[key] for key in _KEYS[1:])]
    return min(signs) >= 0 and any(signs)


def _workload(records: dict[str, Any], *, noise: float = 0) -> dict:
    totals = Counter()
    wrong_amounts = defaultdict(Decimal)
    for source in records.values():
        record = _visible(_changes(source, noise=noise) if noise else source)
        packet = PacketEvidence(record)
        findings, allocation = reconcile_with_allocation(packet)
        settlement = plan_settlements(record, packet, allocation)
        triage = {check.document for check in allocation if check.state == CheckState.NEEDS_REVIEW}
        pending = triage | settlement.held.keys()
        totals["allocation_review_packets"] += bool(triage)
        totals["receipt_proof_review_packets"] += bool(settlement.held)
        totals["overlap_packets"] += bool(triage and settlement.held)
        totals["any_payment_review_packets"] += bool(pending)
        totals["payment_notices_pending"] += len(pending)
        totals["pending_and_no_packet_conflict"] += bool(pending and not findings)
        totals["normal_packets_with_payment_review"] += bool(pending and not source.expected_inconsistency)
        if findings:
            continue
        for proof in settlement.verified.values():
            for part in proof.allocations:
                amount = Decimal(part.allocated.amount)
                exact = [Decimal(str(entry.amount)) for entry in source.expected_entries
                         if set(entry.doc_refs) == {proof.advice, part.invoice}
                         and (entry.debit_account, entry.credit_account) == ("Cash", "Accounts Receivable")]
                totals["eligible_release_allocations"] += 1
                if amount not in exact:
                    totals["incorrect_release_allocations"] += 1
                    totals["incorrect_releases_in_missed_conflict" if source.expected_inconsistency
                           else "incorrect_releases_in_normal_packet"] += 1
                    wrong_amounts[proof.currency] += abs(amount - exact[0]) if len(exact) == 1 else amount
    return {**totals, "packets": len(records),
            "packets_pending_per_100": 100 * totals["any_payment_review_packets"] / len(records),
            "notices_pending_per_100_packets": 100 * totals["payment_notices_pending"] / len(records),
            "incorrect_release_amount_by_currency": {k: str(v) for k, v in wrong_amounts.items()}}


def replay_evidence_trials(records: dict[str, Any], answers: Path, out: Path) -> dict:
    arms = ("settlement_release", "purchase_invoice", "manufacturing_batch")
    totals = {arm: Counter() for arm in arms}
    score_changes = defaultdict(float)
    details = {}
    for key, record in records.items():
        if record.expected_inconsistency:
            continue
        submission = json.loads((answers / f"{key}.json").read_text(encoding="utf-8"))
        visible = _visible(record)
        packet = PacketEvidence(visible)
        old_entries = submission["entries"]
        original = _analyze(record, submission, old_entries, rebuild=False)["metrics"]
        _, checks = reconcile_with_allocation(packet)
        settlement = plan_settlements(visible, packet, checks)
        if not submission["has_inconsistency"]:
            packet_rows = {}
            for arm in arms:
                counts = totals[arm]
                events = []
                entries, metrics = old_entries, original
                if arm == "settlement_release":
                    revised, rejections = settlement.finalize(old_entries)
                    if revised != old_entries:
                        after = _analyze(record, submission, revised, rebuild=True)["metrics"]
                        counts["changed_events"] += len(rejections)
                        counts["removed_rows"] += len(rejections)
                        counts["correct_changes" if _good_change(metrics, after) else "incorrect_or_unproven_changes"] += len(rejections)
                        events.extend(rejections)
                        entries, metrics = revised, after
                else:
                    purchases = arm == "purchase_invoice"
                    proofs = purchase_proofs(visible, packet) if purchases else manufacturing_proofs(visible, packet)
                    for candidate in proofs:
                        counts["proved_actions"] += 1
                        proof = candidate if purchases else candidate.proof
                        counts["proved_strict_matches"] += any(
                            (gold.debit_account, gold.credit_account, gold.amount) ==
                            (proof.debit, proof.credit, float(proof.amount))
                            and set(gold.doc_refs) == set(proof.documents)
                            for gold in record.expected_entries
                        )
                        change = purchase_change(candidate, entries) if purchases else manufacturing_change(candidate, entries)
                        if change is None:
                            continue
                        revised = change.apply(entries)
                        after = _analyze(record, submission, revised, rebuild=True)["metrics"]
                        correct = _good_change(metrics, after)
                        counts["correct_changes" if correct else "incorrect_or_unproven_changes"] += 1
                        counts["changed_events"] += 1
                        counts["removed_rows"] += len(change.removed)
                        counts["added_rows"] += change.add
                        events.append({"action": change.proof.action, "posting": change.proof.to_entry(),
                                       "removed": [entries[i] for i in change.removed], "added": change.add,
                                       "correct": correct, "delta": _delta(metrics, after)})
                        entries, metrics = revised, after
                if not events:
                    continue
                delta = _delta(original, metrics)
                counts.update(delta)
                counts["changed_packets"] += 1
                sheet_before = original["final_balance_sheet_matches"]
                sheet_after = metrics["final_balance_sheet_matches"]
                counts["balance_sheets_restored"] += not sheet_before and sheet_after
                counts["balance_sheets_lost"] += sheet_before and not sheet_after
                score_changes[arm] += points(metrics) - points(original)
                packet_rows[arm] = {"events": events, "delta": delta, "balance_restored": not sheet_before and sheet_after}
            if packet_rows:
                details[key] = packet_rows
    normal = sum(not record.expected_inconsistency for record in records.values())
    result = {"packets": len(records), "normal_packets": normal,
              "arms": {arm: {**totals[arm], "overall_score_change": score_changes[arm] / len(records),
                             "normal_score_change": score_changes[arm] / normal} for arm in arms},
              "payment_review": {"original": _workload(records), "ocr_2pct": _workload(records, noise=.02)},
              "details": details}
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
