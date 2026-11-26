"""Offline entry and citation diagnostics for completed validation runs."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from typing import Any

def diagnose_answers(records: dict[str, Any], answer_dir: Path) -> dict[str, Any]:
    from finbalance.benchmark.analysis import analyze_submission
    from finbalance.benchmark.parser import SubmissionParseError, parse_submission

    totals: Counter[str] = Counter()
    by_industry: dict[str, Counter[str]] = defaultdict(Counter)
    by_document_type: dict[str, Counter[str]] = defaultdict(Counter)
    by_coverage: dict[str, Counter[str]] = defaultdict(Counter)
    packets = {}
    for key, record in records.items():
        if record.expected_inconsistency:
            continue
        path = answer_dir / f"{key}.json"
        if not path.is_file():
            continue
        try:
            submission = parse_submission(path.read_text(encoding="utf-8"))
        except SubmissionParseError:
            totals["invalid_json"] += 1
            packets[key] = {"invalid_json": True}
            continue
        result = analyze_submission(record, submission, parse_success=True)
        metrics = result["metrics"]
        details = result["entry_diagnostics"]
        doc_types = {document.doc_id: document.doc_type for document in record.documents}
        cited = {doc for entry in submission.entries for doc in entry.doc_refs}
        counts = {
            "expected": metrics["expected_entry_count"],
            "predicted": metrics["predicted_entry_count"],
            "exact": metrics["exact_entry_match_count"],
            "missing": metrics["missing_entry_count"],
            "extra": metrics["extra_entry_count"],
            "wrong_account": metrics["wrong_account_count"],
            "wrong_amount": metrics["wrong_amount_count"],
            "wrong_citations": metrics["doc_refs_mismatch_count"],
            "wrong_report": int(not metrics["final_balance_sheet_matches"]),
        }
        totals.update(counts)
        by_industry[record.industry].update(counts)
        for source, rows in details.items():
            if source not in {"expected_entries", "predicted_entries"}:
                continue
            for row in rows:
                status = row.get("status", "unknown")
                if source == "predicted_entries" and status != "extra":
                    continue
                refs = set(row["posting"]["doc_refs"])
                if source == "expected_entries" and status != "exact":
                    coverage = "all_cited" if refs <= cited else "some_cited" if refs & cited else "none_cited"
                    by_coverage[coverage][status] += 1
                for doc_type in {doc_types.get(ref, "unknown_reference") for ref in refs}:
                    by_document_type[doc_type][status] += 1
        packets[key] = {"counts": counts, "entry_diagnostics": details}
    return {
        "normal_packets": len(packets),
        "totals": dict(totals),
        "by_industry": dict(by_industry),
        "by_document_type": dict(by_document_type),
        "expected_reference_coverage": dict(by_coverage),
        "packets": packets,
    }


def compare_runs(before: dict[str, Any], after: dict[str, Any], validation_ids: set[str]) -> dict[str, Any]:
    """Compare complete runs with the same records, model and concurrency."""
    for run in (before, after):
        if set(run["packets"]) != validation_ids or len(run["conditions"]) != 1 or "wall_seconds" not in run:
            raise ValueError("Each run must contain every validation record and a single condition")
    for key in ("model", "backend", "host", "workers", "records", "config"):
        if before["run"].get(key) != after["run"].get(key):
            raise ValueError(f"Run configuration differs: {key}")

    def summarize(run: dict[str, Any]) -> dict[str, Any]:
        condition = run["conditions"][0]
        groups = {}
        for label, records in (
            ("all", list(run["packets"].values())),
            ("normal", [p for p in run["packets"].values() if not p["inconsistent"]]),
            ("conflict", [p for p in run["packets"].values() if p["inconsistent"]]),
        ):
            rows = [record["conditions"][condition] for record in records]
            latency = [row["elapsed_seconds"] for row in rows]
            usage = [row["agent"]["usage"] for row in rows]
            groups[label] = {
                "packets": len(rows), "score": round(mean(row["points"] for row in rows), 2) if rows else None,
                "total_calls": sum(row["agent"]["steps"] for row in rows),
                "total_tokens": sum(x.get("total_tokens", 0) for x in usage),
                "prompt_tokens": sum(x.get("prompt_tokens", 0) for x in usage),
                "completion_tokens": sum(x.get("completion_tokens", 0) for x in usage),
                "sum_packet_seconds": round(sum(latency), 2),
                "median_packet_seconds": round(median(latency), 2) if latency else None,
                **{key: sum((row.get("metrics") or {}).get(key, 0) for row in rows)
                   for key in ("exact_match", "missing_entries", "extra_entries", "doc_refs_mismatch",
                               "wrong_amount", "wrong_account", "balance_sheet_matches",
                               "false_inconsistency_alarm", "missed_inconsistency")},
            }
        return {"condition": condition, "wall_seconds": run["wall_seconds"], "groups": groups}

    return {"model": before["model"], "workers": before["run"]["workers"],
            "before": summarize(before), "after": summarize(after)}
