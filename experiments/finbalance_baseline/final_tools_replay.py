"""Compare source recovery and final review on frozen 14B validation drafts."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from finrecon.agents import AgentResult
from finrecon.checks import Finding
from finrecon.evaluate import load_validation_records
from finrecon.evidence import PacketEvidence
from finrecon.guards import coerce
from finrecon.invariants import reconcile_with_allocation
from finrecon.rubric import score_answer
from finrecon.settlement_proof import plan_settlements
from finrecon.source_checks import check_source_documents
from finrecon.source_documents import OriginalDocuments
from finrecon.source_review import (
    _terminal_review,
    apply_bank_reconciliation,
    apply_terminal_tools,
    prepare_source_review,
    supplement_terminal_review,
)
from finrecon.source_review_eval import _perturb


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _trace_pages(evidence):
    return sum(len(step["pages"]) for doc in evidence["tool_trace"] for step in doc["attempts"])


def _signature(debit, credit, amount, refs):
    return debit, credit, Decimal(str(amount)), frozenset(refs)


def _entry_counts(entries):
    return Counter(_signature(e["debit_account"], e["credit_account"], e["amount"], e["doc_refs"]) for e in entries)


def _score_edits(original, before, after):
    gold = Counter(_signature(e.debit_account, e.credit_account, e.amount, e.doc_refs)
                   for e in original.expected_entries)
    old, new = _entry_counts(before), _entry_counts(after)
    added, removed = new - old, old - new
    good_add = sum((added & (gold - old)).values())
    good_delete = sum((removed & (old - gold)).values())
    return {
        "correct_add": good_add, "wrong_add": sum(added.values()) - good_add,
        "correct_delete": good_delete, "wrong_delete": sum(removed.values()) - good_delete,
    }


def _row(original, visible, draft, findings, pending, accepted, checks, audit, evidence, store, key, tools,
         bank=False):
    start = perf_counter()
    candidates = deepcopy(draft["entries"])
    result = AgentResult("final_tools_replay", "", coerce(visible, findings, draft),
                         findings=list(findings), audit=audit)
    result.audit["final_evidence_review"] = _terminal_review(visible, result, pending, None, True)
    supplement_terminal_review(visible, result, pending, candidates, store, key)
    if tools:
        apply_terminal_tools(visible, result, accepted, checks)
    repair_input = result.guarded.submission["entries"]
    if bank:
        result.audit["original_evidence"] = evidence
        apply_bank_reconciliation(visible, result, accepted, checks, store, key)
    review = result.audit["final_evidence_review"]
    supplement = result.audit.get("transfer_supplement", {})
    answer = result.guarded.submission
    score = score_answer(original, result.guarded.text)
    metrics = score.get("metrics", {})
    repair = result.audit.get("bank_reconciliation", {})
    return {
        "status": review["status"], "released": review["auto_release_allowed"],
        "score": score["points"], "exact": metrics.get("exact_match", 0),
        "expected": metrics.get("expected_entries", 0),
        "extra": metrics.get("extra_entries", 0), "missing": metrics.get("missing_entries", 0),
        "wrong_refs": metrics.get("doc_refs_mismatch", 0),
        "codes": answer["inconsistency_codes"],
        "pages": _trace_pages(evidence) + sum(d["pages_read"] for d in supplement.get("decisions", []))
        + supplement.get("packet_release_gate", {}).get("pages_read", 0) + repair.get("pages_read", 0)
        + repair.get("packet_gate", {}).get("pages_read", 0),
        "seconds": perf_counter() - start,
        "blockers": sorted({b.get("check", b.get("basis", "")) for b in
                            review.get("tools", {}).get("release_blockers", [])}),
        "approved_amount": sum(e["amount"] for e in answer["entries"]) if review["auto_release_allowed"] else 0,
        **({"bank_reconciliation": repair,
            "bank_edits": _score_edits(original, repair_input, answer["entries"])
            if repair.get("status") == "applied" else
            dict.fromkeys(("correct_add", "wrong_add", "correct_delete", "wrong_delete"), 0)}
           if bank else {}),
    }


def replay(args):
    run = _load(args.frozen / "results.json")
    condition, = run["conditions"]
    records = load_validation_records(args.validation / "records.jsonl", args.validation / "record_ids.json")
    if set(records) != set(run["packets"]):
        raise ValueError("Frozen drafts must match the validation roster")
    assets = OriginalDocuments(args.assets)
    prior_run = _load(args.bank_baseline)["packets"] if args.bank_baseline else None
    if prior_run is not None and set(prior_run) != set(records):
        raise ValueError("Bank comparison must match the full frozen roster")
    if args.cash_only and not prior_run:
        raise ValueError("--cash-only requires --bank-baseline")
    outputs = {}
    for key, original in records.items():
        if args.cash_only and not _cash_only(prior_run[key]):
            continue
        if args.document_type and not any(d.doc_type == args.document_type for d in original.documents):
            continue
        draft = _load(args.frozen / "answers" / condition / f"{key}.json")
        agent = run["packets"][key]["conditions"][condition]["agent"]
        prior = agent["audit"]["original_evidence"]
        restored = {d["document"]: d["accepted_backend"] for d in prior["tool_trace"] if d["accepted_backend"]}
        noisy = _perturb(original, key, "0.02")
        if prior_run is not None:
            start = perf_counter()
            visible, findings, allocation, pending, accepted, checks, evidence = prepare_source_review(
                noisy, key, assets, None, 24, field_review=True, coverage_review=True, linked_receipt_recovery=True)
            preparation = perf_counter() - start
            audit = deepcopy(agent["audit"])
            audit["payment_allocation"] = [c.to_dict() for c in allocation]
            if not findings:
                audit["settlement_proof"] = plan_settlements(visible, PacketEvidence(visible), allocation).to_dict()
            updated = dict(draft, has_inconsistency=bool(findings), inconsistency_codes=[])
            result = _row(original, visible, updated, findings, pending, accepted, checks,
                          audit, evidence, assets, key, True, bank=True)
            result["seconds"] += preparation
            outputs[key] = {**prior_run[key], "bank": result}
            if len(outputs) % 25 == 0:
                print(f"Compared {len(outputs)} frozen drafts", flush=True)
            continue
        # Reconstruct the input seen by the stored draft using the saved tool trace.
        base, _, _, _, _, _, _ = prepare_source_review(noisy, key, None, None, 0)
        documents = []
        for doc in base.documents:
            if doc.doc_id in restored:
                pages = assets.read(key, doc.doc_id, restored[doc.doc_id], 24)
                if not pages:
                    raise ValueError(f"Cannot reproduce reading for {key}/{doc.doc_id}")
                doc = replace(doc, ocr_text="\n\n".join(page.text for page in pages))
            documents.append(doc)
        base = replace(base, documents=documents)
        pending = {d["document_id"] for d in prior["updated"] if d["state"] == "needs_review"
                   or (d["state"] == "conflict" and d["document_id"] not in restored)}
        expected_codes = sorted(original.expected_inconsistency_codes)
        row = {"conflict": original.expected_inconsistency, "expected_codes": expected_codes}
        row["current"] = _row(original, base, draft, [Finding(**x) for x in agent["findings"]],
                              pending, restored, check_source_documents(base.documents), deepcopy(agent["audit"]),
                              prior, assets, key, False)
        for arm, tools in (("field_review", False), ("all_tools", True)):
            start = perf_counter()
            visible, findings, allocation, pending, accepted, checks, evidence = prepare_source_review(
                noisy, key, assets, None, 24, field_review=True, coverage_review=tools)
            preparation = perf_counter() - start
            audit = deepcopy(agent["audit"])
            _, original_allocation = reconcile_with_allocation(PacketEvidence(base))
            audit["payment_allocation"] = [c.to_dict() for c in allocation]
            if (visible.documents != base.documents or allocation != original_allocation) and not findings:
                audit["settlement_proof"] = plan_settlements(visible, PacketEvidence(visible), allocation).to_dict()
            updated = dict(draft, has_inconsistency=bool(findings), inconsistency_codes=[])
            row[arm] = _row(original, visible, updated, findings, pending, accepted, checks,
                            audit, evidence, assets, key, tools)
            row[arm]["seconds"] += preparation
        outputs[key] = row
        if len(outputs) % 25 == 0:
            print(f"Compared {len(outputs)} frozen drafts", flush=True)
    return outputs


def _cash_only(packet):
    return (not packet["conflict"] and packet["current"]["released"]
            and packet["all_tools"]["blockers"] == ["ledger_control_balance"])


def summarize(rows):
    summary = {}
    for arm in ("current", "field_review", "all_tools", "bank"):
        if arm not in next(iter(rows.values())):
            continue
        counts, reasons = Counter(), Counter()
        for packet in rows.values():
            row, conflict = packet[arm], packet["conflict"]
            counts["normal_review"] += not conflict and row["status"] == "needs_review"
            counts["normal_false_alarm"] += not conflict and bool(row["codes"])
            counts["conflict_auto_release"] += conflict and row["released"]
            counts["correct_conflict_code"] += conflict and sorted(row["codes"]) == packet["expected_codes"]
            counts["conflict_unreviewed_posting_amount"] += row["approved_amount"] if conflict else 0
            for key in ("score", "exact", "expected", "extra", "missing", "wrong_refs", "pages", "seconds"):
                counts[key] += row[key]
            if not conflict and packet["current"]["released"] and not row["released"]:
                reasons.update(row["blockers"])
                counts["new_normal_hold"] += 1
                counts["new_normal_hold_full_score"] += row["score"] == 100
            if arm == "bank":
                repair = row["bank_reconciliation"]
                counts.update(row["bank_edits"])
                counts["bank_pages"] += repair.get("pages_read", 0)
                counts["bank_packet_gate_pages"] += repair.get("packet_gate", {}).get("pages_read", 0)
                counts["bank_proposals_blocked_by_packet_gate"] += repair.get("status") in (
                    "confirmed_packet_conflict", "draft_unchanged_originals_incomplete")
                counts["bank_confirmed_packet_conflicts"] += repair.get("status") == "confirmed_packet_conflict"
                counts["bank_scoped_movements"] += repair.get("scoped_movements", 0)
                counts["bank_verified_movements"] += repair.get("verified_movements", 0)
                counts["bank_repairs_applied"] += repair.get("status") == "applied"
                counts["bank_balance_resolved"] += repair.get("status") == "applied" and all(
                    Decimal(value) == 0 for value in repair["bank_difference_after"].values())
                counts["bank_release_changes"] += row["released"] and not packet["all_tools"]["released"]
        counts["mean_score"] = round(counts.pop("score") / len(rows), 2)
        counts["strict_coverage"] = round(counts["exact"] / counts["expected"], 5)
        summary[arm] = {**counts, "added_model_tokens": 0, "new_normal_hold_reasons": dict(reasons)}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bank-baseline", type=Path)
    parser.add_argument("--cash-only", action="store_true")
    parser.add_argument("--document-type", help="Replay only validation packets containing this document type")
    args = parser.parse_args()
    rows = replay(args)
    summary = summarize(rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"packets": rows, "summary": summary}, indent=2), encoding="utf-8")
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
