"""Bounded explicit workflow state machine, with auditable failure semantics."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


class BudgetExhaustedError(RuntimeError):
    """A bounded workflow must abstain rather than force a decision."""


@dataclass(frozen=True)
class Budget:
    max_steps: int = 30
    max_seconds: float = 60.0
    max_graph_nodes: int = 1000

    def __post_init__(self) -> None:
        if self.max_steps < 1 or self.max_seconds <= 0 or self.max_graph_nodes < 1:
            raise ValueError("Positive workflow limits required")


@dataclass
class Workflow:
    budget: Budget = field(default_factory=Budget)
    steps: list[dict[str, Any]] = field(default_factory=list)
    status: str = "running"
    _started: float = field(default_factory=time.monotonic)

    def execute(self, name: str, function: Callable[[], Any]) -> Any:
        if self.status != "running":
            raise RuntimeError(f"Workflow is {self.status}")
        if (
            len(self.steps) >= self.budget.max_steps
            or time.monotonic() - self._started >= self.budget.max_seconds
        ):
            self.status = "abstain"
            raise BudgetExhaustedError("Workflow budget exhausted")
        try:
            result = function()
        except Exception as exc:
            self.status = "failed"
            self.steps.append({"name": name, "status": "failed", "error_type": type(exc).__name__})
            raise
        self.steps.append({"name": name, "status": "ok"})
        return result
