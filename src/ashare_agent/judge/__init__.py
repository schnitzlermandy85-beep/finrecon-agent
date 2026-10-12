"""Typed, calibrated local decisions and an optional real Laya HTTP integration."""

from .core import (
    DecisionResult,
    JudgmentBackend,
    Question,
    TrainingExample,
    abstention,
    decision_from_distribution,
)
from .laya import LayaHttpJudge, parse_laya_answer
from .local import LocalTextJudge

__all__ = [
    "DecisionResult",
    "JudgmentBackend",
    "LayaHttpJudge",
    "LocalTextJudge",
    "Question",
    "TrainingExample",
    "abstention",
    "decision_from_distribution",
    "parse_laya_answer",
]
