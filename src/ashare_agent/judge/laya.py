"""Real, optional Laya 0.4.2 HTTP adapter; no fake zero-shot fallback."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import cast

import httpx

from .core import DecisionResult, Question, abstention, decision_from_distribution


def parse_laya_answer(
    question: Question,
    answer: Mapping[str, object],
    *,
    version: str = "0.4.2",
    minimum_probability: float = 0.0,
) -> DecisionResult:
    """Validate official probabilities; external scores remain unverified here."""
    if answer.get("type") != question.type:
        raise ValueError("Laya returned an incompatible question type")
    distribution: dict[str, float]
    if question.type == "noul":
        raw = answer.get("noul")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError("Laya noul must be a finite probability")
        distribution = {"false": 1 - float(raw), "true": float(raw)}
    else:
        raw_distribution = answer.get("probabilities")
        if not isinstance(raw_distribution, dict):
            raise ValueError("Laya omitted its complete distribution")
        distribution = {}
        for key, value in raw_distribution.items():
            if (
                not isinstance(key, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
            ):
                raise ValueError("Invalid Laya distribution field")
            distribution[key] = float(value)
    result = decision_from_distribution(
        question,
        distribution,
        backend="laya_http",
        version=version,
        calibration_status="unverified",
        minimum_probability=minimum_probability,
    )
    if answer.get("abstention") in {"abstained", "unevaluated"} or answer.get("low_confidence"):
        return result.model_copy(
            update={
                "choice": None,
                "score": None,
                "noul": None,
                "abstain": True,
                "reason": "external_backend_abstention",
            }
        )
    if not result.abstain:
        if question.type == "choice" and answer.get("choice") != result.choice:
            raise ValueError("Laya choice disagrees with its distribution")
        if question.type == "score":
            score = answer.get("score")
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or result.score is None
                or abs(float(score) - result.score) > 1e-5
            ):
                raise ValueError("Laya score disagrees with its ordinal distribution")
    return result


class LayaHttpJudge:
    """Calls POST /v1/systemone with bounded timeout; requires a real server.

    This client installs/downloads no Torch or weights. Server inference is an
    optional integration; a schema mock is not evidence of weight verification.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        timeout_seconds: float = 15.0,
        model: str = "multilingual",
        version: str = "0.4.2",
        minimum_probability: float = 0.0,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not math.isfinite(minimum_probability) or not 0 <= minimum_probability <= 1:
            raise ValueError("minimum_probability must be in [0,1]")
        self.base_url, self.timeout_seconds = base_url.rstrip("/"), timeout_seconds
        self.model, self.version = model, version
        self.minimum_probability, self.api_key = minimum_probability, api_key
        self.transport = transport

    def predict(self, text: str, question: Question) -> DecisionResult:
        if not text.strip():
            return abstention(question, "laya_http", self.version, "empty_input")
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            with httpx.Client(
                timeout=self.timeout_seconds, transport=self.transport, trust_env=False
            ) as client:
                response = client.post(
                    f"{self.base_url}/v1/systemone",
                    headers=headers,
                    json={
                        "state": {"body": text},
                        "questions": {question.id: question.wire_schema()},
                        "model": self.model,
                        "max_len": 8192,
                    },
                )
                response.raise_for_status()
                payload: object = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
                raise ValueError("Invalid Laya response envelope")
            answers = cast(dict[str, object], payload["answers"])
            answer = answers.get(question.id)
            if not isinstance(answer, dict):
                raise ValueError("Laya omitted the requested answer")
            return parse_laya_answer(
                question,
                cast(dict[str, object], answer),
                version=self.version,
                minimum_probability=self.minimum_probability,
            )
        except (httpx.HTTPError, ValueError, TypeError) as error:
            return abstention(
                question,
                "laya_http",
                self.version,
                f"backend_unavailable_or_invalid:{type(error).__name__}",
            )
