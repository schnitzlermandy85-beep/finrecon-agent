"""Paired ablations of original-document review on the validation split."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from random import Random
from statistics import mean
from time import perf_counter

from final_tools_replay import _score_edits, _trace_pages

from finrecon.agents import AgentConfig, AgentResult
from finrecon.clients import OpenAIChatClient
from finrecon.evaluate import evaluate, load_validation_records
from finrecon.evidence import PacketEvidence
from finrecon.guards import coerce
from finrecon.rubric import score_answer
from finrecon.settlement_proof import plan_settlements
from finrecon.source_documents import OriginalDocuments
from finrecon.source_review import (
    SourceReviewComponents,
    _terminal_review,
    apply_bank_reconciliation,
    apply_receipt_recovery_hold,
    apply_terminal_tools,
    prepare_source_review,
    run_source_review,
    supplement_terminal_review,
)
from finrecon.source_review_eval import _perturb, _summarize

FULL = SourceReviewComponents(True, True, True, True, True, True)
ARMS = {
    "full": FULL,
    "no_field_reread": replace(FULL, field_review=False),
    "no_coverage_reread": replace(FULL, coverage_recovery=False),
    "no_transfer_supplement": replace(FULL, transfer_supplement=False),
    "no_bank_reconciliation": replace(FULL, bank_reconciliation=False),
    "no_receipt_identity": replace(FULL, receipt_recovery=False),
    # The bank stage needs terminal controls. This pair isolates final tooling
    # with the bank stage disabled on both sides, while keeping source coverage.
    "no_extended_terminal": replace(FULL, terminal_tools=False, bank_reconciliation=False),
}
PAIRS = {
    "field_reread": ("full", "no_field_reread"),
    "coverage_reread": ("full", "no_coverage_reread"),
    "transfer_supplement": ("full", "no_transfer_supplement"),
    "bank_reconciliation": ("full", "no_bank_reconciliation"),
    "receipt_identity": ("full", "no_receipt_identity"),
    "extended_terminal": ("no_bank_reconciliation", "no_extended_terminal"),
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, payload):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _observe_bank_gate(original, trace):
    """Count provisional edits barred by original evidence, without changing release."""
    gate = trace.get("packet_gate")
    if not gate or gate["status"] == "verified":
        return {}
    before = [row for item in trace["edits"] for row in item["before"]]
    after = [row for item in trace["edits"] for row in item["after"]]
    return {"status": gate["status"], "confirmed_codes": gate["conflict_codes"],
            **_score_edits(original, before, after)}


def _arm(original, key, draft, prepared, evidence_seconds, audit, originals, components):
    record, findings, allocations, pending, accepted, checks, evidence, settlements = prepared
    start = perf_counter()
    body = {**draft, "has_inconsistency": bool(findings), "inconsistency_codes": []}
    result = AgentResult("source_review_ablation", "", coerce(record, findings, body), findings=list(findings),
                         audit=deepcopy(audit))
    result.audit.update(payment_allocation=[c.to_dict() for c in allocations], original_evidence=evidence)
    if settlements is not None:
        result.audit["settlement_proof"] = settlements
    result.audit["final_evidence_review"] = _terminal_review(record, result, pending, None, True)
    if components.transfer_supplement:
        supplement_terminal_review(record, result, pending, draft["entries"], originals, key)
    if components.terminal_tools:
        apply_terminal_tools(record, result, accepted, checks)
    if components.bank_reconciliation:
        apply_bank_reconciliation(record, result, accepted, checks, originals, key)
    elif components.receipt_recovery:
        apply_receipt_recovery_hold(result)
    processing = perf_counter() - start
    terminal = result.audit["final_evidence_review"]
    transfer = result.audit.get("transfer_supplement", {})
    bank = result.audit.get("bank_reconciliation", {})
    answer = result.guarded.submission
    scored = score_answer(original, result.guarded.text)
    metrics = scored.get("metrics") or {}
    return {
        "score": scored["points"], "status": terminal["status"], "released": terminal["auto_release_allowed"],
        "has_conflict": answer["has_inconsistency"], "draft_count": len(answer["entries"]),
        "exact": metrics.get("exact_match", 0), "expected": len(original.expected_entries),
        "extra": metrics.get("extra_entries", 0), "missing": metrics.get("missing_entries", 0),
        "wrong_refs": metrics.get("doc_refs_mismatch", 0),
        "correct_conflict_code": bool(metrics.get("inconsistency_code_matches")),
        "ledger_matches": bool(metrics.get("balance_sheet_matches")),
        "model_tokens": 0, "seconds": evidence_seconds + processing,
        "source_pages": _trace_pages(evidence),
        "transfer_pages": sum(d["pages_read"] for d in transfer.get("decisions", [])),
        "transfer_gate_pages": transfer.get("packet_release_gate", {}).get("pages_read", 0),
        "bank_pages": bank.get("pages_read", 0), "bank_gate_pages": bank.get("packet_gate", {}).get("pages_read", 0),
        "transfer_repairs": len(transfer.get("restored_entries", [])), "bank_status": bank.get("status"),
        "bank_gate_review": _observe_bank_gate(original, bank),
        "entries": answer["entries"],  # Used for paired scoring, then removed from the checkpoint.
    }


def _case(original, visible, key, draft, audit, originals):
    prepared_by_flags = {}
    rows = {}
    for arm, enabled in ARMS.items():
        flags = enabled.field_review, enabled.coverage_recovery, enabled.receipt_recovery
        if flags not in prepared_by_flags:
            start = perf_counter()
            prepared = prepare_source_review(visible, key, originals, None, 24,
                                             field_review=flags[0], coverage_review=flags[1],
                                             linked_receipt_recovery=flags[2])
            recovered, findings, allocations, *_ = prepared
            settlements = None if findings else plan_settlements(
                recovered, PacketEvidence(recovered), allocations).to_dict()
            prepared_by_flags[flags] = (*prepared, settlements), perf_counter() - start
        prepared, seconds = prepared_by_flags[flags]
        rows[arm] = _arm(original, key, draft, prepared, seconds, audit, originals, enabled)
    pairs = {
        name: _score_edits(original, rows[without]["entries"], rows[with_stage]["entries"])
        for name, (with_stage, without) in PAIRS.items()
    }
    for row in rows.values():
        row.pop("entries")
    return {"conflict": original.expected_inconsistency, "arms": rows, "paired_edits": pairs}


def _bootstrap(deltas):
    rng = Random(20261202)
    ordered = sorted(mean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
    return [round(ordered[49], 2), round(ordered[1949], 2)]


def _summary(packets):
    summaries, effects = {}, {}
    for arm in ARMS:
        counts = Counter()
        scores = []
        normal_scores, conflict_scores = [], []
        for packet in packets.values():
            row = packet["arms"][arm]
            conflict = packet["conflict"]
            scores.append(row["score"])
            (conflict_scores if conflict else normal_scores).append(row["score"])
            for field in ("exact", "expected", "extra", "missing", "wrong_refs", "model_tokens", "seconds",
                          "source_pages", "transfer_pages", "transfer_gate_pages", "bank_pages", "bank_gate_pages",
                          "transfer_repairs"):
                counts[field] += row[field]
            counts["normal_false_alarms"] += not conflict and row["has_conflict"]
            counts["normal_review"] += not conflict and row["status"] == "needs_review"
            counts["normal_auto_release"] += not conflict and row["released"]
            counts["conflict_auto_release"] += conflict and row["released"]
            counts["conflict_draft_packets"] += conflict and row["draft_count"] > 0
            counts["correct_conflict_codes"] += conflict and row["correct_conflict_code"]
            counts["bank_repairs"] += row["bank_status"] == "applied"
        summaries[arm] = {**counts, "score": round(mean(scores), 2),
                          "normal_score": round(mean(normal_scores), 2) if normal_scores else None,
                          "conflict_score": round(mean(conflict_scores), 2) if conflict_scores else None,
                          "strict_coverage": counts["exact"] / counts["expected"] if counts["expected"] else None,
                          "pages": sum(counts[k] for k in counts if k.endswith("_pages"))}
    for name, (with_stage, without) in PAIRS.items():
        deltas = [r["arms"][with_stage]["score"] - r["arms"][without]["score"] for r in packets.values()]
        counts = Counter()
        for packet in packets.values():
            if not packet["conflict"]:
                counts.update(packet["paired_edits"][name])
        effects[name] = {"with": with_stage, "without": without, "score_gain": round(mean(deltas), 2),
                         "paired_95pct_ci": _bootstrap(deltas),
                         "win": sum(x > 0 for x in deltas), "loss": sum(x < 0 for x in deltas),
                         "tie": sum(x == 0 for x in deltas), "normal_draft_edits": dict(counts),
                         "conflict_release_delta": summaries[with_stage]["conflict_auto_release"]
                         - summaries[without]["conflict_auto_release"]}
    gate = Counter()
    for packet in packets.values():
        observation = packet["arms"]["full"]["bank_gate_review"]
        if observation:
            group = "conflict" if packet["conflict"] else "normal"
            gate[f"{group}_proposals_blocked"] += 1
            gate["confirmed_conflicts"] += observation["status"] == "conflict"
            for field in ("correct_add", "wrong_add", "correct_delete", "wrong_delete"):
                gate[f"{group}_{field}_prevented"] += observation[field]
    return summaries, effects, dict(gate)


def _frozen(args, records, originals):
    archived = _load(args.frozen / "results.json")
    condition, = archived["conditions"]
    if condition != f"full-{args.input_kind}-pdf" or archived["packets"].keys() != records.keys():
        raise ValueError("Frozen answers must match the complete roster and the selected OCR condition")
    started = perf_counter()
    checkpoints = args.output / "packets"
    checkpoints.mkdir(exist_ok=True)
    packets = {}
    for key, record in records.items():
        path = checkpoints / (key + ".json")
        if path.is_file():
            packets[key] = _load(path)
            continue
        row = archived["packets"][key]["conditions"][condition]
        draft = _load(args.frozen / "answers" / condition / (key + ".json"))
        visible = _perturb(record, key, args.seed) if args.input_kind == "ocr2pct" else record
        packets[key] = _case(record, visible, key, draft, row["agent"]["audit"], originals)
        _write(path, packets[key])
        if len(packets) % 25 == 0:
            print(f"Compared {len(packets)} validation packets", flush=True)
    summaries, effects, gate = _summary(packets)
    with (args.output / "comparison.csv").open("w", newline="", encoding="utf-8") as f:
        fieldnames = ["arm", *next(iter(summaries.values()))]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for name, value in summaries.items():
            writer.writerow({"arm": name, **value})
    return {"packets": len(packets), "arms": summaries, "paired_effects": effects,
            "bank_gate_shadow": gate, "wall_seconds": round(perf_counter() - started, 3)}


def _live(args, records, originals):
    cohort = _load(args.cohort)
    if not isinstance(cohort, list) or not cohort or len(set(cohort)) != len(cohort) or set(cohort) - records.keys():
        raise ValueError("Cohort IDs must be unique members of the validation split")
    selected = {key: _perturb(records[key], key, args.seed) if args.input_kind == "ocr2pct" else records[key]
                for key in cohort}
    engine = OpenAIChatClient("Qwen3-14B", args.endpoint)
    summaries = {}
    for condition in ("full", "no_bank_reconciliation", "no_extended_terminal"):
        output = args.output / condition
        enabled = ARMS[condition]

        def run(key, method, client, visible, prompt, config):
            return run_source_review(visible, key, client, config, originals, use_router=False, components=enabled)

        result = evaluate(selected, [condition], engine, AgentConfig(), output, workers=12,
                          resume=(output / "checkpoint" / "run.json").is_file(), packet_runner=run)
        summaries[condition] = _summarize(result, condition, output)
    return {"packets": len(selected), "cohort": cohort, "arms": summaries}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input-kind", choices=("original", "ocr2pct"), default="ocr2pct")
    parser.add_argument("--seed", default="0.02")
    parser.add_argument("--frozen", type=Path)
    parser.add_argument("--endpoint")
    parser.add_argument("--cohort", type=Path)
    args = parser.parse_args()
    if bool(args.frozen) == bool(args.endpoint) or args.endpoint and not args.cohort:
        parser.error("Provide either --frozen, or --endpoint together with --cohort")
    path = args.validation / "records.jsonl"
    records = load_validation_records(path, args.validation / "record_ids.json")
    if len(records) != 497 or sum(r.expected_inconsistency for r in records.values()) != 161:
        raise ValueError("The experiment requires the full validation roster")
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "input": args.input_kind, "seed": args.seed, "records_sha256": sha256(path.read_bytes()).hexdigest(),
        "frozen": str(args.frozen) if args.frozen else None,
        "checkpoint_source_sha256": sha256((args.frozen / "results.json").read_bytes()).hexdigest()
        if args.frozen else sha256(args.cohort.read_bytes()).hexdigest(),
        "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "stage_flags": {k: asdict(v) for k, v in ARMS.items()},
    }
    manifest_file = args.output / "run.json"
    if manifest_file.is_file() and _load(manifest_file) != manifest:
        raise ValueError("Output directory already has a different run")
    _write(manifest_file, manifest)
    originals = OriginalDocuments(args.assets)
    summary = (_frozen if args.frozen else _live)(args, records, originals)
    report = {**manifest, **summary}
    _write(args.output / "summary.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
