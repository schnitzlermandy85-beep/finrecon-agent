"""批量评测：跑条件、逐包打分、生成对照报告。

产物结构（默认 ``experiments/finbalance_baseline/runs/<时间戳>/``）：

    answers/<condition>/<packet>.json   守卫后的最终答卷
    raw/<condition>/<packet>.json       模型原始输出
    results.json                        逐包逐项分数与 agent 元数据
    report.md                           人读对照表
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from finbalance.benchmark.dataset import load_records
from finbalance.benchmark.prompt import build_prompt

from finrecon.agents import AgentConfig, AgentResult, run_condition
from finrecon.clients import ChatClient
from finrecon.rubric import score_answer
from finrecon.split import stratum_of

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RECORDS = REPO_ROOT.parent / "finbalance" / "data" / "coverage" / "records.jsonl"
DEFAULT_EXPERIMENTS = REPO_ROOT / "experiments" / "finbalance_baseline" / "runs"


def load_packet_records(records_path: Path, packets: list[str]) -> dict[str, Any]:
    """按题包名（A/B…）载入上游 record：题包名由 gold 文件决定。"""
    records = {record.record_id: record for record in load_records(records_path)}
    mapping: dict[str, Any] = {}
    for packet in packets:
        gold_path = REPO_ROOT / "examples" / "finbalance_baseline" / "gold" / f"{packet}.json"
        record_id = json.loads(gold_path.read_text(encoding="utf-8"))["record_id"]
        mapping[packet] = records[record_id]
    return mapping


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def evaluate(
    packet_records: dict[str, Any],
    conditions: list[str],
    client: ChatClient,
    config: AgentConfig,
    out_dir: Path,
) -> dict[str, Any]:
    results: dict[str, Any] = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "model": client.model,
        "conditions": conditions,
        "packets": {},
    }
    scores: dict[str, dict[str, float]] = {condition: {} for condition in conditions}

    for packet, record in packet_records.items():
        base_prompt = build_prompt(record)
        results["packets"][packet] = {
            "record_id": record.record_id,
            "stratum": stratum_of(record),
            "inconsistent": bool(record.expected_inconsistency),
            "conditions": {},
        }
        for condition in conditions:
            started = time.perf_counter()
            print(f"  [{packet}/{condition}] 推理中…", flush=True)
            result: AgentResult = run_condition(condition, client, record, base_prompt, config)
            elapsed = time.perf_counter() - started
            raw_score = score_answer(record, result.text)
            guarded_score = score_answer(record, result.guarded.text)

            _write(out_dir / "raw" / condition / f"{packet}.json", result.text)
            _write(out_dir / "answers" / condition / f"{packet}.json", result.guarded.text)

            entry = {
                "raw_points": raw_score["raw_points"],
                "raw_parse_ok": raw_score["raw_parse_ok"],
                "points": guarded_score["points"],
                "metrics": guarded_score.get("metrics"),
                "repairs": len(guarded_score.get("repairs") or []),
                "agent": {
                    "steps": result.steps,
                    "tool_calls": result.tool_calls,
                    "usage": result.usage,
                    "overrides": result.guarded.overrides,
                    "notes": result.guarded.notes,
                    "truncated_context": result.truncated_context,
                    "findings": [finding.to_dict() for finding in result.findings],
                },
            }
            results["packets"][packet]["conditions"][condition] = entry
            scores[condition][packet] = guarded_score["points"]
            print(
                f"  [{packet}/{condition}] {guarded_score['points']:.2f} 分"
                f"（原始 {raw_score['raw_points']:.2f}），{elapsed:.1f}s，"
                f"工具 {len(result.tool_calls)} 次，tokens "
                f"{result.usage.get('total_tokens', 0)}",
                flush=True,
            )
            _write(
                out_dir / "results.partial.json",
                json.dumps(results, ensure_ascii=False, indent=2),
            )

    results["scores"] = {
        condition: {
            "per_packet": per_packet,
            "mean": round(sum(per_packet.values()) / len(per_packet), 2) if per_packet else 0.0,
        }
        for condition, per_packet in scores.items()
    }
    results["finished_at"] = datetime.now().isoformat(timespec="seconds")

    _write(out_dir / "results.json", json.dumps(results, ensure_ascii=False, indent=2))
    _write(out_dir / "report.md", render_report(results))
    return results


def render_report(results: dict[str, Any]) -> str:
    packets = list(results["packets"])
    conditions = results["conditions"]
    clean = [p for p in packets if not results["packets"][p]["inconsistent"]]
    conflict = [p for p in packets if results["packets"][p]["inconsistent"]]

    def mean_of(condition: str, subset: list[str]) -> float:
        values = [
            results["packets"][packet]["conditions"][condition]["points"] for packet in subset
        ]
        return round(sum(values) / len(values), 2) if values else 0.0

    def missed(condition: str) -> int:
        return sum(
            1
            for packet in conflict
            if (results["packets"][packet]["conditions"][condition].get("metrics") or {}).get(
                "missed_inconsistency"
            )
        )

    lines = [
        "# FinBalance 本地模型对照",
        "",
        f"- 模型：`{results['model']}`",
        f"- 题包：{len(packets)} 个（正常 {len(clean)}，冲突 {len(conflict)}）",
        f"- 时间：{results['started_at']} → {results['finished_at']}",
        "",
        "| 条件 | 正常包均分 | 冲突包均分 | 总体均分 | 冲突漏报 |",
        "|---|---:|---:|---:|---:|",
    ]
    for condition in conditions:
        lines.append(
            f"| {condition} | {mean_of(condition, clean):.2f} | "
            f"{mean_of(condition, conflict):.2f} | "
            f"**{results['scores'][condition]['mean']:.2f}** | {missed(condition)} |"
        )

    lines += ["", "## 逐包成绩", "", "| 题包 | 类型 | " + " | ".join(conditions) + " |"]
    lines.append("|---|---" + "|---:" * len(conditions) + "|")
    for packet in sorted(packets, key=lambda p: (results["packets"][p]["inconsistent"], p)):
        row = results["packets"][packet]
        cells = " | ".join(
            f"{row['conditions'][condition]['points']:.2f}" for condition in conditions
        )
        kind = "冲突" if row["inconsistent"] else "正常"
        lines.append(f"| {packet} | {kind} | {cells} |")

    lines += ["", "## 守卫改写与告警", ""]
    for packet in packets:
        row = results["packets"][packet]
        for condition in conditions:
            overrides = row["conditions"][condition]["agent"]["overrides"]
            if overrides:
                lines.append(f"- `{packet}`/{condition}：" + "；".join(overrides))
    return "\n".join(lines)
