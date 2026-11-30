"""数据集划分的测试：确定性、分层覆盖、无重叠、指纹校验。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from finrecon.split import (
    build_all,
    build_split,
    fingerprint,
    overlap,
    select,
    stratum_of,
    verify,
)


def doc(doc_id: str, text: str) -> SimpleNamespace:
    return SimpleNamespace(doc_id=doc_id, doc_type="invoice", title="t", ocr_text=text)


def make_record(
    record_id: str,
    *,
    industry: str = "manufacturing",
    period: str = "month",
    level: int = 3,
    code: str | None = None,
    text: str | None = None,
) -> SimpleNamespace:
    codes = [code] if code else []
    return SimpleNamespace(
        record_id=record_id,
        industry=industry,
        difficulty_level=level,
        period_start="2025-01-01",
        period_end="2025-01-31",
        metadata={"period_type": period},
        documents=[doc(f"{record_id}-D1", text or f"amount {record_id}")],
        expected_inconsistency=bool(code),
        expected_inconsistency_codes=codes,
    )


def pool(
    size: int = 12,
    codes: tuple[str, ...] = ("a_mismatch", "b_mismatch"),
    prefix: str = "",
) -> list:
    records = [
        make_record(
            f"{prefix}CLEAN-{i:02d}",
            industry=["manufacturing", "retail", "field_services"][i % 3],
            period=["month", "quarter", "year"][i % 3],
            level=(i % 5) + 1,
        )
        for i in range(size)
    ]
    records += [make_record(f"{prefix}{code.upper()}-01", code=code) for code in codes]
    return records


def test_split_is_deterministic_for_same_seed():
    records = pool()
    first = build_split(records, name="dev", source="coverage", seed=42, clean_take=6)
    second = build_split(records, name="dev", source="coverage", seed=42, clean_take=6)
    assert first.record_ids == second.record_ids


def test_split_includes_every_conflict_code():
    records = pool(codes=("a_mismatch", "b_mismatch", "c_mismatch"))
    split = build_split(records, name="dev", source="coverage", seed=7, clean_take=4)
    strata = {entry.stratum for entry in split.entries}
    assert "conflict:a_mismatch" in strata
    assert "conflict:b_mismatch" in strata
    assert "conflict:c_mismatch" in strata


def test_clean_records_are_drawn_from_distinct_cells():
    records = pool(size=12)
    split = build_split(records, name="dev", source="coverage", seed=42, clean_take=6)
    clean_strata = [entry.stratum for entry in split.entries if entry.stratum.startswith("clean:")]
    assert len(clean_strata) == len(set(clean_strata))


def test_build_all_produces_disjoint_dev_and_test():
    payload = build_all(
        {"coverage": pool(size=12), "main": pool(size=20, prefix="M")},
        seed=42,
        clean_take={"dev": 6, "test": 8},
    )
    assert overlap(payload) == set()
    assert payload["splits"]["dev"]["count"] > 0
    assert payload["splits"]["test"]["count"] > 0


def test_fingerprint_changes_when_document_text_changes():
    record = make_record("X-01")
    before = fingerprint(record)
    record.documents[0].ocr_text = "tampered"
    assert fingerprint(record) != before


def test_verify_detects_tampering_and_missing_records():
    records = pool(size=8)
    main_records = pool(size=10, prefix="M")
    payload = build_all(
        {"coverage": records, "main": main_records},
        seed=1,
        clean_take={"dev": 4, "test": 4},
    )
    by_id = {record.record_id: record for record in records + main_records}
    assert verify(payload, by_id) == []

    victim = payload["splits"]["dev"]["records"][0]["record_id"]
    by_id[victim].documents[0].ocr_text = "changed after freeze"
    assert any(victim in problem for problem in verify(payload, by_id))

    del by_id[victim]
    assert any("缺失" in problem for problem in verify(payload, by_id))


def test_select_returns_the_listed_records():
    records = pool(size=8)
    main_records = pool(size=10, prefix="M")
    payload = build_all(
        {"coverage": records, "main": main_records},
        seed=3,
        clean_take={"dev": 4, "test": 4},
    )
    by_id = {record.record_id: record for record in records + main_records}
    chosen = select(payload, "dev", by_id)
    expected = {entry["record_id"] for entry in payload["splits"]["dev"]["records"]}
    assert set(chosen) == expected


def test_stratum_of_marks_conflicts_and_clean_cells():
    assert stratum_of(make_record("A", code="tax_rate_mismatch")) == "conflict:tax_rate_mismatch"
    assert (
        stratum_of(make_record("B", industry="retail", period="quarter", level=2))
        == "clean:retail:quarter:2"
    )


def test_missing_record_raises_on_select():
    payload = build_all(
        {"coverage": pool(size=4), "main": pool(size=4, prefix="M")},
        seed=1,
        clean_take={"dev": 2, "test": 2},
    )
    with pytest.raises(KeyError):
        select(payload, "dev", {})


@pytest.mark.parametrize(
    "ids, valid",
    [(["A", "B"], True), (["A", "V"], False), (["A", "B", "B"], False)],
)
def test_published_split_requires_exact_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: list[str], valid: bool
) -> None:
    pytest.importorskip("finbalance")
    from finrecon import evaluate

    manifest = [
        {"record_id": "A", "split": "test"},
        {"record_id": "B", "split": "test"},
        {"record_id": "V", "split": "validation"},
    ]
    (tmp_path / "split_manifest.jsonl").write_text(
        "\n".join(map(json.dumps, manifest)), encoding="utf-8"
    )
    records_path = tmp_path / "test" / "records.jsonl"
    records_path.parent.mkdir()
    records_path.touch()
    monkeypatch.setattr(evaluate, "DATASET_ROOT", tmp_path)
    monkeypatch.setattr(evaluate, "load_records", lambda path: [make_record(key) for key in ids])
    if valid:
        assert list(evaluate.load_dataset_split("test")) == ids
    else:
        with pytest.raises(ValueError, match="exactly match"):
            evaluate.load_dataset_split("test")
