"""Run the full source-review framework on the published frozen 213-packet split."""

from __future__ import annotations

import argparse
import csv
import json
from hashlib import sha256
from pathlib import Path

from finrecon import source_review
from finrecon.agents import AgentConfig
from finrecon.clients import OpenAIChatClient
from finrecon.evaluate import evaluate, load_validation_records
from finrecon.source_documents import OriginalDocuments
from finrecon.source_review_eval import _perturb, _summarize

TEST_SHA256 = "04aa2cde4ed40702905a9c74329402a5ff70436c8b5bc3d14f7b87fed61b1092"
MODEL = "Qwen3-14B"
OCR2PCT_SEED = "0.02"


def write_json(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def export_packet_scores(result: dict, condition: str, output: Path) -> None:
    target = output / "per-packet-scores.csv"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "record_id", "expected_conflict", "points", "raw_points", "elapsed_seconds",
            "prompt_tokens", "completion_tokens", "total_tokens", "model_calls", "review_status",
            "auto_release_allowed", "exact_match", "expected_entries", "extra_entries", "missing_entries",
            "doc_refs_mismatch", "inconsistency_flag_matches", "inconsistency_code_matches",
            "balance_sheet_matches", "bank_status",
        ])
        for record_id, packet in result["packets"].items():
            row = packet["conditions"][condition]
            agent = row["agent"]
            metrics = row["metrics"] or {}
            usage = agent["usage"]
            audit = agent.get("audit") or {}
            final = audit.get("final_evidence_review", {})
            bank = audit.get("bank_reconciliation", {})
            writer.writerow([
                record_id, packet["inconsistent"], row["points"], row["raw_points"], row["elapsed_seconds"],
                usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), usage.get("total_tokens", 0),
                agent["steps"], final.get("status"), final.get("auto_release_allowed"),
                *[metrics.get(key) for key in (
                    "exact_match", "expected_entries", "extra_entries", "missing_entries", "doc_refs_mismatch",
                    "inconsistency_flag_matches", "inconsistency_code_matches", "balance_sheet_matches",
                )], bank.get("status"),
            ])
    temporary.replace(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input-kind", choices=("original", "ocr2pct"), default="original")
    args = parser.parse_args()
    condition = f"source-review-bank-tax-link-{args.input_kind}-pdf"
    records_path = args.test / "records.jsonl"
    digest = sha256(records_path.read_bytes()).hexdigest()
    if digest != TEST_SHA256:
        raise ValueError("The test file must match the previously published frozen input")

    records = load_validation_records(records_path, args.test / "record_ids.json")
    if len(records) != 213 or sum(r.expected_inconsistency for r in records.values()) != 69:
        raise ValueError("Expected the ordered 213-packet test roster")
    originals = OriginalDocuments(args.assets)
    missing = [(record_id, doc.doc_id) for record_id, record in records.items()
               for doc in record.documents if not originals.available(record_id, doc.doc_id)]
    if missing:
        raise ValueError(f"Original PDFs missing for {len(missing)} documents")

    source = Path(source_review.__file__).parent
    versions = {name: sha256((source / name).read_bytes()).hexdigest() for name in (
        "source_review.py", "final_tools.py", "source_checks.py", "bank_reconciliation.py",
        "source_documents.py", "transfer_supplement.py", "agents.py", "evaluate.py",
    )}
    manifest = {
        "split": "test", "packets": 213, "score_rubric": "finbalance-a1062b7-course-v1.0",
        "records_sha256": digest, "assets_manifest_sha256": sha256((args.assets / "asset_manifest.jsonl").read_bytes()).hexdigest(),
        "source_sha256": versions, "condition": condition, "model": MODEL,
        "ocr": args.input_kind, "pdf_originals": True, "structured_tables": False, "workers": 12,
        "terminal_tools": True, "transfer_supplement": True, "bank_reconciliation": True,
    }
    if args.input_kind == "ocr2pct":
        manifest["ocr_perturbation"] = {"rate": 0.02, "seed": OCR2PCT_SEED}
    args.output.mkdir(parents=True, exist_ok=True)
    manifest_path = args.output / "source-review-run.json"
    if manifest_path.exists() and json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
        raise ValueError("This output directory contains a different experiment")
    write_json(manifest_path, manifest)
    print(f"Verified 213 test packs, {len(originals.assets)} original PDF manifest entries", flush=True)

    def run(packet, method, client, visible, prompt, config):
        if args.input_kind == "ocr2pct":
            visible = _perturb(visible, packet, OCR2PCT_SEED)
        return source_review.run_source_review(visible, packet, client, config, originals, use_router=False,
                                               use_bank_reconciliation=True)

    result = evaluate(records, [condition], OpenAIChatClient(MODEL, args.endpoint), AgentConfig(),
                      args.output, workers=12, resume=(args.output / "checkpoint/run.json").is_file(),
                      packet_runner=run)
    summary = {**_summarize(result, condition, args.output), **manifest}
    safety = {"normal_auto_release": 0, "conflict_auto_release": 0}
    missed_conflicts = 0
    for packet in result["packets"].values():
        row = packet["conditions"][condition]
        review = row["agent"]["audit"]["final_evidence_review"]
        key = "conflict_auto_release" if packet["inconsistent"] else "normal_auto_release"
        safety[key] += bool(review["auto_release_allowed"])
        missed_conflicts += bool(row["metrics"]["missed_inconsistency"])
    summary["release_safety"] = safety
    summary["counts"]["missed_conflicts"] = missed_conflicts
    export_packet_scores(result, condition, args.output)
    write_json(args.output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
