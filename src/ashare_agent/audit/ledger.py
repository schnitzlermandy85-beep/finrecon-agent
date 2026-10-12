"""Append-only JSONL audit with a verifiable hash chain; not a digital signature."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ashare_agent.domain import utc


def canonical(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def verify_ledger(path: Path) -> list[dict[str, Any]]:
    previous = "0" * 64
    events: list[dict[str, Any]] = []
    if not path.exists():
        raise FileNotFoundError(path)
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        event = json.loads(line)
        required = {
            "sequence",
            "run_id",
            "phase",
            "generated_at",
            "data_cutoff",
            "versions",
            "previous_hash",
            "payload",
            "hash",
        }
        if not isinstance(event, dict) or set(event) != required:
            raise ValueError(f"Invalid audit schema at line {line_number}")
        if (
            type(event["sequence"]) is not int
            or not isinstance(event["payload"], dict)
            or not isinstance(event["versions"], dict)
            or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in event["versions"].items()
            )
            or any(
                not isinstance(event[key], str)
                for key in (
                    "run_id",
                    "phase",
                    "generated_at",
                    "data_cutoff",
                    "previous_hash",
                    "hash",
                )
            )
        ):
            raise ValueError(f"Invalid audit fields at line {line_number}")
        generated = utc(datetime.fromisoformat(event["generated_at"]))
        cutoff = utc(datetime.fromisoformat(event["data_cutoff"]))
        if generated < cutoff:
            raise ValueError(f"Invalid audit times at line {line_number}")
        digest = event.pop("hash", None)
        if event.get("previous_hash") != previous or event.get("sequence") != line_number:
            raise ValueError(f"Broken audit sequence at line {line_number}")
        computed = hashlib.sha256(canonical(event).encode("utf-8")).hexdigest()
        if digest != computed:
            raise ValueError(f"Audit content mismatch at line {line_number}")
        event["hash"] = digest
        previous = computed
        events.append(event)
    return events


class AuditLedger:
    def __init__(self, path: Path, *, run_id: str, versions: dict[str, str]) -> None:
        self.path = path
        self.run_id = run_id
        self.versions = dict(versions)
        self.events = verify_ledger(path) if path.exists() else []
        path.parent.mkdir(parents=True, exist_ok=True)

    def append(
        self, phase: str, payload: dict[str, Any], *, generated_at: datetime, data_cutoff: datetime
    ) -> str:
        generated_at, data_cutoff = utc(generated_at), utc(data_cutoff)
        if generated_at < data_cutoff:
            raise ValueError("Audit generation precedes cutoff")
        record: dict[str, Any] = {
            "sequence": len(self.events) + 1,
            "run_id": self.run_id,
            "phase": phase,
            "generated_at": generated_at.isoformat(),
            "data_cutoff": data_cutoff.isoformat(),
            "versions": self.versions,
            "previous_hash": self.events[-1]["hash"] if self.events else "0" * 64,
            "payload": payload,
        }
        # Freeze nested JSON values before persistence; caller mutations cannot alter the ledger.
        record = json.loads(canonical(record))
        digest = hashlib.sha256(canonical(record).encode("utf-8")).hexdigest()
        record["hash"] = digest
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(canonical(record) + "\n")
        self.events.append(record)
        return digest
