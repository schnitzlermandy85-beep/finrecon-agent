"""Conservative, auditable extraction of explicitly disclosed Chinese amounts."""

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from ashare_agent.domain import Claim, RawDocument, stable_id, utc

_SENTENCE = re.compile(r"[^。！？\n]+[。！？]?")
_PERIOD = re.compile(r"20\d{2}年(?:上半年|下半年|第?[一二三四1234]季度|\d{1,2}月)?")
_FORECAST = re.compile(r"预计|预测|有望|可能|假如|如果|预期|估算|将会")
_UNSUPPORTED_CLAUSE = re.compile(r"否认|不实|虚假|不是|并非|未实现|假设|尚未|取消|终止")
_MONEY = re.compile(
    r"(?P<metric>营业收入|营收|归母净利润|净利润|营业成本|采购成本|订单金额|合同金额)"
    r"(?:合计|达到|为|约为|约|达|共计|实现|录得|增加至|下降至|至|[:：\s])*"
    r"(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>亿元|万元|元)"
)
_CHANGE = re.compile(
    r"(?P<metric>营业收入|营收|归母净利润|净利润|营业成本|采购成本|订单金额|合同金额)"
    r"(?:同比|较上年同期)(?P<direction>增长|增加|上升|下降|减少|降低)"
    r"(?P<amount>\d+(?:\.\d+)?)\s*[%％]"
)
_PREDICATES = {
    "营业收入": "revenue",
    "营收": "revenue",
    "归母净利润": "net_profit_parent",
    "净利润": "net_profit",
    "营业成本": "operating_cost",
    "采购成本": "procurement_cost",
    "订单金额": "order_value",
    "合同金额": "contract_value",
}
_MULTIPLIERS = {"亿元": Decimal("100000000"), "万元": Decimal("10000"), "元": Decimal(1)}

_BAOSTOCK_FIELDS = {
    "netProfit": ("net_profit", "CNY"),
    "MBRevenue": ("main_business_revenue", "CNY"),
    "YOYNI": ("net_profit_yoy", "ratio"),
    "YOYPNI": ("net_profit_parent_yoy", "ratio"),
}
_TUSHARE_FIELDS = {
    "revenue": ("revenue", "CNY"),
    "total_revenue": ("total_revenue", "CNY"),
    "oper_cost": ("operating_cost", "CNY"),
    "n_income": ("net_profit", "CNY"),
    "n_income_attr_p": ("net_profit_parent", "CNY"),
}
_JSON_SCHEMAS = {
    "baostock": ("statDate", _BAOSTOCK_FIELDS),
    "baostock_profit": ("statDate", _BAOSTOCK_FIELDS),
    "baostock_growth": ("statDate", _BAOSTOCK_FIELDS),
    "tushare": ("end_date", _TUSHARE_FIELDS),
    "tushare_income": ("end_date", _TUSHARE_FIELDS),
}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON keys make financial provenance ambiguous")
        result[key] = value
    return result


def _json_fields(text: str) -> dict[str, tuple[object, int, int]]:
    """Scan top-level key:value spans after strict JSON validation; never evaluate text."""
    decoder = json.JSONDecoder(
        parse_float=Decimal, parse_int=Decimal, object_pairs_hook=_unique_object
    )
    payload: object = decoder.decode(text)
    if not isinstance(payload, dict):
        raise ValueError("Financial JSON must be one object, not a nested array")
    pos = text.index("{") + 1
    fields: dict[str, tuple[object, int, int]] = {}
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if text[pos] == "}":
            break
        start = pos
        key, pos = decoder.raw_decode(text, pos)
        if not isinstance(key, str):
            raise ValueError("Financial JSON requires string field names")
        while text[pos].isspace():
            pos += 1
        if text[pos] != ":":
            raise ValueError("Financial JSON key/value separator is missing")
        pos += 1
        while text[pos].isspace():
            pos += 1
        value, pos = decoder.raw_decode(text, pos)
        fields[key] = (value, start, pos)
        while text[pos].isspace():
            pos += 1
        if text[pos] == "}":
            break
        if text[pos] != ",":
            raise ValueError("Financial JSON field separator is missing")
        pos += 1
    return fields


def _financial_json_claims(
    document: RawDocument,
    *,
    generated_at: datetime,
    asset_id: str,
) -> tuple[Claim, ...]:
    schema = _JSON_SCHEMAS.get(document.source_id)
    if schema is None or document.event_type != "financial_report":
        return ()
    fields = _json_fields(document.content)
    period_key, mapping = schema
    period_field = fields.get(period_key)
    if period_field is None or not isinstance(period_field[0], str):
        raise ValueError("Financial JSON requires an explicit string reporting-end date")
    raw_period = period_field[0]
    date_format = "%Y-%m-%d" if "-" in raw_period else "%Y%m%d"
    try:
        period = datetime.strptime(raw_period, date_format).date().isoformat()
    except ValueError as error:
        raise ValueError("Invalid reporting-end date in financial JSON") from error
    result: list[Claim] = []
    for field, (predicate, unit) in mapping.items():
        item = fields.get(field)
        if item is None:
            continue
        raw_value, start, end = item
        if not isinstance(raw_value, (str, Decimal)) or raw_value == "":
            continue  # null, booleans, objects, and free text are not numeric disclosures.
        try:
            amount = Decimal(raw_value)
        except InvalidOperation:
            continue
        if not amount.is_finite():
            continue
        value = format(amount.normalize(), "f")
        claim = Claim(
            id=stable_id(document.id, asset_id, field, period, value, str(start)),
            raw_document_id=document.id,
            asset_id=asset_id,
            predicate=predicate,
            value=value,
            unit=unit,
            period=period,
            quote=document.content[start:end],
            span_start=start,
            span_end=end,
            source_group_id=document.source_group_id,
            available_at=document.available_at,
            generated_at=generated_at,
            extraction_probability=0.99,
            claim_probability=None,
            calibrated=False,
        )
        validate_claim_span(claim, document)
        result.append(claim)
    return tuple(result)


def validate_claim_span(claim: Claim, document: RawDocument) -> None:
    """Fail closed if any provenance or exact original-text offset is inconsistent."""
    if claim.raw_document_id != document.id:
        raise ValueError("Claim references another raw document")
    if claim.span_end > len(document.content):
        raise ValueError("Claim span exceeds the immutable document")
    if document.content[claim.span_start : claim.span_end] != claim.quote:
        raise ValueError("Claim quote does not match its original-text span")
    if claim.asset_id not in document.asset_ids:
        raise ValueError("Claim asset is not declared by the document")
    if claim.source_group_id != document.source_group_id:
        raise ValueError("Claim must retain the document's source group")
    if claim.available_at != document.available_at:
        raise ValueError("Claim availability must retain document availability")


def extract_claims(
    document: RawDocument,
    *,
    generated_at: datetime,
    asset_id: str | None = None,
) -> tuple[Claim, ...]:
    """Extract explicit money/YoY disclosures; skip forward-looking sentences.

    Extraction confidence is a rule-quality estimate, never a truth probability.
    A period must appear in the same sentence, or be the unique period in the document.
    """
    generated_at = utc(generated_at)
    if generated_at < document.available_at:
        raise ValueError("Extraction cannot occur before document availability")
    if asset_id is None:
        if len(document.asset_ids) != 1:
            raise ValueError("Ambiguous document: specify one declared asset_id")
        asset_id = document.asset_ids[0]
    if asset_id not in document.asset_ids:
        raise ValueError("Requested asset is not declared by the document")
    if document.content.lstrip().startswith(("{", "[")):
        return _financial_json_claims(document, generated_at=generated_at, asset_id=asset_id)
    periods = set(_PERIOD.findall(document.content))
    fallback_period = next(iter(periods)) if len(periods) == 1 else None
    result: list[Claim] = []
    for sentence in _SENTENCE.finditer(document.content):
        quote = sentence.group()
        if _FORECAST.search(quote) or _UNSUPPORTED_CLAUSE.search(quote):
            continue
        local_periods = _PERIOD.findall(quote)
        if len(set(local_periods)) > 1:
            continue  # A comparison with ambiguous periods requires manual extraction.
        period = local_periods[0] if local_periods else fallback_period
        if period is None:
            continue
        for pattern, suffix in ((_MONEY, ""), (_CHANGE, "_yoy")):
            for match in pattern.finditer(quote):
                amount = Decimal(match.group("amount"))
                if suffix:
                    direction = match.group("direction")
                    if direction in {"下降", "减少", "降低"}:
                        amount = -amount
                    value = format((amount / 100).normalize(), "f")
                    unit = "ratio"
                else:
                    value = format((amount * _MULTIPLIERS[match.group("unit")]).normalize(), "f")
                    unit = "CNY"
                predicate = _PREDICATES[match.group("metric")] + suffix
                start, end = sentence.span()
                claim = Claim(
                    id=stable_id(document.id, asset_id, predicate, period, value, str(start)),
                    raw_document_id=document.id,
                    asset_id=asset_id,
                    predicate=predicate,
                    value=value,
                    unit=unit,
                    period=period,
                    quote=quote,
                    span_start=start,
                    span_end=end,
                    source_group_id=document.source_group_id,
                    available_at=document.available_at,
                    generated_at=generated_at,
                    extraction_probability=0.97,
                    claim_probability=None,
                    calibrated=False,
                    kind="attributed_claim" if "据" in quote else "disclosed_fact",
                )
                validate_claim_span(claim, document)
                result.append(claim)
    return tuple(result)
