"""Typed judgments, without confusing classifier scores with financial truth."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ashare_agent.domain import Probability, Record, utc

Primitive = Literal["choice", "score", "noul"]
CalibrationStatus = Literal["calibrated", "unverified", "unavailable"]


class Question(Record):
    id: str = Field(min_length=1)
    type: Primitive
    instructions: str = Field(min_length=1)
    criteria: dict[str, str] | tuple[str, ...] | None = None

    @model_validator(mode="after")
    def valid_question(self) -> Question:
        if self.type == "choice":
            if not isinstance(self.criteria, dict) or len(self.criteria) < 2:
                raise ValueError("choice requires >=2 described criteria")
            if any(not key.strip() or not value.strip() for key, value in self.criteria.items()):
                raise ValueError("choice criteria cannot be empty")
        elif self.type == "score":
            if not isinstance(self.criteria, tuple) or len(self.criteria) < 2:
                raise ValueError("score requires >=2 ordinal descriptions")
            if any(not value.strip() for value in self.criteria):
                raise ValueError("score descriptions cannot be empty")
        elif self.criteria is not None:
            if not isinstance(self.criteria, dict) or set(self.criteria) != {"false", "true"}:
                raise ValueError("noul criteria must describe false and true")
        return self

    @property
    def labels(self) -> tuple[str, ...]:
        if self.type == "noul":
            return ("false", "true")
        if isinstance(self.criteria, dict):
            return tuple(self.criteria)
        assert isinstance(self.criteria, tuple)
        return tuple(str(index) for index in range(len(self.criteria)))

    def wire_schema(self) -> dict[str, object]:
        result: dict[str, object] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            result["criteria"] = (
                list(self.criteria) if isinstance(self.criteria, tuple) else dict(self.criteria)
            )
        return result


class DecisionResult(Record):
    question_id: str
    type: Primitive
    choice: str | None = None
    score: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    noul: Probability | None = None
    distribution: dict[str, Probability]
    backend: str
    backend_version: str
    calibration_status: CalibrationStatus
    abstain: bool = False
    reason: str = ""

    @model_validator(mode="after")
    def coherent(self) -> DecisionResult:
        if self.distribution:
            if len(self.distribution) < 2 or not math.isclose(
                sum(self.distribution.values()), 1.0, rel_tol=0, abs_tol=1e-6
            ):
                raise ValueError("A complete distribution must sum to one")
        elif not self.abstain:
            raise ValueError("A non-abstaining result requires a distribution")
        if self.abstain:
            if not self.reason or any(
                value is not None for value in (self.choice, self.score, self.noul)
            ):
                raise ValueError("Abstention needs a reason and no actionable value")
            return self
        if self.type == "choice":
            if (
                self.choice not in self.distribution
                or self.score is not None
                or self.noul is not None
            ):
                raise ValueError("Invalid choice result")
            assert self.choice is not None
            if self.distribution[self.choice] < max(self.distribution.values()) - 1e-8:
                raise ValueError("choice must be a maximal-probability option")
        elif self.type == "score":
            if self.choice is not None or self.noul is not None or self.score is None:
                raise ValueError("Invalid score result")
            try:
                levels = {key: int(key) for key in self.distribution}
            except ValueError as error:
                raise ValueError("score distribution keys must be ordinal indexes") from error
            if set(levels.values()) != set(range(len(levels))):
                raise ValueError("score levels must be consecutive from zero")
            expected = sum(
                levels[key] * probability for key, probability in self.distribution.items()
            )
            if not math.isclose(expected, self.score, rel_tol=0, abs_tol=1e-6):
                raise ValueError("score must equal expected ordinal level")
        else:
            if (
                self.choice is not None
                or self.score is not None
                or self.noul is None
                or set(self.distribution) != {"false", "true"}
                or not math.isclose(self.noul, self.distribution["true"], abs_tol=1e-6)
            ):
                raise ValueError("noul must equal P(true) with a complete binary distribution")
        return self


class TrainingExample(Record):
    id: str
    text: str = Field(min_length=1)
    label: str | None
    observed_at: datetime
    resolved_at: datetime | None

    @model_validator(mode="after")
    def timestamps(self) -> TrainingExample:
        utc(self.observed_at)
        if self.resolved_at is not None:
            utc(self.resolved_at)
            if self.resolved_at < self.observed_at or self.label is None:
                raise ValueError("A resolution requires a label and cannot precede observation")
        return self


class JudgmentBackend(Protocol):
    def predict(self, text: str, question: Question) -> DecisionResult: ...


def abstention(question: Question, backend: str, version: str, reason: str) -> DecisionResult:
    return DecisionResult(
        question_id=question.id,
        type=question.type,
        distribution={},
        backend=backend,
        backend_version=version,
        calibration_status="unavailable",
        abstain=True,
        reason=reason,
    )


def decision_from_distribution(
    question: Question,
    distribution: Mapping[str, float],
    *,
    backend: str,
    version: str,
    calibration_status: CalibrationStatus,
    minimum_probability: float = 0.0,
) -> DecisionResult:
    if not math.isfinite(minimum_probability) or not 0 <= minimum_probability <= 1:
        raise ValueError("minimum_probability must be in [0,1]")
    if set(distribution) != set(question.labels):
        raise ValueError("Distribution must include exactly the question's labels")
    probabilities = dict(distribution)
    common = {
        "question_id": question.id,
        "type": question.type,
        "distribution": probabilities,
        "backend": backend,
        "backend_version": version,
        "calibration_status": calibration_status,
    }
    if max(probabilities.values()) < minimum_probability:
        return DecisionResult.model_validate(
            {**common, "abstain": True, "reason": "below_validated_decision_threshold"}
        )
    if question.type == "choice":
        value: dict[str, object] = {
            "choice": max(probabilities, key=lambda key: probabilities[key])
        }
    elif question.type == "score":
        value = {"score": sum(int(key) * probability for key, probability in probabilities.items())}
    else:
        value = {"noul": probabilities["true"]}
    return DecisionResult.model_validate({**common, **value})
