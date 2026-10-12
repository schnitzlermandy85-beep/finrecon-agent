"""Optional real providers. Network or schema failures remain explicit failures."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TypeVar, cast

import httpx

from ashare_agent.domain import SHANGHAI, RawDocument, date_available, stable_id, utc

from .bars import MarketBar, asset_id, frame_records, parse_date, shares
from .store import make_raw_document

T = TypeVar("T")


class SourceFailure(RuntimeError):
    def __init__(self, source: str, kind: str, detail: str, attempts: int = 1) -> None:
        self.source = source
        self.kind = kind
        self.attempts = attempts
        super().__init__(f"{source} [{kind}; attempts={attempts}]: {detail}")


def _optional(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise SourceFailure(
            module, "missing_dependency", f"Install the {module} optional extra"
        ) from exc


def _bounded_call(source: str, action: Callable[[], T], attempts: int) -> T:
    if not 1 <= attempts <= 5:
        raise ValueError("attempts must be between 1 and 5")
    for number in range(1, attempts + 1):
        try:
            return action()
        except (OSError, TimeoutError, httpx.TransportError) as exc:
            if number == attempts:
                raise SourceFailure(source, "network", type(exc).__name__, number) from exc
            time.sleep(min(0.1 * 2 ** (number - 1), 0.8))
    raise AssertionError("unreachable retry boundary")


def _midnight(day: date) -> datetime:
    # This marks a date-only field, never an asserted exact release instant.
    return datetime.combine(day, datetime.min.time(), SHANGHAI).astimezone(UTC)


def _documents(
    rows: list[dict[str, Any]],
    *,
    source: str,
    source_uri: str,
    security: str,
    ingested_at: datetime,
    period_key: str,
    release_key: str,
    fallback_release_key: str | None = None,
) -> tuple[RawDocument, ...]:
    output: list[RawDocument] = []
    for row in rows:
        release = row.get(release_key)
        if not release and fallback_release_key is not None:
            release = row.get(fallback_release_key)
        if not release:
            raise SourceFailure(source, "missing_publication_date", "Financial release has no date")
        published = parse_date(release)
        period = str(row[period_key])
        report_type = str(row.get("report_type", "quarterly"))
        logical_key = f"{security}:{period}:{report_type}"
        # Provider release dates order known releases; changed same-day payloads are a conflict,
        # never silently treated as a known historical correction.
        version = int(published.strftime("%Y%m%d"))
        content = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        output.append(
            make_raw_document(
                source_id=source,
                source_record_id=logical_key,
                record_version=version,
                source_group_id=f"issuer:{security}:{period}",
                asset_ids=(security,),
                event_type="financial_report",
                content=content,
                source_uri=source_uri,
                published_at=_midnight(published),
                available_at=date_available(published),
                ingested_at=ingested_at,
                time_precision="date",
            )
        )
    return tuple(output)


class AKShareProvider:
    def __init__(self, client: Any = None, *, attempts: int = 2, timeout: float = 15.0) -> None:
        if not 1 <= attempts <= 5 or timeout <= 0:
            raise ValueError("Invalid request limits")
        self.client = client
        self.attempts = attempts
        self.timeout = timeout

    def _client(self) -> Any:
        if self.client is None:
            self.client = _optional("akshare")
        return self.client

    def market_bars(
        self,
        security: str,
        start_date: date,
        end_date: date,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[MarketBar, ...]:
        normalized = asset_id(security)
        captured = utc(ingested_at or datetime.now(UTC))
        frame = _bounded_call(
            "akshare",
            lambda: self._client().stock_zh_a_hist(
                symbol=normalized[3:],
                period="daily",
                start_date=start_date.strftime("%Y%m%d"),
                end_date=end_date.strftime("%Y%m%d"),
                adjust="",
                timeout=self.timeout,
            ),
            self.attempts,
        )
        try:
            result = tuple(
                MarketBar(
                    asset_id=asset_id(str(row.get("股票代码", normalized))),
                    date=parse_date(row["日期"]),
                    open=row["开盘"],
                    high=row["最高"],
                    low=row["最低"],
                    close=row["收盘"],
                    volume=shares(row["成交量"], 100),
                    amount=row["成交额"],
                    suspended=float(row["成交量"]) == 0,
                    source_id="akshare",
                    ingested_at=captured,
                )
                for row in frame_records(frame)
            )
            return _validate_bar_batch(result, normalized, start_date, end_date)
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("akshare", "invalid_data", str(exc)) from exc

    def notices(
        self,
        publication_date: date,
        *,
        category: str = "全部",
        ingested_at: datetime | None = None,
    ) -> tuple[RawDocument, ...]:
        captured = utc(ingested_at or datetime.now(UTC))
        frame = _bounded_call(
            "akshare",
            lambda: self._client().stock_notice_report(
                symbol=category,
                date=publication_date.strftime("%Y%m%d"),
            ),
            self.attempts,
        )
        output: list[RawDocument] = []
        try:
            for row in frame_records(frame):
                try:
                    security = asset_id(str(row["代码"]))
                except ValueError:
                    # The feed also contains bonds and unsupported exchanges.
                    continue
                published = parse_date(row["公告日期"])
                uri = str(row["网址"])
                if not uri.startswith(("https://", "http://")):
                    raise ValueError("Announcement URI must be an HTTP(S) source")
                identity = stable_id(uri, security)
                output.append(
                    make_raw_document(
                        source_id="akshare_notices",
                        source_record_id=identity,
                        record_version=1,
                        source_group_id=f"issuer:{security}:{identity}",
                        asset_ids=(security,),
                        event_type="announcement_metadata",
                        content=json.dumps(row, ensure_ascii=False, sort_keys=True, default=str),
                        source_uri=uri,
                        published_at=_midnight(published),
                        available_at=date_available(published),
                        ingested_at=captured,
                        time_precision="date",
                    )
                )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("akshare_notices", "invalid_data", str(exc)) from exc
        return tuple(output)


def _validate_bar_batch(
    bars: tuple[MarketBar, ...],
    security: str,
    start: date,
    end: date,
) -> tuple[MarketBar, ...]:
    if start > end:
        raise ValueError("start_date cannot be after end_date")
    if any(bar.asset_id != security or not start <= bar.date <= end for bar in bars):
        raise ValueError("Provider returned bars outside the requested asset/date range")
    if len({bar.date for bar in bars}) != len(bars):
        raise ValueError("Provider returned duplicate daily bars")
    return tuple(sorted(bars, key=lambda bar: bar.date))


class BaoStockProvider:
    def __init__(self, client: Any = None, *, attempts: int = 2, timeout: float = 20.0) -> None:
        if not 1 <= attempts <= 5 or timeout <= 0:
            raise ValueError("Invalid request limits")
        self.client = client
        self.attempts = attempts
        self.timeout = timeout

    def _client(self) -> Any:
        if self.client is None:
            self.client = _optional("baostock")
        return self.client

    @staticmethod
    def _rows(result: Any) -> list[dict[str, Any]]:
        if str(result.error_code) != "0":
            raise SourceFailure("baostock", "provider_error", f"code={result.error_code}")
        output: list[dict[str, Any]] = []
        while result.next():
            if str(result.error_code) != "0":
                raise SourceFailure("baostock", "provider_error", f"code={result.error_code}")
            output.append(dict(zip(result.fields, result.get_row_data(), strict=True)))
        if str(result.error_code) != "0":
            raise SourceFailure("baostock", "provider_error", f"code={result.error_code}")
        return output

    def _query(
        self,
        operation: str,
        parameters: dict[str, Any],
        positional: tuple[object, ...] = (),
    ) -> list[dict[str, Any]]:
        if operation not in {"query_history_k_data_plus", "query_profit_data"}:
            raise ValueError("Unsupported BaoStock operation")

        def execute() -> list[dict[str, Any]]:
            if self.client is None:
                return self._subprocess_query(operation, parameters, positional)
            client = self._client()
            login = client.login()
            if str(login.error_code) != "0":
                raise SourceFailure("baostock", "login", f"code={login.error_code}")
            try:
                return self._rows(getattr(client, operation)(*positional, **parameters))
            finally:
                client.logout()

        return _bounded_call("baostock", execute, self.attempts)

    def _subprocess_query(
        self,
        operation: str,
        parameters: dict[str, Any],
        positional: tuple[object, ...],
    ) -> list[dict[str, Any]]:
        """A hung SDK socket is terminated, instead of surviving an API timeout in a thread."""
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        source_root = str(Path(__file__).resolve().parents[2])
        environment["PYTHONPATH"] = source_root + os.pathsep + environment.get("PYTHONPATH", "")
        request = json.dumps(
            {"operation": operation, "parameters": parameters, "positional": positional},
            ensure_ascii=False,
        )
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "ashare_agent.data.baostock_worker", request],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout,
                env=environment,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("BaoStock worker exceeded its process deadline") from exc
        if completed.returncode != 0:
            raise SourceFailure("baostock", "worker_failure", f"exit={completed.returncode}")
        try:
            payload = cast(dict[str, Any], json.loads(completed.stdout))
            if payload.get("ok") is not True:
                raise SourceFailure(
                    "baostock",
                    str(payload.get("kind", "worker_failure")),
                    str(payload.get("detail", "Provider worker failed")),
                )
            return cast(list[dict[str, Any]], payload["rows"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("baostock", "invalid_response", type(exc).__name__) from exc

    def market_bars(
        self,
        security: str,
        start_date: date,
        end_date: date,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[MarketBar, ...]:
        normalized = asset_id(security)
        captured = utc(ingested_at or datetime.now(UTC))
        fields = "date,code,open,high,low,close,preclose,volume,amount,tradestatus,isST"
        rows = self._query(
            "query_history_k_data_plus",
            {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "frequency": "d",
                "adjustflag": "3",
            },
            (normalized.lower(), fields),
        )
        try:
            bars = tuple(
                MarketBar(
                    asset_id=asset_id(str(row["code"])),
                    date=parse_date(row["date"]),
                    open=row["open"],
                    high=row["high"],
                    low=row["low"],
                    close=row["close"],
                    volume=shares(row["volume"] or "0"),
                    amount=float(row["amount"] or "0"),
                    suspended=str(row["tradestatus"]) == "0",
                    is_st=str(row["isST"]) == "1",
                    previous_close=row["preclose"] or None,
                    source_id="baostock",
                    ingested_at=captured,
                )
                for row in rows
            )
            return _validate_bar_batch(bars, normalized, start_date, end_date)
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("baostock", "invalid_data", str(exc)) from exc

    def profit_documents(
        self,
        security: str,
        year: int,
        quarter: int,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[RawDocument, ...]:
        if year < 1900 or quarter not in {1, 2, 3, 4}:
            raise ValueError("Invalid reporting year/quarter")
        normalized = asset_id(security)
        captured = utc(ingested_at or datetime.now(UTC))
        rows = self._query(
            "query_profit_data",
            {
                "code": normalized.lower(),
                "year": year,
                "quarter": quarter,
            },
        )
        try:
            return _documents(
                rows,
                source="baostock_profit",
                source_uri="https://www.baostock.com/",
                security=normalized,
                ingested_at=captured,
                period_key="statDate",
                release_key="pubDate",
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("baostock_profit", "invalid_data", str(exc)) from exc


class TushareProvider:
    """Use the documented HTTP protocol; token never enters raw payloads or failure text."""

    def __init__(
        self,
        client: Any = None,
        *,
        token: str | None = None,
        attempts: int = 2,
        timeout: float = 15.0,
    ) -> None:
        if not 1 <= attempts <= 5 or timeout <= 0:
            raise ValueError("Invalid request limits")
        self.token = token or os.getenv("TUSHARE_TOKEN")
        self.client = client
        self.attempts = attempts
        self.timeout = timeout

    def _request(self, api_name: str, params: dict[str, str], fields: str) -> list[dict[str, Any]]:
        if not self.token:
            raise SourceFailure("tushare", "missing_credentials", "Set TUSHARE_TOKEN")
        owned = self.client is None
        client = self.client or httpx.Client(timeout=self.timeout)
        try:
            response = _bounded_call(
                "tushare",
                lambda: client.post(
                    "https://api.tushare.pro",
                    json={
                        "api_name": api_name,
                        "token": self.token,
                        "params": params,
                        "fields": fields,
                    },
                    timeout=self.timeout,
                ),
                self.attempts,
            )
            response.raise_for_status()
            body = cast(dict[str, Any], response.json())
            if body.get("code") != 0:
                raise SourceFailure("tushare", "provider_error", f"code={body.get('code')}")
            data = cast(dict[str, Any], body["data"])
            names = cast(list[str], data["fields"])
            rows = cast(list[list[Any]], data["items"])
            if len(names) != len(set(names)):
                raise ValueError("Duplicate provider columns")
            return [dict(zip(names, row, strict=True)) for row in rows]
        except httpx.HTTPStatusError as exc:
            raise SourceFailure("tushare", "http_status", str(exc.response.status_code)) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("tushare", "invalid_response", type(exc).__name__) from exc
        finally:
            if owned:
                client.close()

    def market_bars(
        self,
        security: str,
        start_date: date,
        end_date: date,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[MarketBar, ...]:
        normalized = asset_id(security)
        captured = utc(ingested_at or datetime.now(UTC))
        rows = self._request(
            "daily",
            {
                "ts_code": f"{normalized[3:]}.{normalized[:2]}",
                "start_date": start_date.strftime("%Y%m%d"),
                "end_date": end_date.strftime("%Y%m%d"),
            },
            "ts_code,trade_date,open,high,low,close,pre_close,vol,amount",
        )
        try:
            bars = tuple(
                MarketBar(
                    asset_id=asset_id(str(row["ts_code"])),
                    date=parse_date(row["trade_date"]),
                    open=row["open"],
                    high=row["high"],
                    low=row["low"],
                    close=row["close"],
                    volume=shares(row["vol"], 100),
                    amount=float(row["amount"]) * 1000,
                    previous_close=row["pre_close"],
                    source_id="tushare",
                    ingested_at=captured,
                )
                for row in rows
            )
            return _validate_bar_batch(bars, normalized, start_date, end_date)
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("tushare", "invalid_data", str(exc)) from exc

    def income_documents(
        self,
        security: str,
        start_date: date,
        end_date: date,
        *,
        ingested_at: datetime | None = None,
    ) -> tuple[RawDocument, ...]:
        normalized = asset_id(security)
        captured = utc(ingested_at or datetime.now(UTC))
        rows = self._request(
            "income",
            {
                "ts_code": f"{normalized[3:]}.{normalized[:2]}",
                "start_date": start_date.strftime("%Y%m%d"),
                "end_date": end_date.strftime("%Y%m%d"),
            },
            "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,"
            "total_revenue,revenue,oper_cost,n_income",
        )
        # f_ann_date is the actual publication date. Missing it may use an explicit ann_date,
        # never the financial reporting period or a guessed 45/90-day lag.
        try:
            return _documents(
                rows,
                source="tushare_income",
                source_uri="https://tushare.pro/",
                security=normalized,
                ingested_at=captured,
                period_key="end_date",
                release_key="f_ann_date",
                fallback_release_key="ann_date",
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceFailure("tushare_income", "invalid_data", str(exc)) from exc
