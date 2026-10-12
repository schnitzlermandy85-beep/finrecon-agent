"""Point-in-time financial disclosure features, without inventing fact probabilities."""

from __future__ import annotations

import calendar
import math
import re
from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

import pandas as pd

from ashare_agent.domain import SHANGHAI, Claim, RawDocument, ReplayMode, VerificationStatus, utc
from ashare_agent.evidence import extract_claims, verification_as_of

from .features import validate_bars

DEFAULT_FUNDAMENTAL_PREDICATES = (
    "revenue",
    "net_profit",
    "net_profit_parent",
    "main_business_revenue",
)


def fundamental_feature_columns(
    predicates: tuple[str, ...] = DEFAULT_FUNDAMENTAL_PREDICATES,
) -> tuple[str, ...]:
    """Signed monetary magnitude and explicit missing flag for each distinct scope."""
    if (
        not predicates
        or len(set(predicates)) != len(predicates)
        or any(re.fullmatch(r"[a-z][a-z0-9_]*", value) is None for value in predicates)
    ):
        raise ValueError("Fundamental predicates must be unique snake_case identifiers")
    return tuple(
        column
        for predicate in predicates
        for column in (f"fundamental_{predicate}_log", f"fundamental_{predicate}_missing")
    )


def _report_end(period: str) -> date | None:
    try:
        return date.fromisoformat(period)
    except ValueError:
        pass
    match = re.fullmatch(
        r"(20\d{2})年(?:(?:第?([一二三四1234])季度)|(上半年|下半年)|(\d{1,2})月)?", period
    )
    if match is None:
        return None
    year = int(match.group(1))
    quarter, half, month_text = match.group(2), match.group(3), match.group(4)
    if quarter:
        month = ({"一": 1, "二": 2, "三": 3, "四": 4}.get(quarter) or int(quarter)) * 3
    elif half:
        month = 6 if half == "上半年" else 12
    elif month_text:
        month = int(month_text)
    else:
        month = 12
    if not 1 <= month <= 12:
        return None
    return date(year, month, calendar.monthrange(year, month)[1])


def _available_document(document: RawDocument, cutoff: datetime, mode: ReplayMode) -> bool:
    return document.available_at <= cutoff and (
        mode == ReplayMode.PUBLIC or document.ingested_at <= cutoff
    )


def attach_fundamentals(
    frame: pd.DataFrame,
    records: Sequence[RawDocument | Claim],
    *,
    predicates: tuple[str, ...] = DEFAULT_FUNDAMENTAL_PREDICATES,
    mode: ReplayMode = ReplayMode.PUBLIC,
    cutoff_hour: int = 18,
    scale_cny: float = 100000000.0,
) -> pd.DataFrame:
    """Attach latest already-disclosed financial fields at each session's local cutoff.

    Raw documents are selected by eligible source-record versions BEFORE extraction.
    Claims alone require the caller to provide their historical provenance/state.
    Features carry reported monetary values, not calibrated truth classifications.
    Missing values use zero plus a 1-valued mask only in this model feature view.
    """
    columns = fundamental_feature_columns(predicates)
    if isinstance(cutoff_hour, bool) or not 0 <= cutoff_hour <= 23:
        raise ValueError("cutoff_hour must be an integer in 0..23")
    if not isinstance(cutoff_hour, int) or not math.isfinite(scale_cny) or scale_cny <= 0:
        raise ValueError("Use a positive finite scale and an integer cutoff hour")
    bars = validate_bars(frame)
    if set(columns) & set(bars.columns):
        raise ValueError("Fundamental feature columns already exist; avoid silent overwrites")
    documents = [record for record in records if isinstance(record, RawDocument)]
    external_claims = [record for record in records if isinstance(record, Claim)]
    if len({document.id for document in documents}) != len(documents):
        raise ValueError("Duplicate raw fundamental document IDs")
    if len({claim.id for claim in external_claims}) != len(external_claims):
        raise ValueError("Duplicate fundamental claim IDs")
    extracted: dict[tuple[str, str], tuple[Claim, ...]] = {}
    provenance: list[dict[str, object]] = []
    values: dict[str, list[float]] = {column: [] for column in columns}
    for row in bars[["asset_id", "date"]].to_dict("records"):
        asset = str(row["asset_id"])
        session_date = pd.Timestamp(row["date"]).date()
        cutoff = utc(datetime.combine(session_date, time(cutoff_hour), SHANGHAI))
        latest_versions: dict[tuple[str, str], RawDocument] = {}
        for document in documents:
            if asset not in document.asset_ids or not _available_document(document, cutoff, mode):
                continue
            key = (document.source_id, document.source_record_id)
            previous = latest_versions.get(key)
            if previous is None or (document.available_at, document.record_version, document.id) > (
                previous.available_at,
                previous.record_version,
                previous.id,
            ):
                latest_versions[key] = document
        selected_ids = {document.id for document in latest_versions.values()}
        all_doc_ids = {document.id for document in documents}
        claims = [
            claim
            for claim in external_claims
            if claim.asset_id == asset
            and claim.available_at <= cutoff
            and (mode == ReplayMode.PUBLIC or claim.generated_at <= cutoff)
            and (claim.raw_document_id not in all_doc_ids or claim.raw_document_id in selected_ids)
        ]
        for document in latest_versions.values():
            cache_key = (document.id, asset)
            if cache_key not in extracted:
                # Deterministic rule re-extraction is a simulation, not a historical model run.
                extracted[cache_key] = extract_claims(
                    document,
                    generated_at=max(document.available_at, document.ingested_at),
                    asset_id=asset,
                )
            claims.extend(extracted[cache_key])
        eligible: dict[str, list[tuple[date, datetime, Claim, float]]] = {}
        for claim in claims:
            if (
                claim.predicate not in predicates
                or claim.unit != "CNY"
                or claim.kind != "disclosed_fact"
                or claim.extraction_probability < 0.95
                or not claim.applicable
                or verification_as_of(claim, cutoff=cutoff)
                in {VerificationStatus.REFUTED, VerificationStatus.WITHDRAWN}
            ):
                continue
            period_end = _report_end(claim.period)
            if period_end is None or period_end > session_date:
                continue
            try:
                amount = float(Decimal(claim.value))
            except (InvalidOperation, ValueError, OverflowError):
                continue
            if not math.isfinite(amount):
                continue
            eligible.setdefault(claim.predicate, []).append(
                (period_end, claim.available_at, claim, amount)
            )
        used: dict[str, str] = {}
        for predicate in predicates:
            candidates = eligible.get(predicate, [])
            candidates.sort(key=lambda item: (item[0], item[1], item[2].id))
            if candidates:
                period_end, available, claim, amount = candidates[-1]
                same_time = [
                    item for item in candidates if item[0] == period_end and item[1] == available
                ]
                if len({item[3] for item in same_time}) != 1:
                    candidates = []  # unresolved equal-time disclosures do not yield one fact.
            if candidates:
                transformed = math.copysign(math.log1p(abs(amount) / scale_cny), amount)
                values[f"fundamental_{predicate}_log"].append(transformed)
                values[f"fundamental_{predicate}_missing"].append(0.0)
                used[predicate] = claim.id
            else:
                values[f"fundamental_{predicate}_log"].append(0.0)
                values[f"fundamental_{predicate}_missing"].append(1.0)
        provenance.append(
            {
                "asset_id": asset,
                "date": session_date.isoformat(),
                "data_cutoff": cutoff.isoformat(),
                "claim_ids": used,
            }
        )
    for column, entries in values.items():
        bars[column] = entries
    bars.attrs["fundamental_contract"] = {
        "feature_version": "reported_cny_signed_log_pit_v1",
        "columns": list(columns),
        "mode": mode.value,
        "cutoff_hour_shanghai": cutoff_hour,
        "scale_cny": scale_cny,
        "missing_semantics": "0 feature value plus explicit 1 mask; no probability assigned",
        "provenance": provenance,
    }
    return bars
