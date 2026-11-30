"""命令行：eval（批量评测）/ checks（只看勾稽）/ selftest（离线自检）。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from finrecon.agents import AgentConfig, run_condition
from finrecon.checks import reconcile
from finrecon.clients import OllamaChatClient, OpenAIChatClient, Reply, ScriptedClient
from finrecon.evaluate import (
    DEFAULT_EXPERIMENTS,
    DEFAULT_RECORDS,
    audit_reconciliation,
    evaluate,
    load_dataset_split,
    load_packet_records,
    load_validation_records,
)


def cmd_checks(args: argparse.Namespace) -> int:
    packets = load_packet_records(args.records or DEFAULT_RECORDS, args.packets)
    failed = False
    for name, record in packets.items():
        findings = reconcile(record)
        print(f"[{name}] {record.record_id}｜勾稽发现 {len(findings)} 条")
        for finding in findings:
            print(f"  - {finding.code}｜{'/'.join(finding.documents)}｜{finding.detail}")
        if args.expect:
            expected = set(args.expect.split(",")) if name == args.packets[0] else set()
            actual = {finding.code for finding in findings}
            if expected and not expected.issubset(actual):
                print(f"  [FAIL] 期望包含 {sorted(expected)}，实际 {sorted(actual)}")
                failed = True
    return 1 if failed else 0


def cmd_eval(args: argparse.Namespace) -> int:
    if args.dataset_split:
        try:
            packets = load_dataset_split(args.dataset_split, args.records)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"→ 使用公开 {args.dataset_split} 划分：{len(packets)} 个题包")
    elif args.validation_ids:
        packets = load_validation_records(args.records or DEFAULT_RECORDS, args.validation_ids, args.limit)
    elif args.split:
        from finbalance.benchmark.dataset import load_records

        from finrecon.split import (
            DATA_ROOT,
            DEFAULT_SPLIT,
            SPLIT_SOURCES,
            load_split,
            select,
            verify,
        )

        payload = load_split(getattr(args, "split_manifest", None) or DEFAULT_SPLIT)
        by_source: dict[str, list] = {}
        for _name, source in SPLIT_SOURCES.items():
            path = DATA_ROOT / source / "records.jsonl"
            by_source[source] = list(load_records(path)) if path.exists() else []
        by_id = {record.record_id: record for records in by_source.values() for record in records}
        problems = verify(payload, by_id)
        if problems:
            print("划分校验失败：")
            for problem in problems:
                print(f"  - {problem}")
            return 1
        packets = select(payload, args.split, by_id)
        print(f"→ 使用 {args.split} 划分：{len(packets)} 个题包（来源 {payload['splits'][args.split]['source']}）")
    else:
        packets = load_packet_records(args.records or DEFAULT_RECORDS, args.packets)

    if args.backend == "openai":
        client = OpenAIChatClient(args.model or "Qwen3-14B", args.host or "http://127.0.0.1:8014/v1")
    else:
        client = OllamaChatClient(
            model=args.model or "qwen2.5:7b",
            host=args.host or "http://127.0.0.1:11434",
            num_ctx=args.num_ctx,
        )
    config = AgentConfig(
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        max_steps=args.max_steps,
        max_tool_calls=args.max_tool_calls,
        context_char_budget=args.context_budget,
        evidence_batch_size=args.evidence_batch_size,
    )
    out_dir = args.out or DEFAULT_EXPERIMENTS / datetime.now().strftime("%Y%m%d-%H%M%S")
    print(f"→ 条件 {args.conditions}｜模型 {client.model}｜输出 {out_dir}")
    results = evaluate(packets, args.conditions, client, config, out_dir, workers=args.workers, resume=args.resume)
    for condition, row in results["scores"].items():
        print(f"  {condition}: {len(row['per_packet'])} 包，均值 {row['mean']:.2f}")
    print(f"→ 报告 {out_dir / 'report.md'}")
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    """给任意答卷目录打分（原始 / 修复后两列），用于复算历史基线。"""
    from finrecon.rubric import score_answer

    packets = load_packet_records(args.records or DEFAULT_RECORDS, args.packets)
    mean_raw = mean_points = 0.0
    for name, record in packets.items():
        path = args.answers / f"{name}.json"
        if not path.exists():
            print(f"[{name}] 缺少答卷 {path}")
            return 1
        result = score_answer(record, path.read_text(encoding="utf-8"))
        print(
            f"{name}: 原始 {result['raw_points']:.2f}"
            f"（解析{'通过' if result['raw_parse_ok'] else '失败'}）"
            f" → 修复后 {result['points']:.2f}（算式修复 {len(result.get('repairs') or [])} 处）"
        )
        mean_raw += result["raw_points"]
        mean_points += result["points"]
    count = max(1, len(packets))
    print(f"原始均分 {mean_raw / count:.2f}｜修复后均分 {mean_points / count:.2f}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    packets = load_validation_records(args.records, args.validation_ids)
    payload = json.dumps(audit_reconciliation(packets), ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 0


def cmd_payment_validation(args: argparse.Namespace) -> int:
    from finrecon.payment_validation import audit_payment_validation

    records = load_validation_records(args.records, args.validation_ids)
    report = audit_payment_validation(records, args.answers, args.out)
    overview = {variant: {stage: {key: value for key, value in stats.items() if key != "packets"}
                          for stage, stats in report[variant].items()}
                for variant in ("renamed", "original", "ocr_2pct")}
    print(json.dumps(overview, ensure_ascii=False, indent=2))
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    from finrecon.diagnose import diagnose_answers

    packets = load_validation_records(args.records, args.validation_ids)
    report = diagnose_answers(packets, args.answers)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "packets"}, ensure_ascii=False))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from finrecon.diagnose import compare_runs

    before, after, ids = [json.loads(path.read_text(encoding="utf-8"))
                          for path in (args.before, args.after, args.validation_ids)]
    result = json.dumps(compare_runs(before, after, set(ids)), indent=2) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(result, encoding="utf-8")
    print(result, end="")
    return 0


def cmd_audit_replay(args: argparse.Namespace) -> int:
    from finrecon.audit_replay import replay_audit, replay_event_ownership, replay_omission_ranking, replay_receivables

    records = load_validation_records(args.records, args.validation_ids)
    if args.packets:
        records = {packet: records[packet] for packet in args.packets}
    if args.event_ownership:
        report = replay_event_ownership(records, args.answers, args.out)
    elif args.posting_evidence_trials:
        from finrecon.evidence_trial_replay import replay_evidence_trials

        report = replay_evidence_trials(records, args.answers, args.out)
    elif args.posting_control:
        from finrecon.posting_control_replay import replay_posting_control
        from finrecon.posting_controls import CONTROLS

        if args.posting_control not in CONTROLS and args.posting_control != "combined":
            raise ValueError(f"Unknown posting control: {args.posting_control}")
        report = replay_posting_control(records, args.answers, args.posting_control, args.out)
    elif args.deposit_refunds:
        from finrecon.deposit_refund_replay import replay_deposit_refunds

        report = replay_deposit_refunds(records, args.answers, OpenAIChatClient(args.model, args.host), args.out,
                                       workers=args.workers)
    elif args.omission_ranking:
        if args.run_results is None:
            raise ValueError("--omission-ranking requires --run-results for the frozen answers")
        client = OpenAIChatClient(args.model, args.host)
        run = json.loads(args.run_results.read_text(encoding="utf-8"))
        report = replay_omission_ranking(records, client, args.answers, run, args.out, workers=args.workers)
    else:
        client = OpenAIChatClient(args.model, args.host)
        replay = replay_receivables if args.receivables else replay_audit
        report = replay(records, client, args.answers, args.out, workers=args.workers)
    print(json.dumps({key: value for key, value in report.items() if key not in {"details", "edits"}},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_split_build(args: argparse.Namespace) -> int:
    from finbalance.benchmark.dataset import load_records

    from finrecon.split import DATA_ROOT, DEFAULT_SPLIT, SPLIT_SOURCES, build_all, overlap, write_split

    out = Path(args.out) if args.out else DEFAULT_SPLIT
    by_source: dict[str, list] = {}
    for _name, source in SPLIT_SOURCES.items():
        path = DATA_ROOT / source / "records.jsonl"
        if not path.exists():
            print(f"缺少数据源：{path}")
            return 1
        by_source[source] = list(load_records(path))

    payload = build_all(
        by_source,
        seed=args.seed,
        clean_take={"dev": args.dev_clean, "test": args.test_clean},
    )
    write_split(out, payload)
    for name, block in payload["splits"].items():
        kinds: dict[str, int] = {}
        for entry in block["records"]:
            kind = entry["stratum"].split(":")[0]
            kinds[kind] = kinds.get(kind, 0) + 1
        print(f"{name}: {block['count']} 条（{block['source']}）｜{kinds}")
    shared = overlap(payload)
    print(f"dev/test 重叠：{len(shared)}")
    print(f"→ 清单 {out}")
    return 0


def cmd_split_verify(args: argparse.Namespace) -> int:
    from finbalance.benchmark.dataset import load_records

    from finrecon.split import DATA_ROOT, DEFAULT_SPLIT, SPLIT_SOURCES, load_split, overlap, verify

    payload = load_split(Path(args.manifest) if args.manifest else DEFAULT_SPLIT)
    by_id = {}
    for _name, source in SPLIT_SOURCES.items():
        path = DATA_ROOT / source / "records.jsonl"
        if path.exists():
            for record in load_records(path):
                by_id[record.record_id] = record
    problems = verify(payload, by_id)
    shared = overlap(payload)
    if shared:
        problems.append(f"dev 与 test 重叠 {len(shared)} 条")
    for name, block in payload["splits"].items():
        print(f"{name}: {block['count']} 条｜seed {payload['seed']}｜来源 {block['source']}")
    if problems:
        for problem in problems:
            print(f"[FAIL] {problem}")
        return 1
    print("[PASS] 划分完整、无重叠、内容指纹一致")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """离线自检：用脚本化客户端验证"勾稽 → 守卫 → 打分"链路。"""
    packets = load_packet_records(args.records or DEFAULT_RECORDS, ["A", "B"])
    conflict = packets["B"]
    liar = json.dumps(
        {
            "has_inconsistency": False,
            "inconsistency_codes": [],
            "inconsistency_notes": [],
            "entries": [
                {
                    "doc_refs": ["D016"],
                    "debit_account": "Cash",
                    "credit_account": "Accounts Receivable",
                    "amount": 23986.29,
                }
            ],
            "balance_sheet": {"assets": {}, "liabilities": {}, "equity": {}},
        },
        ensure_ascii=False,
    )
    from finbalance.benchmark.prompt import build_prompt
    from finrecon.rubric import score_answer

    client = ScriptedClient([Reply(text=liar)])
    result = run_condition("tool_agent", client, conflict, build_prompt(conflict), AgentConfig())
    score = score_answer(conflict, result.guarded.text)

    failures: list[str] = []
    if not result.guarded.overrides:
        failures.append("模型否认冲突时没有触发守卫改写")
    if not result.guarded.submission.get("has_inconsistency"):
        failures.append("守卫后 has_inconsistency 仍为 false")
    if result.guarded.submission.get("entries"):
        failures.append("冲突包的分录没有被清空")
    if score["points"] != 100.0:
        failures.append(f"冲突包守卫后得分 {score['points']} != 100")

    print(f"勾稽：{[finding.code for finding in result.findings]}")
    print(f"守卫改写：{result.guarded.overrides}")
    print(f"打分：{score['points']}")
    if failures:
        for item in failures:
            print(f"[FAIL] {item}")
        return 1
    print("[PASS] 勾稽 → 守卫 → 评分 链路正常")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finrecon", description="FinBalance 本地模型 Agent")
    sub = parser.add_subparsers(dest="command", required=True)

    checks = sub.add_parser("checks", help="只跑确定性勾稽检查")
    checks.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    checks.add_argument("--packets", nargs="+", default=["A", "B"])
    checks.add_argument("--expect", help="第一包的期望冲突代码，逗号分隔")
    checks.set_defaults(func=cmd_checks)

    ev = sub.add_parser("eval", help="批量跑条件并打分")
    ev.add_argument("--conditions", nargs="+", default=["direct", "self_check", "tool_agent", "decompose"])
    ev.add_argument("--packets", nargs="+", default=["A", "B"])
    partitions = ev.add_mutually_exclusive_group()
    partitions.add_argument("--split", choices=["dev", "test"], help="使用历史实验的 47/63 包划分")
    partitions.add_argument("--dataset-split", choices=["validation", "test"], help="使用公开的 497/213 包完整划分")
    partitions.add_argument("--validation-ids", type=Path, help="JSON list with validation IDs only")
    ev.add_argument("--split-manifest", default=None, help="划分清单路径")
    ev.add_argument("--limit", type=int, help="Size of the deterministic validation subset")
    ev.add_argument("--workers", type=int, default=1, help="Concurrent packets on the same model endpoint")
    ev.add_argument("--resume", action="store_true", help="Reuse compatible completed packet checkpoints")
    ev.add_argument("--records", type=Path)
    ev.add_argument("--out", type=Path)
    ev.add_argument("--backend", choices=["ollama", "openai"], default="ollama")
    ev.add_argument("--model")
    ev.add_argument("--host")
    ev.add_argument("--num-ctx", type=int, default=20480)
    ev.add_argument("--max-tokens", type=int, default=4096)
    ev.add_argument("--temperature", type=float, default=0.0)
    ev.add_argument("--max-steps", type=int, default=6)
    ev.add_argument("--max-tool-calls", type=int, default=4)
    ev.add_argument("--context-budget", type=int, default=14000)
    ev.add_argument("--evidence-batch-size", type=int, default=3)
    ev.set_defaults(func=cmd_eval)

    score = sub.add_parser("score", help="给任意答卷目录打分")
    score.add_argument("--answers", type=Path, required=True)
    score.add_argument("--packets", nargs="+", default=["A", "B"])
    score.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    score.set_defaults(func=cmd_score)

    audit = sub.add_parser("audit-validation", help="Compare reconciliation on validation only")
    audit.add_argument("--records", required=True, type=Path)
    audit.add_argument("--validation-ids", required=True, type=Path)
    audit.add_argument("--out", type=Path)
    audit.set_defaults(func=cmd_audit)

    payments = sub.add_parser("audit-payment-validation", help="Replay payment evidence controls on validation OCR")
    payments.add_argument("--records", required=True, type=Path)
    payments.add_argument("--validation-ids", required=True, type=Path)
    payments.add_argument("--answers", required=True, type=Path)
    payments.add_argument("--out", required=True, type=Path)
    payments.set_defaults(func=cmd_payment_validation)

    diagnose = sub.add_parser("diagnose-validation", help="Break down normal-packet posting and reference errors")
    diagnose.add_argument("--records", required=True, type=Path)
    diagnose.add_argument("--validation-ids", required=True, type=Path)
    diagnose.add_argument("--answers", required=True, type=Path)
    diagnose.add_argument("--out", required=True, type=Path)
    diagnose.set_defaults(func=cmd_diagnose)

    compare = sub.add_parser("compare-validation", help="Compare the cost and quality of two complete validation runs")
    compare.add_argument("--before", required=True, type=Path)
    compare.add_argument("--after", required=True, type=Path)
    compare.add_argument("--validation-ids", required=True, type=Path)
    compare.add_argument("--out", required=True, type=Path)
    compare.set_defaults(func=cmd_compare)

    replay = sub.add_parser("audit-replay", help="Replay two audit agents on frozen validation journal answers")
    replay.add_argument("--records", required=True, type=Path)
    replay.add_argument("--validation-ids", required=True, type=Path)
    replay.add_argument("--answers", required=True, type=Path)
    replay.add_argument("--out", required=True, type=Path)
    replay.add_argument("--packets", nargs="+")
    replay.add_argument("--model", default="Qwen3-14B")
    replay.add_argument("--host", default="http://127.0.0.1:8014/v1")
    replay.add_argument("--workers", type=int, default=1)
    replay_modes = replay.add_mutually_exclusive_group()
    replay_modes.add_argument("--receivables", action="store_true", help="Compare three receivables deletion routes")
    replay_modes.add_argument("--event-ownership", action="store_true", help="Replay evidenced event removals")
    replay_modes.add_argument("--omission-ranking", action="store_true", help="Compare omission ranking at equal budget")
    replay_modes.add_argument("--posting-evidence-trials", action="store_true", help="Replay journal evidence trials")
    replay_modes.add_argument("--posting-control", help="Replay one evidenced posting tool or 'combined'")
    replay_modes.add_argument("--deposit-refunds", action="store_true", help="Compare refund tool and Agent review")
    replay.add_argument("--run-results", type=Path, help="Source run for rolling back approved omission additions")
    replay.set_defaults(func=cmd_audit_replay)

    split_parser = sub.add_parser("split", help="数据集划分（dev/test）")
    split_sub = split_parser.add_subparsers(dest="split_command", required=True)
    split_build = split_sub.add_parser("build", help="生成划分清单")
    split_build.add_argument("--out", default=None)
    split_build.add_argument("--seed", type=int, default=42)
    split_build.add_argument("--dev-clean", type=int, default=24)
    split_build.add_argument("--test-clean", type=int, default=40)
    split_build.set_defaults(func=cmd_split_build)
    split_verify = split_sub.add_parser("verify", help="校验划分内容与重叠")
    split_verify.add_argument("--manifest", default=None)
    split_verify.set_defaults(func=cmd_split_verify)

    selftest = sub.add_parser("selftest", help="离线自检（不联网）")
    selftest.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    selftest.set_defaults(func=cmd_selftest)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
