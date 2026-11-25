"""数据集划分：开发集（dev）用于迭代，测试集（test）冻结后只用于最终打分。

上游 FinBalance 给的是两个官方 split：
- ``coverage``：143 条（120 正常 + 23 种冲突各 1 条），冒烟与消融用
- ``main``：710 条（480 正常 + 23 种冲突各 10 条），论文核心评测

本项目在此之上再切一刀，保证"改规则"和"报分数"用的是不同数据：

- **dev** 取自 ``coverage``：23 条冲突（每种代码 1 条）+ 分层抽样的正常包。规则只允许在 dev 上调。
- **test** 取自 ``main``：每种冲突代码 1 条 + 分层抽样的正常包，内容哈希写进清单并冻结。
  在规则冻结前不跑 test；跑过并据此改规则，test 即作废，需重新生成。

划分本身由 record_id 的哈希确定性生成，同 seed 同结果，可复核。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = REPO_ROOT.parent / "finbalance" / "data"
DEFAULT_SPLIT = REPO_ROOT / "configs" / "finbalance_split.json"

SPLIT_SOURCES = {"dev": "coverage", "test": "main"}


@dataclass
class SplitEntry:
    record_id: str
    stratum: str
    fingerprint: str


@dataclass
class SplitSet:
    name: str
    source: str
    entries: list[SplitEntry] = field(default_factory=list)

    @property
    def record_ids(self) -> list[str]:
        return [entry.record_id for entry in self.entries]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "count": len(self.entries),
            "records": [
                {
                    "record_id": entry.record_id,
                    "stratum": entry.stratum,
                    "fingerprint": entry.fingerprint,
                }
                for entry in self.entries
            ],
        }


def fingerprint(record: Any) -> str:
    """内容指纹：单据文本 + 期间 + 冲突标记，不含任何标准答案金额。"""
    payload = {
        "record_id": record.record_id,
        "period": [str(record.period_start), str(record.period_end)],
        "documents": [
            [
                document.doc_id,
                document.doc_type,
                hashlib.sha256((document.ocr_text or "").encode("utf-8")).hexdigest(),
            ]
            for document in record.documents
        ],
        "inconsistent": bool(record.expected_inconsistency),
        "codes": list(record.expected_inconsistency_codes or []),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def stratum_of(record: Any) -> str:
    period = (record.metadata or {}).get("period_type") or "unknown"
    if record.expected_inconsistency:
        codes = record.expected_inconsistency_codes or ["unknown"]
        return f"conflict:{codes[0]}"
    return f"clean:{record.industry}:{period}:{record.difficulty_level}"


def _order_key(record: Any, seed: int) -> str:
    return hashlib.sha256(f"{seed}:{record.record_id}".encode()).hexdigest()


def _spread(items: list[Any], take: int) -> list[Any]:
    """在已排序列表上均匀取样，保证跨 stratum 覆盖。"""
    if take >= len(items) or take <= 0:
        return list(items)
    step = len(items) / take
    return [items[int(index * step)] for index in range(take)]


def build_split(
    records: Iterable[Any],
    *,
    name: str,
    source: str,
    seed: int = 42,
    clean_take: int = 24,
    conflicts_per_code: int = 1,
    exclude: set[str] | None = None,
) -> SplitSet:
    """按 stratum 确定性抽样。``exclude`` 用于保证 test 不会混入 dev 的题包。"""
    excluded = exclude or set()
    pool = [record for record in records if record.record_id not in excluded]
    order = {record.record_id: _order_key(record, seed) for record in pool}

    conflicts: dict[str, list[Any]] = {}
    clean_cells: dict[str, list[Any]] = {}
    for record in pool:
        if record.expected_inconsistency:
            for code in record.expected_inconsistency_codes or ["unknown"]:
                conflicts.setdefault(code, []).append(record)
        else:
            clean_cells.setdefault(stratum_of(record), []).append(record)

    chosen: dict[str, Any] = {}
    for code, group in sorted(conflicts.items()):
        ranked = sorted(group, key=lambda record: order[record.record_id])
        for record in ranked[:conflicts_per_code]:
            chosen[record.record_id] = record

    cell_names = sorted(clean_cells)
    cells = [clean_cells[cell] for cell in cell_names]
    per_cell = max(1, min(1, clean_take // max(1, len(cells))) or 1)
    picked_cells = _spread(list(range(len(cells))), clean_take)
    for index in picked_cells:
        group = sorted(clean_cells[cell_names[index]], key=lambda r: order[r.record_id])
        for record in group[:per_cell]:
            chosen[record.record_id] = record

    entries = [
        SplitEntry(record_id=record.record_id, stratum=stratum_of(record), fingerprint=fingerprint(record))
        for record in sorted(chosen.values(), key=lambda r: r.record_id)
    ]
    return SplitSet(name=name, source=source, entries=entries)


def build_all(
    records_by_source: dict[str, Iterable[Any]],
    *,
    seed: int = 42,
    clean_take: dict[str, int] | None = None,
) -> dict[str, Any]:
    clean_take = clean_take or {"dev": 24, "test": 40}
    sets: dict[str, SplitSet] = {}
    used: set[str] = set()
    for name, source in SPLIT_SOURCES.items():
        records = list(records_by_source[source])
        sets[name] = build_split(
            records,
            name=name,
            source=source,
            seed=seed,
            clean_take=clean_take[name],
            exclude=used,
        )
        used |= set(sets[name].record_ids)
    return {
        "version": 1,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "seed": seed,
        "protocol": {
            "dev": "取自 coverage，用于发现问题与修改规则；允许反复运行",
            "test": "取自 main，内容哈希冻结；规则冻结后只跑一次用于最终打分",
            "reuse_policy": "一旦根据 test 结果修改规则，test 即作废，必须重新生成",
        },
        "splits": {name: item.to_dict() for name, item in sets.items()},
    }


def write_split(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_split(path: Path = DEFAULT_SPLIT) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def select(payload: dict[str, Any], name: str, records_by_id: dict[str, Any]) -> dict[str, Any]:
    block = payload["splits"][name]
    selected: dict[str, Any] = {}
    for entry in block["records"]:
        record_id = entry["record_id"]
        if record_id not in records_by_id:
            raise KeyError(f"{name} 里的 {record_id} 不在数据源中")
        selected[record_id] = records_by_id[record_id]
    return selected


def verify(payload: dict[str, Any], records_by_id: dict[str, Any]) -> list[str]:
    """校验划分内容未被改动（单据文本/期间/冲突标记）。"""
    problems: list[str] = []
    for name, block in payload["splits"].items():
        for entry in block["records"]:
            record = records_by_id.get(entry["record_id"])
            if record is None:
                problems.append(f"{name}:{entry['record_id']} 缺失")
                continue
            actual = fingerprint(record)
            if actual != entry["fingerprint"]:
                problems.append(f"{name}:{entry['record_id']} 内容指纹不一致")
    return problems


def overlap(payload: dict[str, Any]) -> set[str]:
    dev = {entry["record_id"] for entry in payload["splits"]["dev"]["records"]}
    test = {entry["record_id"] for entry in payload["splits"]["test"]["records"]}
    return dev & test
