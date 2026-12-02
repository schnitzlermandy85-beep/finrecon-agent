"""Run the full source-review system, then its ablations, on validation packets."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from statistics import mean

from finbalance.benchmark.ocr_noise import perturb_ocr_text
from finrecon.agents import AgentConfig
from finrecon.clients import OpenAIChatClient
from finrecon.evaluate import evaluate, load_validation_records
from finrecon.source_documents import OriginalDocuments
from finrecon.source_review import run_source_review


def _perturb(record, key: str, seed: str):
    return replace(record, documents=[
        replace(doc, ocr_text=perturb_ocr_text(
            doc.ocr_text, rate=0.02, seed_key=f"{key}:{doc.doc_id}:{seed}",
        )) for doc in record.documents
    ])


def _summarize(result: dict, condition: str, root: Path) -> dict:
    counts = Counter()
    scores = defaultdict(list)
    docs_by_origin = Counter()
    for packet, row in result["packets"].items():
        result_row = row["conditions"][condition]
        metrics = result_row["metrics"] or {}
        agent = result_row["agent"]
        audit = agent.get("audit") or {}
        original = audit.get("original_evidence", {})
        final = audit.get("final_evidence_review", {})
        prior_review = (any(c.get("state") == "needs_review" for c in audit.get("payment_allocation", []))
                        or bool(audit.get("settlement_proof", {}).get("held"))
                        or any(c.get("state") == "needs_review" for c in audit.get("deposit_refunds", [])))
        answer = json.loads((root / "answers" / condition / f"{packet}.json").read_text(encoding="utf-8"))
        inconsistent = row["inconsistent"]
        scores["all"].append(result_row["points"])
        scores["conflict" if inconsistent else "normal"].append(result_row["points"])
        counts["calls"] += agent["steps"]
        counts.update(agent["usage"])
        counts["normal_false_alarm"] += not inconsistent and answer["has_inconsistency"]
        default_status = "conflict" if answer["has_inconsistency"] else "needs_review" if prior_review else "pass"
        status = final.get("status", default_status)
        counts["conflict_direct_pass"] += inconsistent and status == "pass"
        # A packet can have a review signal while also releasing unrelated entries.
        counts["conflict_with_released_entries"] += inconsistent and bool(answer["entries"])
        counts["correct_conflict_codes"] += inconsistent and bool(metrics.get("inconsistency_code_matches"))
        counts["review_packets"] += status == "needs_review"
        counts["normal_review_packets"] += not inconsistent and status == "needs_review"
        counts["conflict_review_packets"] += inconsistent and status == "needs_review"
        counts["held_entries"] += len(final.get("held_entries", []))
        for field in ("exact_match", "expected_entries", "extra_entries", "missing_entries", "doc_refs_mismatch"):
            counts[field] += metrics.get(field, 0)
        for doc in original.get("tool_trace", []):
            pages = sum(len(step["pages"]) for step in doc["attempts"])
            counts["pages_read"] += pages
            counts["documents_read"] += bool(pages)
            if pages:
                docs_by_origin[doc["origin"]] += 1
        supplement = audit.get("transfer_supplement", {})
        counts["supplement_pages_read"] += sum(d["pages_read"] for d in supplement.get("decisions", []))
        counts["supplement_packet_gate_pages_read"] += supplement.get("packet_release_gate", {}).get("pages_read", 0)
        counts["supplement_restored_entries"] += len(supplement.get("restored_entries", []))
        counts["supplement_confirmed_conflicts"] += len(supplement.get("confirmed_conflicts", []))
        bank = audit.get("bank_reconciliation", {})
        if bank:
            counts["bank_pages_read"] += bank.get("pages_read", 0)
            counts["bank_packet_gate_pages_read"] += bank.get("packet_gate", {}).get("pages_read", 0)
            counts["bank_repairs_applied"] += bank.get("status") == "applied"
            counts["bank_confirmed_packet_conflicts"] += bank.get("status") == "confirmed_packet_conflict"
    entries = counts["expected_entries"]
    return {
        "packets": len(result["packets"]), "condition": condition,
        "scores": {group: round(mean(points), 2) for group, points in scores.items()},
        "strict_coverage": counts["exact_match"] / entries if entries else None,
        "wall_seconds": result["wall_seconds"], "counts": dict(counts), "document_reads_by_origin": dict(docs_by_origin),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--structured-tables", action="store_true",
                        help="Enable the optional local Docling bank table fallback in phase tools")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--phase", choices=("current", "tools", "bank", "full", "ablation", "supplement"), default="current",
                        help="current uses fixed routing and enables verified transfer recovery when originals are supplied")
    parser.add_argument("--seed", default="0.02")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    records_path = args.validation / "records.jsonl"
    records = load_validation_records(records_path, args.validation / "record_ids.json", args.limit)
    if args.limit is None and (len(records) != 497 or sum(r.expected_inconsistency for r in records.values()) != 161):
        raise ValueError("Expected the full 497-packet validation roster")
    if args.phase == "ablation" and not (args.output / "full-ocr2pct-pdf" / "summary.json").exists():
        raise ValueError("Finish the full original-asset experiment before running ablations")
    if args.phase in {"supplement", "bank"} and args.assets is None:
        parser.error(f"--phase {args.phase} requires --assets")
    input_source = "pdf" if args.assets is not None else "ocr"
    conditions = {
        "current": tuple((f"current-{kind}-{input_source}", kind, args.assets is not None, False, True)
                         for kind in ("original", "ocr2pct")),
        "tools": tuple((f"{arm}-{kind}-{input_source}", kind, args.assets is not None, False, True)
                       for kind in ("original", "ocr2pct") for arm in ("current", "field-review", "all-tools")),
        "bank": tuple((f"{arm}-{kind}-pdf", kind, True, False, True)
                      for kind in ("original", "ocr2pct") for arm in ("all-tools", "bank-reconciliation")),
        "full": (("full-original-ocr", "original", False, True, True),
                 ("full-ocr2pct-ocr", "ocr2pct", False, True, True),
                 ("full-original-pdf", "original", True, True, True),
                 ("full-ocr2pct-pdf", "ocr2pct", True, True, True)),
        "ablation": (("no-router-ocr2pct-pdf", "ocr2pct", True, False, True),
                     ("no-final-review-ocr2pct-pdf", "ocr2pct", True, True, False)),
        "supplement": (("transfer-supplement-ocr2pct-pdf", "ocr2pct", True, False, True),),
    }[args.phase]
    engine = OpenAIChatClient("Qwen3-14B", args.endpoint)
    config = AgentConfig()
    noisy = {key: _perturb(record, key, args.seed) for key, record in records.items()}
    for condition, inputs, with_originals, use_router, use_final_review in conditions:
        if with_originals and args.assets is None:
            continue
        out = args.output / condition
        if (out / "summary.json").exists():
            continue
        originals = (OriginalDocuments(args.assets, use_table_layout=args.structured_tables)
                     if with_originals else None)
        selected = noisy if inputs == "ocr2pct" else records

        def run(packet, method, client, visible, prompt, cfg):
            return run_source_review(visible, packet, client, cfg, originals if with_originals else None,
                                     use_router=use_router, use_final_review=use_final_review,
                                     use_transfer_supplement=args.phase in {"current", "supplement", "tools", "bank"},
                                     use_field_review=method.startswith(("field-review-", "all-tools-")),
                                     use_terminal_tools=method.startswith("all-tools-"),
                                     use_bank_reconciliation=method.startswith("bank-reconciliation-"))

        result = evaluate(selected, [condition], engine, config, out, workers=12,
                          resume=(out / "checkpoint" / "run.json").exists(), packet_runner=run)
        summary = _summarize(result, condition, out)
        summary.update(input_sha256=sha256(records_path.read_bytes()).hexdigest(),
                       noise_seed=args.seed if inputs == "ocr2pct" else None,
                       input_sources="ocr-and-originals" if with_originals else "ocr-only")
        tmp = out / "summary.tmp"
        tmp.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out / "summary.json")
        print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
