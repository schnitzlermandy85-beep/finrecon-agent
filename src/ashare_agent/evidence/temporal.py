"""Applicability/freshness are separate from truth and verification state."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from ashare_agent.domain import Claim, ReplayMode, VerificationStatus, utc


@dataclass(frozen=True)
class TemporalWeight:
    weight: float | None
    branch: str
    age_days: float | None


def temporal_weight(
    available_at: datetime | None,
    *,
    as_of: datetime,
    half_life_days: float,
    applicable: bool = True,
) -> TemporalWeight:
    if not math.isfinite(half_life_days) or half_life_days <= 0:
        raise ValueError("Half-life must be finite and strictly positive")
    as_of = utc(as_of)
    if not applicable:
        return TemporalWeight(0.0, "out_of_scope", None)
    if available_at is None:
        return TemporalWeight(None, "unknown_time", None)
    available_at = utc(available_at)
    if available_at > as_of:
        return TemporalWeight(0.0, "future", None)
    age = (as_of - available_at).total_seconds() / 86400
    return TemporalWeight(math.exp2(-age / half_life_days), "active", age)


def claim_visible(
    claim: Claim,
    *,
    cutoff: datetime,
    mode: ReplayMode = ReplayMode.PUBLIC,
    decision_at: datetime | None = None,
) -> bool:
    cutoff = utc(cutoff)
    decision = utc(decision_at) if decision_at is not None else cutoff
    if decision < cutoff:
        raise ValueError("Decision time cannot precede data cutoff")
    return claim.available_at <= cutoff and (
        mode == ReplayMode.PUBLIC or claim.generated_at <= decision
    )


def verification_as_of(claim: Claim, *, cutoff: datetime) -> VerificationStatus:
    """Do not reveal a resolved verification label before its resolution time.

    Repeated state changes require immutable history/versioned snapshots upstream;
    one current row cannot reconstruct earlier applicable/conflict flags.
    """
    cutoff = utc(cutoff)
    if claim.resolved_at is None or claim.resolved_at > cutoff:
        return VerificationStatus.UNRESOLVED
    return claim.verification_status
