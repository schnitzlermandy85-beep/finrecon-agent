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
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from statistics import median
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
DATASET_ROOT = REPO_ROOT / "data" / "finbalance"


def load_dataset_split(split: str, records_path: Path | None = None) -> dict[str, Any]:
    """Load the complete published split and reject missing, duplicate or extra packets."""
    records_path = records_path or DATASET_ROOT / split / "records.jsonl"
    if not records_path.is_file():
        raise ValueError(f"Missing {records_path}. Extract {split}.tar.zst or pass --records.")
    with (DATASET_ROOT / "split_manifest.jsonl").open(encoding="utf-8") as manifest:
        rows = (json.loads(line) for line in manifest)
        expected = {row["record_id"] for row in rows if row["split"] == split}
    records = load_records(records_path)
    packets = {record.record_id: record for record in records}
    if not expected or len(records) != len(packets) or packets.keys() != expected:
        raise ValueError(f"The records must exactly match the published {split} split")
    return packets


def load_packet_records(records_path: Path, packets: list[str]) -> dict[str, Any]:
    """按题包名（A/B…）载入上游 record：题包名由 gold 文件决定。"""
    records = {record.record_id: record for record in load_records(records_path)}
    mapping: dict[str, Any] = {}
    for packet in packets:
        gold_path = REPO_ROOT / "examples" / "finbalance_baseline" / "gold" / f"{packet}.json"
        record_id = json.loads(gold_path.read_text(encoding="utf-8"))["record_id"]
        mapping[packet] = records[record_id]
    return mapping


def load_validation_records(records_path: Path, ids_path: Path, limit: int | None = None) -> dict[str, Any]:
    """Require a validation-only ID list and select a deterministic stratified subset."""
    ids = json.loads(ids_path.read_text(encoding="utf-8"))
    records = load_records(records_path)
    if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids):
        raise ValueError("Expected a nonempty JSON list of unique validation IDs")
    if {record.record_id for record in records} != set(ids) or len(records) != len(ids):
        raise ValueError("The records must exactly match the validation-only IDs")
    if limit is None:
        return {record.record_id: record for record in records}
    if limit < 1:
        raise ValueError("Validation sample size must be positive")
    groups = defaultdict(deque)
    for record in sorted(records, key=lambda r: sha256(f"finrecon-validation-v1:{r.record_id}".encode()).digest()):
        code = next(iter(record.expected_inconsistency_codes), "")
        group = (code, "") if code else ("", record.industry)
        groups[group].append(record)
    clean = [group for group in sorted(groups) if not group[0]]
    conflict = [group for group in sorted(groups) if group[0]]
    order = [group for pair in zip_longest(clean, conflict) for group in pair if group is not None]
    selected = {}
    while order and len(selected) < limit:
        for group in list(order):
            record = groups[group].popleft()
            selected[record.record_id] = record
            if not groups[group]:
                order.remove(group)
            if len(selected) >= limit:
                break
    return selected


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, payload: Any) -> None:
    temp = path.with_suffix(path.suffix + ".pending")
    _write(temp, json.dumps(payload, ensure_ascii=False, indent=2))
    temp.replace(path)


def audit_reconciliation(records: dict[str, Any]) -> dict[str, Any]:
    """Measure the old and indexed reconciliation engines without model inference."""
    from finrecon.checks import reconcile
    from finrecon.evidence import PacketEvidence
    from finrecon.invariants import reconcile_evidence

    def indexed(record: Any) -> list:
        return reconcile_evidence(PacketEvidence(record))

    report = {}
    for name, run in (("legacy", reconcile), ("indexed", indexed)):
        counts: Counter[str] = Counter()
        errors_by_code: Counter[str] = Counter()
        started = time.perf_counter()
        for record in records.values():
            exact_codes = set(record.expected_inconsistency_codes)
            observed = {finding.code for finding in run(record)}
            if not record.expected_inconsistency:
                counts["false_alarm" if observed else "true_clean"] += 1
            elif observed == exact_codes:
                counts["exact_conflict"] += 1
            else:
                counts["wrong_code" if observed else "missed_conflict"] += 1
                errors_by_code.update(exact_codes)
        report[name] = {
            "packets": len(records),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            **{key: counts[key] for key in ("true_clean", "false_alarm", "exact_conflict", "wrong_code", "missed_conflict")},
            "errors_by_code": dict(sorted(errors_by_code.items())),
        }
    return report


def evaluate(
    packet_records: dict[str, Any],
    conditions: list[str],
    client: ChatClient,
    config: AgentConfig,
    out_dir: Path,
    *,
    workers: int = 1,
    resume: bool = False,
    packet_runner: Callable[[str, str, ChatClient, Any, str, AgentConfig], AgentResult] | None = None,
) -> dict[str, Any]:
    if workers < 1:
        raise ValueError("workers must be positive")
    if len(set(conditions)) != len(conditions) or not conditions:
        raise ValueError("conditions must be nonempty and unique")
    if any(Path(name).name != name or name in {".", ".."} for name in packet_records):
        raise ValueError("packet names must be path-safe")
    started = time.perf_counter()
    source_files = sorted(Path(__file__).parent.glob("*.py"))
    signature = {
        "model": client.model, "backend": type(client).__name__, "host": getattr(client, "host", None),
        "workers": workers, "conditions": conditions, "config": asdict(config),
        "source": sha256(b"".join(path.read_bytes() for path in source_files)).hexdigest(),
        "records": sha256(json.dumps([(key, asdict(record)) for key, record in packet_records.items()],
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
    }
    # Normalize tuple-valued settings to their JSON representation before checking a resume.
    signature = json.loads(json.dumps(signature))
    checkpoints = out_dir / "checkpoint"
    manifest = checkpoints / "run.json"
    if manifest.exists():
        if not resume or json.loads(manifest.read_text(encoding="utf-8")) != signature:
            raise ValueError("Output already contains a run with different settings or --resume was omitted")
    else:
        _write_json(manifest, signature)
    previous_wall = 0.0
    progress = out_dir / "results.partial.json"
    if resume and progress.exists():
        previous_wall = json.loads(progress.read_text(encoding="utf-8")).get("wall_seconds", 0.0)
    results: dict[str, Any] = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "model": client.model,
        "conditions": conditions,
        "packets": {},
        "run": signature,
    }

    def evaluate_packet(item: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        packet, record = item
        checkpoint = checkpoints / f"{sha256(packet.encode()).hexdigest()}.json"
        if resume and checkpoint.exists():
            return packet, json.loads(checkpoint.read_text(encoding="utf-8"))
        # The official IDs can spell out the expected conflict. Keep labels on the scoring side.
        visible = replace(
            record,
            record_id="Packet",
            expected_entries=[],
            expected_balance_sheet=None,
            expected_inconsistency=False,
            expected_inconsistency_codes=[],
            inconsistency_reasons=[],
        )
        base_prompt = build_prompt(visible)
        row = {
            "record_id": record.record_id,
            "stratum": stratum_of(record),
            "inconsistent": bool(record.expected_inconsistency),
            "conditions": {},
        }
        for condition in conditions:
            started = time.perf_counter()
            print(f"  [{packet}/{condition}] 推理中…", flush=True)
            result = (packet_runner(packet, condition, client, visible, base_prompt, config) if packet_runner
                      else run_condition(condition, client, visible, base_prompt, config))
            elapsed = time.perf_counter() - started
            raw_score = score_answer(record, result.text)
            guarded_score = score_answer(record, result.guarded.text)

            _write(out_dir / "raw" / condition / f"{packet}.json", result.text)
            _write(out_dir / "answers" / condition / f"{packet}.json", result.guarded.text)

            entry = {
                "elapsed_seconds": round(elapsed, 3),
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
                    "extraction": result.extraction,
                    "citation_changes": result.citation_changes,
                    "ownership_changes": result.ownership_changes,
                    "audit": result.audit,
                },
            }
            row["conditions"][condition] = entry
            print(
                f"  [{packet}/{condition}] {guarded_score['points']:.2f} 分"
                f"（原始 {raw_score['raw_points']:.2f}），{elapsed:.1f}s，"
                f"工具 {len(result.tool_calls)} 次，tokens "
                f"{result.usage.get('total_tokens', 0)}",
                flush=True,
            )
        _write_json(checkpoint, row)
        return packet, row

    if workers == 1:
        completed = map(evaluate_packet, packet_records.items())
        executor = None
    else:
        from concurrent.futures import as_completed

        executor = ThreadPoolExecutor(max_workers=workers)
        completed = (future.result() for future in as_completed(
            [executor.submit(evaluate_packet, item) for item in packet_records.items()]
        ))
    try:
        for count, (packet, row) in enumerate(completed, start=1):
            results["packets"][packet] = row
            if count <= 4 or count % 20 == 0:
                results["wall_seconds"] = round(previous_wall + time.perf_counter() - started, 3)
                _write_json(progress, results)
    finally:
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)

    results["packets"] = {packet: results["packets"][packet] for packet in packet_records}
    scores = {
        condition: {packet: row["conditions"][condition]["points"] for packet, row in results["packets"].items()}
        for condition in conditions
    }

    results["scores"] = {
        condition: {
            "per_packet": per_packet,
            "mean": round(sum(per_packet.values()) / len(per_packet), 2) if per_packet else 0.0,
        }
        for condition, per_packet in scores.items()
    }
    results["finished_at"] = datetime.now().isoformat(timespec="seconds")
    results["wall_seconds"] = round(previous_wall + time.perf_counter() - started, 3)

    _write_json(out_dir / "results.json", results)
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

    lines += ["", "## 推理成本", "", f"整轮墙钟耗时 {results.get('wall_seconds', 0):.2f} 秒。", "",
              "| 条件 | 总模型调用 | 总 tokens | 包耗时合计（秒） | 单包中位耗时（秒） |",
              "|---|---:|---:|---:|---:|"]
    for condition in conditions:
        runs = [results["packets"][packet]["conditions"][condition] for packet in packets]
        if runs:
            calls = sum(run["agent"]["steps"] for run in runs)
            tokens = sum(run["agent"]["usage"].get("total_tokens", 0) for run in runs)
            total_latency = sum(run["elapsed_seconds"] for run in runs)
            latency = median(run["elapsed_seconds"] for run in runs)
            lines.append(f"| {condition} | {calls} | {tokens} | {total_latency:.2f} | {latency:.2f} |")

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
