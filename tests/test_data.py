from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ashare_agent.data import (
    AKShareProvider,
    BaoStockProvider,
    RawStore,
    SourceFailure,
    TushareProvider,
    VersionConflict,
    load_market_csv,
    make_raw_document,
)
from ashare_agent.domain import RawDocument, ReplayMode

T0 = datetime(2024, 1, 2, 10, tzinfo=UTC)


def document(
    version: int = 1,
    *,
    available: datetime = T0,
    ingested: datetime = T0,
    content: str = "原文数据",
    record: str = "report",
) -> RawDocument:
    return make_raw_document(
        source_id="issuer",
        source_record_id=record,
        record_version=version,
        source_group_id="original",
        asset_ids=("SH.600000",),
        event_type="financial_report",
        content=content,
        source_uri="https://example.org/report",
        published_at=T0,
        available_at=available,
        ingested_at=ingested,
    )


def test_future_and_corrected_versions_are_not_visible_early() -> None:
    store = RawStore()
    store.append_many(
        [
            document(),
            document(
                2,
                available=T0 + timedelta(days=2),
                ingested=T0 + timedelta(days=2),
                content="更正数据",
            ),
            document(record="future", available=T0 + timedelta(days=10)),
        ],
        "fixture",
    )
    early = store.load_snapshot("SH.600000", T0 + timedelta(days=1), "public", "fixture")
    assert len(early.documents) == 1
    assert early.documents[0].record_version == 1
    later = store.load_snapshot("SH.600000", T0 + timedelta(days=3), "public", "fixture")
    assert len(later.documents) == 1
    assert later.documents[0].content == "更正数据"
    assert store.load_snapshot("SH.600000", T0, "public", "other").documents == ()


def test_system_replay_checks_ingestion_before_selecting_latest() -> None:
    store = RawStore()
    store.append(document())
    store.append(
        document(
            2,
            available=T0 + timedelta(hours=1),
            ingested=T0 + timedelta(days=4),
            content="晚采集的更正",
        )
    )
    cutoff = T0 + timedelta(days=2)
    public = store.load_snapshot("SH.600000", cutoff, ReplayMode.PUBLIC, "default")
    system = store.load_snapshot("SH.600000", cutoff, ReplayMode.SYSTEM, "default")
    assert public.documents[0].record_version == 2
    assert system.documents[0].record_version == 1


def test_idempotence_preserves_first_ingestion_and_blocks_overwrite() -> None:
    store = RawStore()
    original = document()
    store.append(original)
    repeated = document(ingested=T0 + timedelta(days=3))
    assert store.append(repeated).ingested_at == T0
    assert len(store.all_documents()) == 1
    with pytest.raises(VersionConflict):
        store.append(document(content="被修改的旧版"))
    colliding = document(record="other").model_dump()
    colliding["id"] = original.id
    with pytest.raises(VersionConflict, match="ID"):
        store.append(RawDocument.model_validate(colliding))
    for statement in ("UPDATE raw_documents SET id = 'changed'", "DELETE FROM raw_documents"):
        with pytest.raises(DBAPIError):
            with store.engine.begin() as connection:
                connection.execute(text(statement))


def test_jsonl_roundtrip_and_import_validation_are_atomic(tmp_path: Path) -> None:
    original, restored = RawStore(), RawStore()
    original.append_many([document(), document(record="second")], "dataset-1")
    path = tmp_path / "raw.jsonl"
    assert original.export_jsonl(path, "dataset-1") == 2
    assert restored.import_jsonl(path, "dataset-1") == 2
    assert restored.all_documents("dataset-1") == original.all_documents("dataset-1")
    path.write_text(document(record="third").model_dump_json() + "\n{broken}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        restored.import_jsonl(path, "dataset-1")
    assert len(restored.all_documents("dataset-1")) == 2


def test_timezone_hash_and_decision_boundaries() -> None:
    with pytest.raises(ValueError, match="Naive"):
        document(ingested=datetime(2024, 1, 2))
    original = document()
    assert original.content_hash == hashlib.sha256(original.content.encode()).hexdigest()
    raw = original.model_dump()
    raw["content"] = "different"
    with pytest.raises(ValueError, match="hash"):
        RawDocument.model_validate(raw)
    with pytest.raises(ValueError, match="precede"):
        RawStore().load_snapshot("SH.600000", T0, "public", "v1", T0 - timedelta(seconds=1))


class FakeAKShare:
    def __init__(self) -> None:
        self.arguments: dict[str, Any] = {}

    def stock_zh_a_hist(self, **kwargs: Any) -> pd.DataFrame:
        self.arguments = kwargs
        return pd.DataFrame(
            [
                {
                    "日期": "2024-01-02",
                    "开盘": 10,
                    "收盘": 10.1,
                    "最高": 10.2,
                    "最低": 9.8,
                    "成交量": 123,
                    "成交额": 123000,
                    "换手率": 0.42,
                }
            ]
        )

    def stock_notice_report(self, **kwargs: Any) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "代码": "600000",
                    "名称": "示例",
                    "公告标题": "年报公告",
                    "公告类型": "财务报告",
                    "公告日期": "2024-01-02",
                    "网址": "https://example.org/notice/1",
                }
            ]
        )


def test_akshare_uses_raw_execution_prices_and_share_units() -> None:
    client = FakeAKShare()
    bars = AKShareProvider(client).market_bars(
        "600000", date(2024, 1, 1), date(2024, 1, 3), ingested_at=T0
    )
    assert bars[0].volume == 12300
    assert bars[0].amount == 123000
    assert client.arguments["adjust"] == ""
    assert bars[0].available_at is None
    assert bars[0].limit_up is None


def test_date_only_notices_are_conservatively_eligible_and_metadata_only() -> None:
    documents = AKShareProvider(FakeAKShare()).notices(date(2024, 1, 2), ingested_at=T0)
    doc = documents[0]
    assert doc.event_type == "announcement_metadata"
    assert doc.time_precision == "date"
    assert doc.available_at == datetime(2024, 1, 2, 16, tzinfo=UTC)
    assert doc.content_hash == hashlib.sha256(doc.content.encode()).hexdigest()


class BrokenAKShare:
    def stock_zh_a_hist(self, **kwargs: Any) -> pd.DataFrame:
        raise OSError("external service unavailable")


def test_provider_network_failure_remains_explicit() -> None:
    with pytest.raises(SourceFailure) as failure:
        AKShareProvider(BrokenAKShare(), attempts=2).market_bars(
            "600000",
            date(2024, 1, 1),
            date(2024, 1, 3),
        )
    assert failure.value.source == "akshare"
    assert failure.value.attempts == 2
    assert failure.value.kind == "network"


def test_baostock_real_sdk_worker_has_a_hard_process_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[float] = []

    def timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(float(kwargs["timeout"]))
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(SourceFailure) as failure:
        BaoStockProvider(attempts=2, timeout=0.5).market_bars(
            "600000",
            date(2024, 1, 1),
            date(2024, 1, 3),
        )
    assert calls == [0.5, 0.5]
    assert failure.value.attempts == 2


class FakeBaoResult:
    def __init__(self, fields: list[str], rows: list[list[str]], error_code: str = "0") -> None:
        self.fields = fields
        self.rows = rows
        self.error_code = error_code
        self.position = -1

    def next(self) -> bool:
        self.position += 1
        return self.position < len(self.rows)

    def get_row_data(self) -> list[str]:
        return self.rows[self.position]


class FakeBaoStock:
    def login(self) -> FakeBaoResult:
        return FakeBaoResult([], [])

    def logout(self) -> None:
        pass

    def query_history_k_data_plus(self, code: str, fields: str, **kwargs: Any) -> FakeBaoResult:
        assert kwargs["adjustflag"] == "3"
        assert code == "sh.600000"
        return FakeBaoResult(
            fields.split(","),
            [
                [
                    "2024-01-02",
                    code,
                    "10",
                    "10.2",
                    "9.8",
                    "10.1",
                    "9.9",
                    "1200",
                    "12000",
                    "1",
                    "0",
                ]
            ],
        )

    def query_profit_data(self, **kwargs: Any) -> FakeBaoResult:
        return FakeBaoResult(
            ["code", "pubDate", "statDate", "roeAvg"],
            [["sh.600000", "2024-01-02", "2023-09-30", "0.0746"]],
        )


def test_baostock_units_and_financial_time_are_distinct() -> None:
    provider = BaoStockProvider(FakeBaoStock())
    bars = provider.market_bars("SH.600000", date(2024, 1, 1), date(2024, 1, 3), ingested_at=T0)
    assert bars[0].volume == 1200
    assert bars[0].previous_close == 9.9
    assert not bars[0].is_st
    raw = provider.profit_documents("600000", 2023, 3, ingested_at=T0)[0]
    assert raw.available_at == datetime(2024, 1, 2, 16, tzinfo=UTC)
    assert raw.record_version == 20240102


def test_tushare_http_units_and_error_without_credentials_leak() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "fields": [
                        "ts_code",
                        "trade_date",
                        "open",
                        "high",
                        "low",
                        "close",
                        "pre_close",
                        "vol",
                        "amount",
                    ],
                    "items": [["600000.SH", "20240102", 10, 10.2, 9.8, 10.1, 9.9, 123, 123.456]],
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        bar = TushareProvider(client, token="secret-test-token").market_bars(
            "600000",
            date(2024, 1, 1),
            date(2024, 1, 3),
            ingested_at=T0,
        )[0]
    assert bar.volume == 12300
    assert bar.amount == 123456
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"code": -2001, "msg": "bad secret-test-token"}
            ),
        )
    ) as client:
        with pytest.raises(SourceFailure) as failure:
            TushareProvider(client, token="secret-test-token").market_bars(
                "600000",
                date(2024, 1, 1),
                date(2024, 1, 3),
            )
        assert "secret-test-token" not in str(failure.value)
        assert failure.value.kind == "provider_error"


def test_tushare_income_keeps_source_fields_and_requires_a_publication_date() -> None:
    fields = [
        "ts_code",
        "ann_date",
        "f_ann_date",
        "end_date",
        "report_type",
        "total_revenue",
        "revenue",
        "oper_cost",
        "n_income",
    ]
    values: list[Any] = ["600000.SH", "20240102", None, "20230930", "1", 100, 90, 60, 20]

    def handle(request: httpx.Request) -> httpx.Response:
        supplied = json.loads(request.content)
        assert "revenue" in supplied["fields"]
        assert "oper_cost" in supplied["fields"]
        return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": [values]}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = TushareProvider(client, token="test")
        raw = provider.income_documents(
            "600000",
            date(2024, 1, 1),
            date(2024, 1, 3),
            ingested_at=T0,
        )[0]
        assert json.loads(raw.content) == dict(zip(fields, values, strict=True))
        assert raw.available_at == datetime(2024, 1, 2, 16, tzinfo=UTC)
        values[1] = None
        with pytest.raises(SourceFailure, match="missing_publication_date"):
            provider.income_documents("600000", date(2024, 1, 1), date(2024, 1, 3))


def test_csv_validation_rejects_bad_prices_duplicate_rows_and_naive_times(tmp_path: Path) -> None:
    path = tmp_path / "bars.csv"
    header = "asset_id,date,open,high,low,close,volume,amount,suspended,available_at\n"
    row = "SH.600000,2024-01-02,10,10.2,9.8,10.1,1200,12000,false,2024-01-02T10:00:00Z\n"
    path.write_text(header + row, encoding="utf-8")
    assert load_market_csv(path)[0].volume == 1200
    path.write_text(header + row + row, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_market_csv(path)
    path.write_text(header + row.replace("10.2", "9.9"), encoding="utf-8")
    with pytest.raises(ValueError, match="OHLC"):
        load_market_csv(path)
    path.write_text(header + row.replace("10:00:00Z", "10:00:00"), encoding="utf-8")
    with pytest.raises(ValueError, match="Naive"):
        load_market_csv(path)
