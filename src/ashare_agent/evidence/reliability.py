"""Conditional source quality, deduplicated evidence odds, and held-out calibration."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ashare_agent.domain import utc


class EvidenceStance(StrEnum):
    SUPPORT = "support"
    OPPOSE = "oppose"
    UNKNOWN = "unknown"


def _probability(value: float, *, interior: bool = False) -> None:
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Probability must be finite and in [0, 1]")
    if interior and value in {0, 1}:
        raise ValueError("Odds require a probability strictly between 0 and 1")


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp_value = math.exp(value)
    return exp_value / (1.0 + exp_value)


def _logit(value: float) -> float:
    clipped = min(1 - 1e-9, max(1e-9, value))
    return math.log(clipped / (1 - clipped))


@dataclass(frozen=True)
class SourceOutcome:
    statement_id: str
    source_id: str
    source_group_id: str
    stance: EvidenceStance
    stated_at: datetime
    true_label: bool | None = None
    resolved_at: datetime | None = None
    event_type: str = "*"

    def __post_init__(self) -> None:
        object.__setattr__(self, "stated_at", utc(self.stated_at))
        if self.resolved_at is not None:
            object.__setattr__(self, "resolved_at", utc(self.resolved_at))
            if self.resolved_at < self.stated_at:
                raise ValueError("Source label cannot precede its explicit statement")
        if self.true_label is not None and self.resolved_at is None:
            raise ValueError("A truth label requires resolved_at")


@dataclass(frozen=True)
class BetaQuality:
    source_group_id: str
    alpha: float
    beta: float
    successes: int
    failures: int
    as_of: datetime
    version: str = "beta-explicit-v1"

    def __post_init__(self) -> None:
        if not all(math.isfinite(x) and x > 0 for x in (self.alpha, self.beta)):
            raise ValueError("Beta shape parameters must be positive and finite")
        if not math.isfinite(self.alpha + self.beta):
            raise ValueError("Beta shape total overflowed")
        if self.successes < 0 or self.failures < 0:
            raise ValueError("Quality counts cannot be negative")
        object.__setattr__(self, "as_of", utc(self.as_of))

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def variance(self) -> float:
        total = self.alpha + self.beta
        return self.alpha * self.beta / (total * total * (total + 1))


@dataclass(frozen=True)
class SourceRates:
    """Two conditional Betas, distinct from per-event provenance grouping.

    a = P(support | truth, explicit stance); b = P(support | false, explicit stance).
    quality_key identifies the stable publisher/event category whose history was scored.
    """

    quality_key: str
    sensitivity_alpha: float
    sensitivity_beta: float
    false_positive_alpha: float
    false_positive_beta: float
    true_positives: int
    false_negatives: int
    false_positives: int
    true_negatives: int
    as_of: datetime
    version: str = "dual-beta-explicit-v1"

    def __post_init__(self) -> None:
        shapes = (
            self.sensitivity_alpha,
            self.sensitivity_beta,
            self.false_positive_alpha,
            self.false_positive_beta,
        )
        if not all(math.isfinite(x) and x > 0 for x in shapes):
            raise ValueError("Source rate Beta shapes must be positive and finite")
        if not all(
            math.isfinite(x)
            for x in (
                self.sensitivity_alpha + self.sensitivity_beta,
                self.false_positive_alpha + self.false_positive_beta,
            )
        ):
            raise ValueError("Source rate Beta shape total overflowed")
        counts = (
            self.true_positives,
            self.false_negatives,
            self.false_positives,
            self.true_negatives,
        )
        if min(counts) < 0 or not self.quality_key:
            raise ValueError("Source rate identity/counts are invalid")
        object.__setattr__(self, "as_of", utc(self.as_of))

    @property
    def a(self) -> float:
        return self.sensitivity_alpha / (self.sensitivity_alpha + self.sensitivity_beta)

    @property
    def b(self) -> float:
        return self.false_positive_alpha / (self.false_positive_alpha + self.false_positive_beta)


def estimate_source_rates(
    outcomes: Sequence[SourceOutcome],
    *,
    source_id: str,
    cutoff: datetime,
    event_type: str | None = None,
    sensitivity_alpha0: float = 1.0,
    sensitivity_beta0: float = 1.0,
    false_positive_alpha0: float = 1.0,
    false_positive_beta0: float = 1.0,
) -> SourceRates:
    """Estimate publisher TPR/FPR on resolved explicit statements only.

    TP: support/true; FN: oppose/true; FP: support/false; TN: oppose/false.
    Silence and unresolved labels are not negative examples. Reprints of one statement
    inside one provenance group count once. A quality key is stable across event origins.
    """
    cutoff = utc(cutoff)
    shapes = (sensitivity_alpha0, sensitivity_beta0, false_positive_alpha0, false_positive_beta0)
    if not all(math.isfinite(x) and x > 0 for x in shapes):
        raise ValueError("Source rate priors must be positive and finite")
    statements: dict[tuple[str, str], tuple[EvidenceStance, bool]] = {}
    for item in outcomes:
        if item.source_id != source_id or item.stance == EvidenceStance.UNKNOWN:
            continue
        if event_type is not None and item.event_type != event_type:
            continue
        if item.stated_at > cutoff or item.resolved_at is None or item.resolved_at > cutoff:
            continue
        if item.true_label is None:
            continue
        identity = (item.statement_id, item.source_group_id)
        label = (item.stance, item.true_label)
        if identity in statements and statements[identity] != label:
            raise ValueError("Conflicting labels inside one publisher/provenance statement")
        statements[identity] = label
    tp = sum(stance == EvidenceStance.SUPPORT and truth for stance, truth in statements.values())
    fn = sum(stance == EvidenceStance.OPPOSE and truth for stance, truth in statements.values())
    fp = sum(
        stance == EvidenceStance.SUPPORT and not truth for stance, truth in statements.values()
    )
    tn = sum(stance == EvidenceStance.OPPOSE and not truth for stance, truth in statements.values())
    key = f"{source_id}|{event_type or '*'}"
    return SourceRates(
        key,
        sensitivity_alpha0 + tp,
        sensitivity_beta0 + fn,
        false_positive_alpha0 + fp,
        false_positive_beta0 + tn,
        tp,
        fn,
        fp,
        tn,
        cutoff,
    )


def estimate_source_quality(
    outcomes: Sequence[SourceOutcome],
    *,
    source_group_id: str,
    cutoff: datetime,
    alpha0: float = 1.0,
    beta0: float = 1.0,
) -> BetaQuality:
    """Estimate P(correct | explicitly took a stance, resolved before cutoff).

    Reprints sharing source_group_id and statement_id count once. Silence and unknown
    outcomes do not enter either Beta count. Contradictory labels fail closed.
    """
    cutoff = utc(cutoff)
    if not all(math.isfinite(x) and x > 0 for x in (alpha0, beta0)):
        raise ValueError("Source prior parameters must be positive and finite")
    statements: dict[str, bool] = {}
    for item in outcomes:
        if item.source_group_id != source_group_id or item.stance == EvidenceStance.UNKNOWN:
            continue
        if item.stated_at > cutoff or item.resolved_at is None or item.resolved_at > cutoff:
            continue
        if item.true_label is None:
            continue
        correct = item.true_label == (item.stance == EvidenceStance.SUPPORT)
        if item.statement_id in statements and statements[item.statement_id] != correct:
            raise ValueError("Conflicting labels inside one provenance group")
        statements[item.statement_id] = correct
    successes = sum(statements.values())
    failures = len(statements) - successes
    return BetaQuality(
        source_group_id, alpha0 + successes, beta0 + failures, successes, failures, cutoff
    )


@dataclass(frozen=True)
class StatementEvidence:
    id: str
    source_group_id: str
    stance: EvidenceStance
    quality: SourceRates | BetaQuality
    available_at: datetime
    extraction_probability: float = 1.0
    quality_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", utc(self.available_at))
        _probability(self.extraction_probability)
        scoring_key = (
            self.quality.quality_key
            if isinstance(self.quality, SourceRates)
            else self.quality.source_group_id
        )
        expected = self.quality_key or self.source_group_id
        if scoring_key != expected:
            raise ValueError("Evidence requires an explicit matching publisher quality_key")


@dataclass(frozen=True)
class Posterior:
    probability: float
    independent_groups: tuple[str, ...]
    contradictory_groups: tuple[str, ...]
    calibrated: bool = False
    method: str = "conditional-independent-log-odds-v1"


def aggregate_claim_probability(
    evidence: Sequence[StatementEvidence],
    *,
    prior: float,
    cutoff: datetime,
    min_extraction_probability: float = 0.95,
) -> Posterior:
    """Fuse explicit statements once per origin; unknown is never opposition.

    This is an uncalibrated conditional-independence model, not a verified truth label.
    A group expressing both stances contributes zero and is reported as contradictory.
    """
    _probability(prior, interior=True)
    _probability(min_extraction_probability)
    cutoff = utc(cutoff)
    groups: dict[str, list[StatementEvidence]] = {}
    for item in evidence:
        if item.available_at > cutoff or item.quality.as_of > cutoff:
            continue
        if item.stance == EvidenceStance.UNKNOWN:
            continue
        if item.extraction_probability < min_extraction_probability:
            continue
        groups.setdefault(item.source_group_id, []).append(item)
    score = _logit(prior)
    independent: list[str] = []
    contradictory: list[str] = []
    for group, items in sorted(groups.items()):
        if len({item.stance for item in items}) > 1:
            contradictory.append(group)
            continue
        qualities = {item.quality for item in items}
        if len(qualities) != 1:
            raise ValueError("One provenance group must use one quality snapshot")
        quality = items[0].quality
        support = items[0].stance == EvidenceStance.SUPPORT
        if isinstance(quality, SourceRates):
            # Avoid rounded 0/1 rates and division overflow for extreme shape values.
            a = min(1 - 1e-12, max(1e-12, quality.a))
            b = min(1 - 1e-12, max(1e-12, quality.b))
            score += math.log(a) - math.log(b) if support else (math.log1p(-a) - math.log1p(-b))
        else:
            # Baseline only: assumes sensitivity = specificity = q.
            score += (1 if support else -1) * _logit(quality.mean)
        independent.append(group)
    return Posterior(_sigmoid(score), tuple(independent), tuple(contradictory))


@dataclass(frozen=True)
class CalibrationExample:
    id: str
    probability: float
    truth: bool
    prediction_at: datetime
    resolved_at: datetime

    def __post_init__(self) -> None:
        _probability(self.probability)
        object.__setattr__(self, "prediction_at", utc(self.prediction_at))
        object.__setattr__(self, "resolved_at", utc(self.resolved_at))
        if self.resolved_at <= self.prediction_at:
            raise ValueError("Calibration label must resolve after its recorded prediction")


@dataclass(frozen=True)
class PlattCalibrator:
    slope: float
    intercept: float
    fitted_at: datetime
    sample_ids: tuple[str, ...]
    version: str = "platt-logit-heldout-v1"

    def __post_init__(self) -> None:
        if not all(math.isfinite(x) for x in (self.slope, self.intercept)):
            raise ValueError("Calibration coefficients must be finite")
        object.__setattr__(self, "fitted_at", utc(self.fitted_at))

    @classmethod
    def fit(
        cls,
        examples: Sequence[CalibrationExample],
        *,
        cutoff: datetime,
        min_samples: int = 20,
        regularization: float = 0.01,
        max_iterations: int = 100,
    ) -> PlattCalibrator:
        """Fit held-out logit calibration using damped Newton steps.

        Callers must reserve these examples from model fitting; resolution-time filtering
        is enforced here. Both classes need at least five resolved examples.
        """
        cutoff = utc(cutoff)
        if min_samples < 10 or regularization <= 0 or not math.isfinite(regularization):
            raise ValueError("Use at least 10 samples and positive finite regularization")
        if max_iterations < 1:
            raise ValueError("max_iterations must be positive")
        selected = [item for item in examples if item.resolved_at <= cutoff]
        if len({item.id for item in selected}) != len(selected):
            raise ValueError("Calibration examples must have unique identities")
        positives = sum(item.truth for item in selected)
        if len(selected) < min_samples or min(positives, len(selected) - positives) < 5:
            raise ValueError("Insufficient resolved, held-out calibration examples")
        xs = [_logit(item.probability) for item in selected]
        ys = [float(item.truth) for item in selected]
        slope, intercept = 1.0, 0.0

        def loss(a: float, b: float) -> float:
            total = 0.5 * regularization * (a * a + b * b)
            for x, y in zip(xs, ys, strict=True):
                z = a * x + b
                total += max(z, 0) + math.log1p(math.exp(-abs(z))) - y * z
            return total

        for _ in range(max_iterations):
            ga, gb = regularization * slope, regularization * intercept
            haa, hbb, hab = regularization, regularization, 0.0
            for x, y in zip(xs, ys, strict=True):
                p = _sigmoid(slope * x + intercept)
                residual, weight = p - y, p * (1 - p)
                ga += residual * x
                gb += residual
                haa += weight * x * x
                hbb += weight
                hab += weight * x
            determinant = haa * hbb - hab * hab
            if determinant <= 0:
                raise ValueError("Calibration optimization is singular")
            da = (hbb * ga - hab * gb) / determinant
            db = (haa * gb - hab * ga) / determinant
            if max(abs(da), abs(db)) < 1e-8:
                break
            step = 1.0
            current_loss = loss(slope, intercept)
            while step > 1e-7:
                next_a, next_b = slope - step * da, intercept - step * db
                if loss(next_a, next_b) <= current_loss:
                    slope, intercept = next_a, next_b
                    break
                step *= 0.5
            else:
                break
        return cls(slope, intercept, cutoff, tuple(item.id for item in selected))

    def predict(self, probability: float, *, as_of: datetime | None = None) -> float:
        _probability(probability)
        if as_of is not None and utc(as_of) < self.fitted_at:
            raise ValueError("Calibrator was not available at this cutoff")
        return _sigmoid(self.slope * _logit(probability) + self.intercept)

    def calibrate(self, posterior: Posterior, *, as_of: datetime | None = None) -> Posterior:
        return Posterior(
            self.predict(posterior.probability, as_of=as_of),
            posterior.independent_groups,
            posterior.contradictory_groups,
            True,
            self.version,
        )
