"""Replay the transfer supplement agent on an existing noisy validation run."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from finrecon.agents import AgentConfig, AgentResult
from finrecon.clients import OpenAIChatClient
from finrecon.evaluate import load_validation_records
from finrecon.guards import Guarded
from finrecon.rubric import score_answer
from finrecon.source_documents import OriginalDocuments
from finrecon.source_review import ModelCalls, _terminal_review, supplement_terminal_review
from finrecon.source_review_eval import _perturb


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def signature(entry):
    return (entry["debit_account"], entry["credit_account"],
            Decimal(str(entry["amount"])), frozenset(entry["doc_refs"]))


def replay(args):
    run = read(args.frozen / "results.json")
    condition, = run["conditions"]
    frozen = run["packets"]
    records = load_validation_records(args.validation / "records.jsonl", args.validation / "record_ids.json")
    store = OriginalDocuments(args.assets)
    backend = OpenAIChatClient("Qwen3-14B", args.endpoint) if args.endpoint else None
    rows = []
    for key, original in records.items():
        row = frozen[key]["conditions"][condition]
        audit = row["agent"]["audit"] or {}
        body = read(args.frozen / "answers" / condition / f"{key}.json")
        if body["has_inconsistency"]:
            continue
        transfer_ids = {doc.doc_id for doc in original.documents if doc.doc_type == "transfer_advice"}
        if not any(transfer_ids.intersection(entry["doc_refs"]) for entry in body["entries"]):
            continue
        if audit["final_evidence_review"]["held_entries"]:
            raise ValueError("Expected the source-review PDF arm with all original candidates available")
        evidence = audit.get("original_evidence", {})
        recovered = {r["document"]: r["accepted_backend"] for r in evidence["tool_trace"] if r["accepted_backend"]}
        visible = _perturb(original, key, "0.02")
        documents = []
        for doc in visible.documents:
            if doc.doc_id in recovered:
                pages = store.read(key, doc.doc_id, recovered[doc.doc_id], 24)
                if not pages:
                    raise ValueError(f"Cannot reproduce the original reading for {key}/{doc.doc_id}")
                doc = replace(doc, ocr_text="\n\n".join(page.text for page in pages))
            documents.append(replace(doc, asset_path="", metadata={}))
        visible = replace(visible, record_id="Packet", documents=documents, expected_entries=[],
                          expected_balance_sheet=None, expected_inconsistency=False,
                          expected_inconsistency_codes=[], inconsistency_reasons=[])
        pending = {d["document_id"] for d in evidence["updated"] if d["state"] == "needs_review" or
                   (d["state"] == "conflict" and d["document_id"] not in recovered)}
        candidates = body["entries"]
        result = AgentResult("transfer_supplement_replay", json.dumps(body), Guarded(body, json.dumps(body)), audit=audit)
        initial = _terminal_review(visible, result, pending, None, True)
        if not any(t["issue"] == "unverified_interbank_transfer" and len(t["held_entries"]) == 1
                   for t in initial["review_tasks"]):
            continue
        result.audit["final_evidence_review"] = initial
        before = result.guarded.submission
        calls = ModelCalls(backend, AgentConfig()) if backend else None
        start = perf_counter()
        supplement_terminal_review(visible, result, pending, candidates, store, key, calls)
        seconds = perf_counter() - start
        after = result.guarded.submission
        review = result.audit["final_evidence_review"]
        trace = result.audit["transfer_supplement"]
        expected = {(e.debit_account, e.credit_account, Decimal(str(e.amount)), frozenset(e.doc_refs))
                    for e in original.expected_entries}
        new_postings = list((Counter(map(signature, after["entries"])) - Counter(map(signature, before["entries"]))).elements())
        correct = sum(post in expected for post in new_postings) if not original.expected_inconsistency else 0
        removed = sum((Counter(map(signature, before["entries"])) - Counter(map(signature, after["entries"]))).values())
        before_score = score_answer(original, json.dumps(before))["points"]
        after_score = score_answer(original, result.guarded.text)["points"]
        conflict_codes = sorted({finding.code for finding in result.findings})
        rows.append({
            "packet": key, "expected_conflict": original.expected_inconsistency,
            "before_score": before_score, "after_score": after_score,
            "before_entry_count": len(before["entries"]), "after_entry_count": len(after["entries"]),
            "initially_held_entries": initial["held_entries"],
            "after_status": review["status"], "auto_release_allowed": review["auto_release_allowed"],
            "verified_conflict": bool(conflict_codes),
            "conflict_codes": conflict_codes,
            "correct_conflict_codes": bool(conflict_codes) and
                set(conflict_codes) == set(original.expected_inconsistency_codes),
            "correct_transfer_conflict": bool(trace["confirmed_conflicts"]) and
                "transfer_mismatch" in original.expected_inconsistency_codes,
            "correct_restorations": correct, "incorrect_restorations": len(new_postings) - correct,
            "previous_draft_entries_removed": removed,
            "extra_seconds": round(seconds, 4), "model_calls": calls.calls if calls else 0,
            "usage": calls.usage if calls else {}, **trace,
        })
        if args.limit is not None and len(rows) >= args.limit:
            break
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--endpoint")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    start = perf_counter()
    rows = replay(args)
    if not rows:
        raise ValueError("No eligible held transfer candidates found")
    totals = {
        "packets": len(rows),
        "correct_restorations": sum(r["correct_restorations"] for r in rows),
        "incorrect_restorations": sum(r["incorrect_restorations"] for r in rows),
        "verified_conflicts": sum(r["verified_conflict"] for r in rows),
        "correct_conflict_codes": sum(r["correct_conflict_codes"] for r in rows),
        "correct_transfer_conflicts": sum(r["correct_transfer_conflict"] for r in rows),
        "conflict_packets_auto_released": sum(r["expected_conflict"] and r["auto_release_allowed"] for r in rows),
        "normal_packets_auto_released": sum(not r["expected_conflict"] and r["auto_release_allowed"] for r in rows),
        "still_needs_review": sum(r["after_status"] == "needs_review" for r in rows),
        "pages_read": sum(d["pages_read"] for r in rows for d in r["decisions"]),
        "packet_gate_pages_read": sum(r.get("packet_release_gate", {}).get("pages_read", 0) for r in rows),
        "model_calls": sum(r["model_calls"] for r in rows),
        "total_tokens": sum(r["usage"].get("total_tokens", 0) for r in rows),
        "extra_seconds": round(sum(r["extra_seconds"] for r in rows), 3),
        "wall_seconds": round(perf_counter() - start, 3),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"totals": totals, "packets": rows}, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    print(json.dumps(totals, ensure_ascii=False))


if __name__ == "__main__":
    main()
