"""Shared immutable records and validation boundaries."""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Probability = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
SHANGHAI = ZoneInfo("Asia/Shanghai")


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Naive time is forbidden; supply an explicit timezone")
    return value.astimezone(UTC)


def date_available(value: date) -> datetime:
    """Date-only publication is eligible from the following local midnight."""
    return datetime.combine(value + timedelta(days=1), datetime.min.time(), SHANGHAI).astimezone(
        UTC
    )


def stable_id(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]


class ReplayMode(StrEnum):
    PUBLIC = "public"
    SYSTEM = "system"


class VerificationStatus(StrEnum):
    UNRESOLVED = "unresolved"
    VERIFIED = "verified"
    REFUTED = "refuted"
    WITHDRAWN = "withdrawn"


class UseTier(StrEnum):
    ACCEPTED = "accepted"
    CANDIDATE = "candidate"
    HYPOTHETICAL = "hypothetical"
    EXCLUDED = "excluded"


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RawDocument(Record):
    id: str
    source_id: str
    source_record_id: str
    record_version: int = Field(ge=1)
    source_group_id: str
    asset_ids: tuple[str, ...]
    event_type: str
    content: str = Field(min_length=1)
    source_uri: str
    published_at: datetime
    available_at: datetime
    ingested_at: datetime
    time_precision: str = "second"
    content_hash: str

    @field_validator("published_at", "available_at", "ingested_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return utc(value)

    @model_validator(mode="after")
    def validate_provenance(self) -> RawDocument:
        expected = hashlib.sha256(self.content.encode("utf-8")).hexdigest()
        if expected != self.content_hash:
            raise ValueError("content_hash does not match immutable raw content")
        if self.available_at < self.published_at:
            raise ValueError("available_at cannot precede publication")
        return self


class Claim(Record):
    id: str
    raw_document_id: str
    asset_id: str
    predicate: str
    value: str
    unit: str
    period: str
    quote: str
    span_start: int = Field(ge=0)
    span_end: int = Field(gt=0)
    source_group_id: str
    available_at: datetime
    generated_at: datetime
    kind: str = "disclosed_fact"
    extraction_probability: Probability
    claim_probability: Probability | None = None
    calibrated: bool = False
    verification_status: VerificationStatus = VerificationStatus.UNRESOLVED
    applicable: bool = True
    major_conflict: bool = False
    resolved_at: datetime | None = None

    @field_validator("available_at", "generated_at", "resolved_at")
    @classmethod
    def aware(cls, value: datetime | None) -> datetime | None:
        return utc(value) if value is not None else None

    @model_validator(mode="after")
    def validate_claim(self) -> Claim:
        if self.kind not in {"disclosed_fact", "attributed_claim"}:
            raise ValueError("Inference and forecast must not be stored as Claim")
        if self.span_end <= self.span_start:
            raise ValueError("Invalid original-text span")
        if self.verification_status != VerificationStatus.UNRESOLVED and self.resolved_at is None:
            raise ValueError("Resolved verification requires a resolution time")
        return self

    def tier(self) -> UseTier:
        if not self.applicable or self.verification_status in {
            VerificationStatus.REFUTED,
            VerificationStatus.WITHDRAWN,
        }:
            return UseTier.EXCLUDED
        probability = self.claim_probability
        if probability is None or not self.calibrated or self.extraction_probability < 0.95:
            return UseTier.HYPOTHETICAL
        if probability >= 0.95 and not self.major_conflict:
            return UseTier.ACCEPTED
        if probability >= 0.60:
            return UseTier.CANDIDATE
        return UseTier.HYPOTHETICAL


class Snapshot(Record):
    asset_id: str
    data_cutoff: datetime
    decision_at: datetime
    replay_mode: ReplayMode
    documents: tuple[RawDocument, ...]
    dataset_version: str
    complete: bool = True
    issues: tuple[str, ...] = ()

    @field_validator("data_cutoff", "decision_at")
    @classmethod
    def aware(cls, value: datetime) -> datetime:
        return utc(value)

    @model_validator(mode="after")
    def times(self) -> Snapshot:
        if self.decision_at < self.data_cutoff:
            raise ValueError("Decision cannot precede data cutoff")
        return self


def require_finite(values: list[float]) -> None:
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Non-finite values are forbidden")
