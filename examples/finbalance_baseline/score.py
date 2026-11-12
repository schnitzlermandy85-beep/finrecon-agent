"""Score one or more FinBalance responses using the upstream evaluator."""
import argparse
import json
from pathlib import Path
from statistics import mean

from finbalance.benchmark.dataset import load_records
from finbalance.benchmark.parser import SubmissionParseError, parse_submission
from finbalance.benchmark.scoring import score_submission


def points(m):
    if not m["inconsistency_flag_matches"]:
        return 0
    if m["expected_inconsistency"]:
        return 40 + 30 * m["inconsistency_code_matches"] + 30 * m["inconsistency_empty_answer"]
    expected = m["expected_entry_count"]
    predicted = m["predicted_entry_count"]
    exact = m["exact_entry_match_count"]
    accounting = exact + m["doc_refs_mismatch_count"]
    return (80 * accounting / (expected + predicted)
            + 40 * exact / expected
            + 20 * m["final_balance_sheet_matches"])


def main():
    base = Path(__file__).resolve().parent
    args = argparse.ArgumentParser()
    args.add_argument("records", type=Path)
    args.add_argument("--answers", type=Path, default=base / "answers")
    opts = args.parse_args()
    records = {r.record_id: r for r in load_records(opts.records)}
    scores = []
    for gold in sorted((base / "gold").glob("*.json")):
        record = records[json.loads(gold.read_text())["record_id"]]
        raw = (opts.answers / gold.name).read_text()
        try:
            parsed = parse_submission(raw)
        except SubmissionParseError:
            value = 0
        else:
            value = points(score_submission(record, parsed, parse_success=True))
        scores.append(value)
        print(f"{gold.stem}: {value:.2f}")
    print(f"Mean: {mean(scores):.2f}")


if __name__ == "__main__":
    main()
