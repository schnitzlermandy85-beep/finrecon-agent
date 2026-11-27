"""Paired four-arm evaluation against the same frozen journal and auditor replies."""

from __future__ import annotations

import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from finrecon.audit import (Review, apply_reviews, duplicate_candidates, omission_queue_trace, review_duplicates,
                            review_event_ownership, review_journal, review_omissions, review_receivables, review_trace)
from finrecon.audit_evidence import enumerate_postings
from finrecon.clients import ChatClient
from finrecon.evidence import PacketEvidence
from finrecon.guards import coerce
from finrecon.rubric import points

ARMS = {"baseline": (), "duplicate_only": ("duplicate",), "omission_only": ("omission",),
        "combined": ("duplicate", "omission")}


def _analyze(record: Any, submission: dict[str, Any], entries: list[dict[str, Any]], *, rebuild: bool) -> dict[str, Any]:
    from finbalance.benchmark.analysis import analyze_submission
    from finbalance.benchmark.parser import parse_submission

    payload = {**submission, "entries": entries}
    text = coerce(record, [], payload).text if rebuild else json.dumps(payload, ensure_ascii=False)
    return analyze_submission(record, parse_submission(text), parse_success=True)


def _whole_omission(old: dict[str, Any], new: dict[str, Any], current_size: int,
                    prior_refs: set[str]) -> dict[str, Any] | None:
    for before, after in zip(old["entry_diagnostics"]["expected_entries"],
                             new["entry_diagnostics"]["expected_entries"], strict=True):
        if (before["status"] == "missing" and after["status"] == "exact"
                and after["matched_predicted_index"] == current_size - 1):
            example = after["posting"]
            if example["doc_refs"] and not prior_refs.intersection(example["doc_refs"]):
                return example
    return None


def _score_arm(record: Any, submission: dict[str, Any], base: dict[str, Any],
               original: list[dict[str, Any]], edits: list[dict[str, Any]]) -> dict[str, Any]:
    prior_refs = {ref for row in original for ref in row.get("doc_refs", [])}
    live = dict(enumerate(original))
    before = base
    counts: Counter[str] = Counter()
    reviewed = []
    for edit in edits:
        adding = edit["kind"] == "add"
        if adding:
            live[len(original) + len(reviewed)] = edit["entry"]
        else:
            del live[edit["index"]]
        after = _analyze(record, submission, list(live.values()), rebuild=True)
        a, b = before["metrics"], after["metrics"]
        verdict = "incorrect_add" if adding else "incorrect_remove"
        whole = None
        if adding and b["exact_entry_match_count"] > a["exact_entry_match_count"] and b["extra_entry_count"] <= a["extra_entry_count"]:
            verdict = "correct_add"
            whole = _whole_omission(before, after, len(live), prior_refs)
            if whole is not None:
                counts["whole_omission_recovered"] += 1
        if (not adding and b["extra_entry_count"] < a["extra_entry_count"]
                and b["exact_entry_match_count"] >= a["exact_entry_match_count"]
                and b["missing_entry_count"] <= a["missing_entry_count"]):
            verdict = "correct_remove"
        counts[verdict] += 1
        reviewed.append({**edit, "verdict": verdict, "whole_omission": whole})
        before = after
    final = before["metrics"]
    return {"points": round(points(final), 2), "extra": final["extra_entry_count"],
            "missing": final["missing_entry_count"], "exact": final["exact_entry_match_count"],
            **counts, "edits": reviewed}


def replay_audit(records: dict[str, Any], client: ChatClient, answers: Path, out_dir: Path, *, workers: int = 1) -> dict[str, Any]:
    """Review each answer once, then replay both proposed edit sets into four arms."""
    started = time.perf_counter()
    if not records or workers < 1:
        raise ValueError("Replay needs validation records and a positive worker count")

    def one(item: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        packet_id, record = item
        submission = json.loads((answers / f"{packet_id}.json").read_text(encoding="utf-8"))
        entries = submission["entries"]
        visible = replace(record, record_id="Packet", expected_entries=[], expected_balance_sheet=None,
                          expected_inconsistency=False, expected_inconsistency_codes=[], inconsistency_reasons=[])
        reviews = ({role: Review() for role in ("duplicate", "omission")} if submission["has_inconsistency"]
                   else review_journal(client, visible, entries))
        base = _analyze(record, submission, entries, rebuild=False)
        for_arm = {}
        for name, roles in ARMS.items():
            _, edits = apply_reviews(entries, reviews, roles)
            for_arm[name] = _score_arm(record, submission, base, entries, edits)
        return packet_id, {"arms": for_arm, "reviews": review_trace(reviews)}

    with ThreadPoolExecutor(max_workers=workers) as executor:
        packets = dict(executor.map(one, records.items()))
    totals = {}
    for name, roles in ARMS.items():
        rows = [packet["arms"][name] for packet in packets.values()]
        calls = [packet["reviews"][role] for packet in packets.values() for role in roles]
        totals[name] = {"mean_score": round(sum(row["points"] for row in rows) / len(rows), 2),
                        **{key: sum(row.get(key, 0) for row in rows) for key in
                           ("extra", "missing", "exact", "correct_add", "incorrect_add", "correct_remove",
                            "incorrect_remove", "whole_omission_recovered")},
                        "audit_calls": sum(call["calls"] for call in calls),
                        "audit_tokens": sum(call["usage"].get("total_tokens", 0) for call in calls),
                        "audit_call_seconds": round(sum(call["seconds"] for call in calls), 3)}
    result = {"packets": len(packets), "model": client.model, "workers": workers,
              "wall_seconds": round(time.perf_counter() - started, 3), "arms": totals, "details": packets}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def replay_receivables(records: dict[str, Any], client: ChatClient, answers: Path, out_dir: Path, *,
                       workers: int = 1) -> dict[str, Any]:
    """Compare deletion routes against the same journal and legacy audit replies."""
    started = time.perf_counter()
    arms = {
        "existing_audit": ("duplicate",),
        "expanded_rules": ("duplicate", "receivable_rule"),
        "expanded_model": ("duplicate", "receivable_model"),
    }

    def one(item: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        packet_id, record = item
        submission = json.loads((answers / f"{packet_id}.json").read_text(encoding="utf-8"))
        entries = submission["entries"]
        base = _analyze(record, submission, entries, rebuild=False)
        if submission["has_inconsistency"]:
            return packet_id, {"extra": 0, "arms": {}}
        visible = replace(record, record_id="Packet", expected_entries=[], expected_balance_sheet=None,
                          expected_inconsistency=False, expected_inconsistency_codes=[], inconsistency_reasons=[])
        packet = PacketEvidence(visible)
        reviews = {"duplicate": review_duplicates(client, enumerate_postings(visible, packet), packet, entries)}
        reviews.update(review_receivables(client, visible, packet, entries, "rules"))
        reviews.update(review_receivables(client, visible, packet, entries, "model"))
        extra = {i for i, row in enumerate(base["entry_diagnostics"]["predicted_entries"])
                 if row["status"] == "extra"}
        cases = {}
        for name, roles in arms.items():
            _, edits = apply_reviews(entries, reviews, roles)
            score = _score_arm(record, submission, base, entries, edits)
            candidates = {i for role in roles for i in reviews[role].removal_candidates}
            cases[name] = {
                "candidates": len(candidates), "extra_candidates": len(candidates & extra),
                "correct_remove": score.get("correct_remove", 0),
                "incorrect_remove": score.get("incorrect_remove", 0),
                "audit_calls": sum(reviews[role].calls for role in roles),
                "audit_tokens": sum(reviews[role].usage.get("total_tokens", 0) for role in roles),
                "edits": score["edits"],
            }
        return packet_id, {"extra": len(extra), "arms": cases}

    with ThreadPoolExecutor(max_workers=workers) as executor:
        packets = dict(executor.map(one, records.items()))
    extras = sum(packet["extra"] for packet in packets.values())
    totals = {}
    for name in arms:
        counts: Counter[str] = Counter()
        for packet in packets.values():
            if name in packet["arms"]:
                counts.update({key: value for key, value in packet["arms"][name].items() if key != "edits"})
        totals[name] = {**counts, "candidate_recall": counts["extra_candidates"] / extras if extras else None}
    result = {"packets": len(packets), "extra": extras, "model": client.model, "workers": workers,
              "wall_seconds": round(time.perf_counter() - started, 3), "arms": totals, "details": packets}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


OWNERSHIP_GROUPS = {
    ("stock_count_sheet", "Inventory Shrinkage Expense", "Inventory"): "stock_count",
    ("customer_invoice", "Accounts Receivable", "Sales Revenue"): "customer_invoice",
    ("goods_receipt_note", "Inventory", "Accounts Payable"): "goods_receipt",
}


def replay_event_ownership(records: dict[str, Any], answers: Path, out_dir: Path) -> dict[str, Any]:
    """Measure new removals on the unchanged latest validation answers."""
    started = time.perf_counter()
    groups = {name: Counter() for name in ("all", *OWNERSHIP_GROUPS.values())}
    details = {}
    for key, record in records.items():
        submission = json.loads((answers / f"{key}.json").read_text(encoding="utf-8"))
        if submission["has_inconsistency"]:
            continue
        entries = submission["entries"]
        visible = replace(record, record_id="Packet", expected_entries=[], expected_balance_sheet=None,
                          expected_inconsistency=False, expected_inconsistency_codes=[], inconsistency_reasons=[])
        packet = PacketEvidence(visible)
        kinds = {doc.doc_id: doc.kind for doc in packet.documents}
        baseline = _analyze(record, submission, entries, rebuild=False)
        old = {p.drop for p in duplicate_candidates(enumerate_postings(visible, packet), entries)[:6]}
        new = review_event_ownership(visible, packet, entries)
        _, edits = apply_reviews(entries, {"event_ownership": new}, ("event_ownership",))
        scored = _score_arm(record, submission, baseline, entries, edits)
        by_index = {edit["index"]: edit for edit in scored["edits"]}
        new_indices = set(new.removal_candidates)
        for i, row in enumerate(baseline["entry_diagnostics"]["predicted_entries"]):
            posting = row["posting"]
            refs = posting["doc_refs"]
            family = OWNERSHIP_GROUPS.get((kinds.get(refs[0]) if refs else None,
                                           posting["debit_account"], posting["credit_account"]))
            for name in (("all", family) if family else ("all",)):
                counts = groups[name]
                extra = row["status"] == "extra"
                counts["extra"] += extra
                counts["legacy_extra_candidates"] += i in old and extra
                counts["expanded_extra_candidates"] += i in old | new_indices and extra
                counts["new_candidates"] += i in new_indices
                if edit := by_index.get(i):
                    counts[edit["verdict"]] += 1
                    counts[edit["reason"]] += 1
        if scored["edits"]:
            details[key] = scored["edits"]
    for counts in groups.values():
        for label in ("correct_remove", "incorrect_remove", "duplicate", "alternate_amount",
                      "gross_tax_stage", "superseded_stage"):
            counts.setdefault(label, 0)
    totals = {name: {**counts, **{
        f"{route}_recall": counts[f"{route}_extra_candidates"] / counts["extra"] if counts["extra"] else None
        for route in ("legacy", "expanded")
    }} for name, counts in groups.items()}
    result = {"packets": len(records), "wall_seconds": round(time.perf_counter() - started, 3),
              "groups": totals, "edits": details}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def replay_omission_ranking(records: dict[str, Any], client: ChatClient, answers: Path,
                            run: dict[str, Any], out_dir: Path, *, workers: int = 1) -> dict[str, Any]:
    """Roll back only logged additions, then compare equal budgets on the same journal."""
    started = time.perf_counter()
    if len(run["conditions"]) != 1 or not set(records) <= set(run["packets"]):
        raise ValueError("Replay needs a single matching source run for all frozen answers")
    source = run["conditions"][0]

    def one(item: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        key, record = item
        submission = json.loads((answers / f"{key}.json").read_text(encoding="utf-8"))
        if submission["has_inconsistency"]:
            return key, {}
        entries = submission["entries"]
        trace = (run["packets"][key]["conditions"][source]["agent"].get("audit") or {}).get("applied", [])
        for edit in reversed(trace):
            if edit["kind"] == "add":
                index = next((i for i in range(len(entries) - 1, -1, -1) if entries[i] == edit["entry"]), None)
                if index is None:
                    raise ValueError(f"Logged addition is absent from answer {key}")
                del entries[index]
        visible = replace(record, record_id="Packet", expected_entries=[], expected_balance_sheet=None,
                          expected_inconsistency=False, expected_inconsistency_codes=[], inconsistency_reasons=[])
        packet = PacketEvidence(visible)
        proofs = enumerate_postings(visible, packet)
        baseline = _analyze(record, submission, entries, rebuild=True)
        arms = {}
        for name in ("original", "ranked"):
            review = review_omissions(client, proofs, packet, entries, ranked=name == "ranked")
            _, edits = apply_reviews(entries, {"omission": review}, ("omission",))
            arms[name] = {"score": _score_arm(record, submission, baseline, entries, edits),
                          "queue": omission_queue_trace(review, edits), "review": review_trace({"omission": review})["omission"]}
        return key, arms

    with ThreadPoolExecutor(max_workers=workers) as executor:
        packets = dict(executor.map(one, records.items()))
    totals = {}
    for name in ("original", "ranked"):
        counts = Counter()
        for arms in packets.values():
            if name not in arms:
                continue
            row = arms[name]
            review, score, queue = row["review"], row["score"], row["queue"]
            counts["calls"] += review["calls"]
            counts["tokens"] += review["usage"].get("total_tokens", 0)
            counts["offered"] += review["offered"]
            counts["eligible"] += queue["eligible"]
            counts["pending"] += len(queue["pending"])
            counts["pending_packets"] += bool(queue["pending"])
            for key in ("correct_add", "incorrect_add", "whole_omission_recovered"):
                counts[key] += score.get(key, 0)
            counts.update(item["reason"] for item in queue["pending"])
        totals[name] = dict(counts)
    result = {"packets": len(records), "max_calls_per_packet": 1, "max_candidates_per_call": 6,
              "model": client.model, "workers": workers, "wall_seconds": round(time.perf_counter() - started, 3),
              "arms": totals, "details": packets}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
