"""Executable research workflows with explicit inputs and artifact directories."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from ashare_agent import __version__
from ashare_agent.audit import AuditLedger, verify_ledger
from ashare_agent.backtest import run_backtest
from ashare_agent.data import (
    AKShareProvider,
    BaoStockProvider,
    MarketBar,
    RawStore,
    TushareProvider,
    market_frame,
)
from ashare_agent.demo import run_demo
from ashare_agent.domain import ReplayMode, utc
from ashare_agent.judge import LayaHttpJudge, LocalTextJudge, Question, TrainingExample
from ashare_agent.models import TemporalWindows, fit_walk_forward, probability_metrics
from ashare_agent.workflow import Budget, ClaimAssessment, analyze_snapshot


class MarketProvider(Protocol):
    def market_bars(
        self,
        security: str,
        start_date: date,
        end_date: date,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[MarketBar, ...]: ...


def _json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False),
        encoding="utf-8",
    )


def _output(path: str) -> Path:
    output = Path(path)
    output.mkdir(parents=True, exist_ok=True)
    return output


def _audit_artifacts(output: Path, phase: str, inputs: tuple[Path, ...]) -> None:
    """Record the actual execution clock and immutable input/output fingerprints."""
    now = datetime.now(UTC)
    ledger = AuditLedger(output / "audit.jsonl", run_id=phase, versions={"code": __version__})
    ledger.append(
        phase,
        {
            "executed_at": now.isoformat(),
            "input_sha256": {
                str(path.resolve()): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in inputs
            },
            "output_sha256": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(output.iterdir())
                if path.is_file() and path.name != "audit.jsonl"
            },
        },
        generated_at=now,
        data_cutoff=now,
    )


def _judge_fixture(output: Path) -> None:
    question = Question(
        id="event_direction",
        type="choice",
        instructions="按明确披露内容判断盈利指标变化方向，传闻或无变化为neutral。",
        criteria={
            "positive": "盈利指标明确改善",
            "negative": "盈利指标明确下降",
            "neutral": "没有确认变化或是传闻",
        },
    )
    examples = []
    start = datetime(2024, 1, 1, tzinfo=UTC)
    for index in range(120):
        label = question.labels[index % 3]
        templates = {
            "positive": "公告披露归母净利润同比增长",
            "negative": "公告披露归母净利润同比下降",
            "neutral": "传闻尚未证实，无确认盈利变化",
        }
        observed = start + timedelta(days=index)
        example = TrainingExample(
            id=f"synthetic-{index}",
            text=f"公司{index}：{templates[label]}，样本编号{index}。",
            label=label,
            observed_at=observed,
            resolved_at=observed + timedelta(hours=1),
        )
        examples.append(example)
    _write_json(output / "question.json", question.model_dump(mode="json"))
    (output / "labels.jsonl").write_text(
        "\n".join(item.model_dump_json() for item in examples) + "\n", encoding="utf-8"
    )
    judge = LocalTextJudge(minimum_probability=0.55).fit(
        examples,
        question,
        calibration_start=start + timedelta(days=90),
        cutoff=start + timedelta(days=120),
    )
    judge.save(output / "judge.joblib")
    _write_json(
        output / "judge-training.json",
        {
            "synthetic": True,
            "metadata": judge.metadata,
            "example_prediction": judge.predict(
                "公告披露归母净利润同比增长，公司业绩改善。", question
            ).model_dump(mode="json"),
        },
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A股时点证据研究系统，所有交易均为本地模拟")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="固定种子合成数据完整实验")
    demo.add_argument("--output", default="runs/demo")
    demo.add_argument("--seed", type=int, default=42)
    demo.add_argument("--sessions", type=int, default=780)
    fixture = sub.add_parser("judge-demo", help="训练并校准合成标签的本地结构化判断器")
    fixture.add_argument("--output", default="runs/judge-demo")
    fetch = sub.add_parser("fetch-market", help="采集未复权行情，实际错误显式返回")
    fetch.add_argument("--provider", choices=["baostock", "akshare", "tushare"], default="baostock")
    fetch.add_argument("--asset", required=True)
    fetch.add_argument("--start", type=date.fromisoformat, required=True)
    fetch.add_argument("--end", type=date.fromisoformat, required=True)
    fetch.add_argument("--output", default="runs/market")
    ingest = sub.add_parser("ingest", help="将RawDocument JSONL幂等归档")
    ingest.add_argument("--input", required=True)
    ingest.add_argument("--database", default="sqlite+pysqlite:///runs/archive.db")
    ingest.add_argument("--dataset", default="default")
    analyze = sub.add_parser("analyze", help="按明确截止时刻读取历史版本并生成证据报告")
    analyze.add_argument("--database", required=True)
    analyze.add_argument("--asset", required=True)
    analyze.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    analyze.add_argument("--decision-at", type=datetime.fromisoformat, required=True)
    analyze.add_argument("--mode", choices=["public", "system"], default="public")
    analyze.add_argument("--dataset", default="default")
    analyze.add_argument("--assessments")
    analyze.add_argument("--output", default="runs/analysis")
    train = sub.add_parser("train", help="按四个时间区间训练LightGBM、OOF融合和校准")
    train.add_argument("--bars", required=True)
    train.add_argument("--horizon", type=int, choices=[5, 20, 60], default=20)
    train.add_argument(
        "--windows",
        required=True,
        help="JSON的train_start/fusion_start/calibration_start/test_start/test_end",
    )
    train.add_argument("--output", default="runs/train")
    backtest = sub.add_parser("backtest", help="独立风险与次日开盘成交模拟")
    backtest.add_argument("--bars", required=True)
    backtest.add_argument("--predictions", required=True)
    backtest.add_argument("--output", default="runs/backtest")
    judge_train = sub.add_parser("train-judge", help="用人工标签训练结构化判断器")
    judge_train.add_argument("--question", required=True)
    judge_train.add_argument("--labels", required=True)
    judge_train.add_argument("--calibration-start", type=datetime.fromisoformat, required=True)
    judge_train.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    judge_train.add_argument("--output", default="runs/judge")
    judge = sub.add_parser("judge", help="调用本地已训练判断器，或Laya服务")
    judge.add_argument("--question", required=True)
    judge.add_argument("--text", required=True)
    backend = judge.add_mutually_exclusive_group(required=True)
    backend.add_argument("--model")
    backend.add_argument("--laya-url")
    verify = sub.add_parser("verify-audit", help="检查审计事件链")
    verify.add_argument("--input", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "demo":
            demo_result = run_demo(Path(args.output), seed=args.seed, sessions=args.sessions)
            print(
                json.dumps(
                    {
                        "output": str(Path(args.output).resolve()),
                        "synthetic": True,
                        "audit_events": demo_result["audit_events"],
                    },
                    ensure_ascii=False,
                )
            )
        elif args.command == "judge-demo":
            _judge_fixture(_output(args.output))
            print(f"Synthetic judgment fixtures and model: {Path(args.output).resolve()}")
        elif args.command == "fetch-market":
            providers: dict[str, Callable[[], MarketProvider]] = {
                "baostock": BaoStockProvider,
                "akshare": AKShareProvider,
                "tushare": TushareProvider,
            }
            provider = providers[args.provider]()
            bars = provider.market_bars(args.asset, args.start, args.end)
            frame = market_frame(bars)
            output = _output(args.output)
            frame.to_csv(output / "bars.csv", index=False)
            _write_json(
                output / "provenance.json",
                {
                    "provider": args.provider,
                    "asset": args.asset,
                    "start": str(args.start),
                    "end": str(args.end),
                    "rows": len(frame),
                    "price_basis": "unadjusted",
                    "historical_universe_verified": False,
                    "captured_at": datetime.now(UTC).isoformat(),
                },
            )
            print(
                f"Fetched {len(frame)} bars; "
                "supply verified historical eligibility before backtest."
            )
        elif args.command == "ingest":
            Path("runs").mkdir(exist_ok=True)
            store = RawStore(args.database)
            imported_records = store.import_jsonl(Path(args.input), args.dataset)
            store.close()
            print(f"Archive imported: {imported_records}")
        elif args.command == "analyze":
            analysis_cutoff, analysis_decision = utc(args.cutoff), utc(args.decision_at)
            if analysis_decision < analysis_cutoff:
                raise ValueError("Decision precedes data cutoff")
            store = RawStore(args.database)
            assessments = (
                tuple(
                    ClaimAssessment.model_validate_json(line)
                    for line in Path(args.assessments).read_text(encoding="utf-8").splitlines()
                    if line.strip()
                )
                if args.assessments
                else ()
            )
            output = _output(args.output)
            analysis_ledger = AuditLedger(
                output / "audit.jsonl",
                run_id=f"analysis-{args.asset}",
                versions={
                    "code": __version__,
                    "data": args.dataset,
                    "replay_mode": args.mode,
                    "rules": "mechanisms-v1",
                },
            )
            analysis_result = analyze_snapshot(
                store,
                args.asset,
                data_cutoff=args.cutoff,
                decision_at=args.decision_at,
                replay_mode=ReplayMode(args.mode),
                dataset_version=args.dataset,
                assessments=assessments,
                budget=Budget(max_steps=100),
                ledger=analysis_ledger,
            )
            (output / "report.md").write_text(analysis_result.report, encoding="utf-8")
            _write_json(
                output / "analysis.json",
                {
                    "snapshot": analysis_result.snapshot.model_dump(mode="json"),
                    "claims": [claim.model_dump(mode="json") for claim in analysis_result.claims],
                    "graph_vector": analysis_result.graph_vector,
                    "status": analysis_result.status,
                    "steps": analysis_result.steps,
                    "proof_graph": analysis_result.graph.export_snapshot(),
                },
            )
            store.export_jsonl(output / "raw.jsonl", args.dataset)
            store.close()
            _audit_artifacts(
                output, "analysis_artifacts", (Path(args.assessments),) if args.assessments else ()
            )
            print(f"Analysis status: {analysis_result.status}; {output.resolve()}")
        elif args.command == "train":
            frame = pd.read_csv(args.bars)
            windows = TemporalWindows(**_json(args.windows))
            training_result = fit_walk_forward(frame, args.horizon, windows=windows)
            output = _output(args.output)
            training_result.model.save(output / "forecast.joblib")
            training_result.predictions.to_csv(output / "predictions.csv", index=False)
            mature = training_result.predictions.loc[
                training_result.predictions["label"].notna()
                & training_result.predictions["p_final"].notna()
            ]
            _write_json(
                output / "training.json",
                {
                    "metadata": training_result.metadata,
                    "scored_rows": len(mature),
                    "prediction_rows": len(training_result.predictions),
                    "metrics": probability_metrics(
                        mature["label"].tolist(), mature["p_final"].tolist()
                    ),
                },
            )
            _audit_artifacts(output, "training_artifacts", (Path(args.bars), Path(args.windows)))
            print(f"Trained and independently calibrated: {output.resolve()}")
        elif args.command == "backtest":
            backtest_result = run_backtest(pd.read_csv(args.bars), pd.read_csv(args.predictions))
            output = _output(args.output)
            backtest_result.equity.to_csv(output / "equity.csv", index=False)
            _write_json(output / "metrics.json", backtest_result.metrics)
            from dataclasses import asdict

            _write_json(output / "orders.json", [asdict(order) for order in backtest_result.orders])
            _write_json(output / "diagnostics.json", backtest_result.diagnostics)
            _audit_artifacts(
                output, "backtest_artifacts", (Path(args.bars), Path(args.predictions))
            )
            print(f"Backtest complete: {output.resolve()}")
        elif args.command == "train-judge":
            question = Question.model_validate(_json(args.question))
            samples = [
                TrainingExample.model_validate_json(line)
                for line in Path(args.labels).read_text(encoding="utf-8-sig").splitlines()
                if line.strip()
            ]
            judge = LocalTextJudge().fit(
                samples, question, calibration_start=args.calibration_start, cutoff=args.cutoff
            )
            output = _output(args.output)
            judge.save(output / "judge.joblib")
            _write_json(output / "training.json", judge.metadata)
            print(f"Judgment model trained: {output.resolve()}")
        elif args.command == "judge":
            question = Question.model_validate(_json(args.question))
            if args.model:
                prediction = LocalTextJudge.load(args.model, trusted=True).predict(
                    args.text, question
                )
            else:
                prediction = LayaHttpJudge(args.laya_url).predict(args.text, question)
            print(prediction.model_dump_json(indent=2))
        else:
            print(
                json.dumps(
                    {"valid": True, "events": len(verify_ledger(Path(args.input)))},
                    ensure_ascii=False,
                )
            )
    except (ValueError, RuntimeError, OSError) as exc:
        print(
            json.dumps(
                {"status": "failed", "error_type": type(exc).__name__, "reason": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
