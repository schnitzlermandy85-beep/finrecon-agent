"""Validate and collect the GPU 1 source-review experiment after all runs finish."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path


BASELINE = "indexed_decompose_deposit_refunds"
ARMS = (
    ("baseline-original", BASELINE),
    ("full-original-ocr", "full-original-ocr"),
    ("full-original-pdf", "full-original-pdf"),
    ("baseline-ocr2pct", BASELINE),
    ("full-ocr2pct-ocr", "full-ocr2pct-ocr"),
    ("full-ocr2pct-pdf", "full-ocr2pct-pdf"),
    ("no-router-ocr2pct-pdf", "no-router-ocr2pct-pdf"),
    ("no-final-review-ocr2pct-pdf", "no-final-review-ocr2pct-pdf"),
)
COUNTS = (
    "normal_false_alarm", "conflict_direct_pass", "conflict_with_released_entries",
    "correct_conflict_codes", "review_packets", "normal_review_packets",
    "conflict_review_packets", "held_entries", "documents_read", "pages_read",
    "exact_match", "expected_entries", "extra_entries", "missing_entries", "doc_refs_mismatch",
    "calls", "prompt_tokens", "completion_tokens", "total_tokens",
)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def final_status(audit: dict, has_conflict: bool) -> str:
    tracked = audit.get("final_evidence_review", {}).get("status")
    if tracked:
        if tracked not in {"conflict", "needs_review", "pass"} or (tracked == "conflict") != has_conflict:
            raise ValueError(f"Final review disagrees with the submitted conflict flag: {tracked}")
        return tracked
    if has_conflict:
        return "conflict"
    if (any(c.get("state") == "needs_review" for c in audit.get("payment_allocation", []))
            or audit.get("settlement_proof", {}).get("held")
            or any(c.get("state") == "needs_review" for c in audit.get("deposit_refunds", []))):
        return "needs_review"
    return "pass"


def collect(root: Path, ids: list[str]) -> tuple[list[dict], list[dict]]:
    if len(ids) != 497 or len(set(ids)) != 497:
        raise ValueError("Expected the 497 unique validation IDs")
    rows, packets = [], []
    signature_by_input = {}
    first_config = None
    source_by_mode = {}
    for name, condition in ARMS:
        directory = root / name
        result = read_json(directory / "results.json")
        summary = read_json(directory / "summary.json")
        manifest = read_json(directory / "checkpoint" / "run.json")
        if (result["run"] != manifest or result["conditions"] != [condition]
                or summary["packets"] != 497 or set(result["packets"]) != set(ids)):
            raise ValueError(f"{name} has an incomplete or inconsistent run")
        if result["wall_seconds"] != summary["wall_seconds"] or manifest["workers"] != 12:
            raise ValueError(f"{name} has mismatched wall time or worker settings")
        settings = {key: manifest[key] for key in ("model", "backend", "host", "workers", "config")}
        if settings["model"] != "Qwen3-14B":
            raise ValueError(f"{name} used an unexpected model")
        first_config = first_config or settings
        if settings != first_config:
            raise ValueError(f"{name} used different model settings")
        mode = "baseline" if condition == BASELINE else "source_review"
        if source_by_mode.setdefault(mode, manifest["source"]) != manifest["source"]:
            raise ValueError(f"{name} used a different source revision within its mode")
        input_type = "ocr2pct" if "ocr2pct" in name else "original"
        if signature_by_input.setdefault(input_type, manifest["records"]) != manifest["records"]:
            raise ValueError(f"{name} did not use the same input roster and text")
        costs = Counter()
        releases = Counter()
        group_counts = Counter()
        for packet in ids:
            record = result["packets"][packet]
            attempt = record["conditions"][condition]
            agent = attempt["agent"]
            answer = read_json(directory / "answers" / condition / f"{packet}.json")
            status = final_status(agent.get("audit") or {}, answer["has_inconsistency"])
            group = "conflict" if record["inconsistent"] else "normal"
            group_counts[group] += 1
            posts = len(answer["entries"])
            if group == "conflict" and posts:
                releases[status] += 1
            costs.update(agent["usage"])
            costs["calls"] += agent["steps"]
            packets.append({"arm": name, "sample_id": packet, "group": group,
                            "score": attempt["points"], "status": status, "released_entries": posts,
                            "seconds": attempt["elapsed_seconds"], **{
                                token: agent["usage"].get(token, 0)
                                for token in ("prompt_tokens", "completion_tokens", "total_tokens")
                            }})
        if group_counts != {"normal": 336, "conflict": 161}:
            raise ValueError(f"{name} has a different normal/conflict split")
        for field in ("calls", "prompt_tokens", "completion_tokens", "total_tokens"):
            if costs[field] != summary["counts"].get(field, 0):
                raise ValueError(f"{name} costs differ from its per-packet usage")
        if sum(releases.values()) != summary["counts"]["conflict_with_released_entries"]:
            raise ValueError(f"{name} released-conflict counts do not match")
        rows.append({
            "arm": name, "input": input_type, "packets": 497,
            "score": summary["scores"]["all"], "normal_score": summary["scores"]["normal"],
            "conflict_score": summary["scores"]["conflict"], "strict_coverage": summary["strict_coverage"],
            "wall_seconds": summary["wall_seconds"],
            **{key: summary["counts"].get(key, 0) for key in COUNTS},
            "reviewed_conflicts_with_released_entries": releases["needs_review"],
            "passed_conflicts_with_released_entries": releases["pass"],
            "flagged_conflicts_with_released_entries": releases["conflict"],
        })
    if len(set(signature_by_input.values())) != 2:
        raise ValueError("Noisy inputs must differ from the original OCR")
    return rows, packets


def write_csv(path: Path, rows: list[dict]) -> None:
    next_path = path.with_suffix(".tmp")
    with next_path.open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    next_path.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("ids", type=Path)
    args = parser.parse_args()
    rows, packets = collect(args.root, read_json(args.ids))
    write_csv(args.root / "source-review-comparison.csv", rows)
    write_csv(args.root / "source-review-per-packet.csv", packets)
    print(f"Verified {len(rows)} conditions and {len(packets)} packet results")


if __name__ == "__main__":
    main()
