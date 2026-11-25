"""与已发布百分制一致的评分工具。

百分制定义见 ``examples/finbalance_baseline/README.md``：
正常包 = 分录 40 + 凭证 40 + 报表 20；冲突包 = 识别 40 + 代码 30 + 停止入账 30。
本模块不重新定义权重，只是把同一公式封装成可测试的函数。
"""

from __future__ import annotations

from typing import Any

from finrecon.repair import repair_answer


def _upstream() -> tuple[Any, Any, Any]:
    """延迟导入上游评分器：让不依赖 finbalance 的测试也能单独跑。"""
    from finbalance.benchmark.parser import SubmissionParseError, parse_submission
    from finbalance.benchmark.scoring import score_submission

    return SubmissionParseError, parse_submission, score_submission


def points(metrics: dict[str, Any]) -> float:
    """官方指标 → 百分制。与 examples/finbalance_baseline/score.py 完全一致。"""
    if not metrics["inconsistency_flag_matches"]:
        return 0.0
    if metrics["expected_inconsistency"]:
        return (
            40.0
            + 30.0 * float(metrics["inconsistency_code_matches"])
            + 30.0 * float(metrics["inconsistency_empty_answer"])
        )
    expected = metrics["expected_entry_count"]
    predicted = metrics["predicted_entry_count"]
    exact = metrics["exact_entry_match_count"]
    accounting = exact + metrics["doc_refs_mismatch_count"]
    return (
        80.0 * accounting / (expected + predicted)
        + 40.0 * exact / expected
        + 20.0 * float(metrics["final_balance_sheet_matches"])
    )


def describe(metrics: dict[str, Any]) -> dict[str, Any]:
    """把官方指标整理成报告用的逐项拆解。"""
    return {
        "expected_entries": metrics["expected_entry_count"],
        "predicted_entries": metrics["predicted_entry_count"],
        "exact_match": metrics["exact_entry_match_count"],
        "accounting_only_match": metrics["exact_entry_match_count"]
        + metrics["doc_refs_mismatch_count"],
        "missing_entries": metrics["missing_entry_count"],
        "extra_entries": metrics["extra_entry_count"],
        "doc_refs_mismatch": metrics["doc_refs_mismatch_count"],
        "wrong_account": metrics["wrong_account_count"],
        "wrong_amount": metrics["wrong_amount_count"],
        "invalid_accounts": metrics["invalid_accounts"],
        "balance_sheet_matches": bool(metrics["final_balance_sheet_matches"]),
        "expected_inconsistency": bool(metrics["expected_inconsistency"]),
        "inconsistency_flag_matches": bool(metrics["inconsistency_flag_matches"]),
        "missed_inconsistency": bool(metrics["missed_inconsistency"]),
        "false_inconsistency_alarm": bool(metrics["false_inconsistency_alarm"]),
        "inconsistency_code_matches": bool(metrics["inconsistency_code_matches"]),
        "inconsistency_empty_answer": bool(metrics["inconsistency_empty_answer"]),
    }


def score_answer(record: Any, text: str, *, repair: bool = True) -> dict[str, Any]:
    """给一份模型答卷打分，返回两种口径与逐项指标。"""
    parse_error_type, parse_submission, score_submission = _upstream()
    result: dict[str, Any] = {"raw_points": 0.0, "raw_parse_ok": False}
    try:
        metrics = score_submission(record, parse_submission(text), parse_success=True)
    except parse_error_type as exc:
        result["raw_parse_error"] = str(exc)
    else:
        result["raw_parse_ok"] = True
        result["raw_points"] = round(points(metrics), 2)
        result["raw_metrics"] = describe(metrics)

    if not repair:
        result["points"] = result["raw_points"]
        return result

    repaired, repairs = repair_answer(text)
    result["repairs"] = repairs
    result["repaired_text"] = repaired
    try:
        metrics = score_submission(record, parse_submission(repaired), parse_success=True)
    except parse_error_type as exc:
        result["parse_ok"] = False
        result["parse_error"] = str(exc)
        result["points"] = 0.0
    else:
        result["parse_ok"] = True
        result["points"] = round(points(metrics), 2)
        result["metrics"] = describe(metrics)
    return result
