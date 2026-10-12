"""Explicit acyclic inference network, shared evidence, and local invalidation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from ashare_agent.domain import Claim, ReplayMode, VerificationStatus, stable_id, utc
from ashare_agent.evidence import (
    EvidenceStance,
    claim_visible,
    temporal_weight,
    verification_as_of,
)


@dataclass(frozen=True)
class Assumption:
    id: str
    asset_id: str
    description: str
    available_at: datetime
    subject: str
    event_types: tuple[str, ...]
    approved: bool = False
    confidence: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", utc(self.available_at))
        if not self.id or not self.description:
            raise ValueError("Assumptions require an identity and a stated mechanism")
        if self.confidence is not None and (
            not math.isfinite(self.confidence) or not 0 <= self.confidence <= 1
        ):
            raise ValueError("Assumption confidence must be finite and in [0, 1]")


@dataclass(frozen=True)
class InferredNode:
    id: str
    asset_id: str
    horizon: int
    period: str
    hypothesis: str
    available_at: datetime
    subject: str
    event_types: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", utc(self.available_at))
        if self.horizon < 1 or not self.period or not self.hypothesis or not self.id:
            raise ValueError("Inference needs identity, asset, horizon, period, and hypothesis")

    @classmethod
    def create(
        cls,
        *,
        asset_id: str,
        horizon: int,
        period: str,
        hypothesis: str,
        available_at: datetime,
        subject: str,
        event_types: tuple[str, ...],
    ) -> InferredNode:
        identity = stable_id("inference-v1", asset_id, str(horizon), period, hypothesis)
        return cls(
            identity, asset_id, horizon, period, hypothesis, available_at, subject, event_types
        )


@dataclass(frozen=True)
class Step:
    id: str
    conclusion_id: str
    premises: tuple[str, ...]
    rule_id: str
    rule_version: str
    mechanism: str
    available_at: datetime
    stance: EvidenceStance = EvidenceStance.SUPPORT
    source_quality_version: str = "beta-explicit-v1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", utc(self.available_at))
        object.__setattr__(self, "premises", tuple(dict.fromkeys(self.premises)))
        if not self.premises or not self.rule_id or not self.rule_version or not self.mechanism:
            raise ValueError("Inference step needs premises, a versioned rule, and mechanism")
        if self.conclusion_id in self.premises:
            raise ValueError("A conclusion cannot directly depend on itself")


@dataclass(frozen=True)
class GraphFeatures:
    support_strength: float
    oppose_strength: float
    independent_evidence: int
    conflict_ratio: float
    coverage: float
    unknown_claims: int
    unresolved_assumptions: int
    invalidated_nodes: int
    feature_version: str = "unique-source-leaves-v1"

    @property
    def vector(self) -> tuple[float, ...]:
        return (
            self.support_strength,
            self.oppose_strength,
            float(self.independent_evidence),
            self.conflict_ratio,
            self.coverage,
            float(self.unknown_claims),
            float(self.unresolved_assumptions),
            float(self.invalidated_nodes),
        )


class ReasoningGraph:
    """Claims, assumptions, and inferences have distinct stores and shared leaf IDs.

    Invalidation excludes stale conclusions until an explicit recomputation acknowledgement.
    Graph mutation represents the current snapshot; persist snapshots upstream for replay.
    """

    def __init__(self) -> None:
        self.claims: dict[str, Claim] = {}
        self.assumptions: dict[str, Assumption] = {}
        self.nodes: dict[str, InferredNode] = {}
        self.steps: dict[str, Step] = {}
        self._invalidated: set[str] = set()

    def export_snapshot(self) -> dict[str, Any]:
        """Freeze a JSON-ready explicit proof graph, including conditions and rule versions."""

        def records(values: Sequence[Assumption | InferredNode | Step]) -> list[dict[str, Any]]:
            return [
                {**asdict(value), "available_at": value.available_at.isoformat()}
                for value in values
            ]

        return {
            "schema_version": "explicit-proof-graph-v1",
            "claims": [self.claims[key].model_dump(mode="json") for key in sorted(self.claims)],
            "assumptions": records([self.assumptions[key] for key in sorted(self.assumptions)]),
            "inferences": records([self.nodes[key] for key in sorted(self.nodes)]),
            "steps": records([self.steps[key] for key in sorted(self.steps)]),
            "invalidated_ids": sorted(self._invalidated),
        }

    def _record(self, identity: str) -> Claim | Assumption | InferredNode:
        if identity in self.claims:
            return self.claims[identity]
        if identity in self.assumptions:
            return self.assumptions[identity]
        if identity in self.nodes:
            return self.nodes[identity]
        raise ValueError(f"Missing premise node: {identity}")

    def add_claim(self, claim: Claim) -> None:
        if claim.id in self.assumptions or claim.id in self.nodes:
            raise ValueError("Graph node identity collides with another record type")
        existing = self.claims.get(claim.id)
        if existing is not None and existing != claim:
            raise ValueError("Use update_claim for a state transition; raw identity is immutable")
        self.claims[claim.id] = claim

    def update_claim(self, claim: Claim) -> frozenset[str]:
        previous = self.claims.get(claim.id)
        if previous is None:
            raise ValueError("Cannot update a missing claim")
        mutable = {
            "claim_probability",
            "calibrated",
            "verification_status",
            "applicable",
            "major_conflict",
            "resolved_at",
        }
        if previous.model_dump(exclude=mutable) != claim.model_dump(exclude=mutable):
            raise ValueError("A state transition cannot change original claim provenance/content")
        self.claims[claim.id] = claim
        return self.invalidate((claim.id,))

    def add_assumption(self, assumption: Assumption) -> None:
        if assumption.id in self.claims or assumption.id in self.nodes:
            raise ValueError("Graph node identity collides with another record type")
        existing = self.assumptions.get(assumption.id)
        if existing is not None and existing != assumption:
            raise ValueError("Assumptions are immutable; use a new ID/version")
        self.assumptions[assumption.id] = assumption

    def add_step(self, step: Step, conclusion: InferredNode) -> None:
        if step.conclusion_id != conclusion.id:
            raise ValueError("Step output does not match its inference node")
        if conclusion.id in self.claims or conclusion.id in self.assumptions:
            raise ValueError("An inference cannot overwrite evidence or an assumption")
        old_node = self.nodes.get(conclusion.id)
        if old_node is not None and old_node != conclusion:
            raise ValueError("Inference identity was reused across asset/horizon/period or content")
        old_step = self.steps.get(step.id)
        if old_step is not None:
            if old_step != step:
                raise ValueError("Step identity is immutable")
            return
        for premise_id in step.premises:
            premise = self._record(premise_id)
            if premise.asset_id != conclusion.asset_id:
                raise ValueError("Cross-asset inference requires a separate explicit model")
            if isinstance(premise, InferredNode) and (
                premise.horizon != conclusion.horizon or premise.period != conclusion.period
            ):
                raise ValueError("Cannot silently combine different forecast scopes")
            if premise.available_at > step.available_at:
                raise ValueError("Step predates a required premise")
        if conclusion.available_at < step.available_at:
            raise ValueError("Conclusion predates its inference step")
        prospective = dict(self.steps)
        prospective[step.id] = step
        self._validate_dag(prospective)
        self.nodes[conclusion.id] = conclusion
        self.steps[step.id] = step

    @staticmethod
    def _validate_dag(steps: dict[str, Step]) -> None:
        children: dict[str, set[str]] = {}
        for step in steps.values():
            for premise in step.premises:
                children.setdefault(premise, set()).add(step.conclusion_id)
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(identity: str) -> None:
            if identity in visiting:
                raise ValueError("Cycle detected in reasoning graph")
            if identity in visited:
                return
            visiting.add(identity)
            for child in children.get(identity, set()):
                visit(child)
            visiting.remove(identity)
            visited.add(identity)

        for identity in children:
            visit(identity)

    def affected(self, changed_ids: Sequence[str]) -> frozenset[str]:
        """Return changed nodes plus all dependent conclusions; reject unknown IDs."""
        pending = list(changed_ids)
        for identity in pending:
            self._record(identity)
        visited: set[str] = set()
        children: dict[str, set[str]] = {}
        for step in self.steps.values():
            for premise in step.premises:
                children.setdefault(premise, set()).add(step.conclusion_id)
        while pending:
            identity = pending.pop()
            if identity in visited:
                continue
            visited.add(identity)
            pending.extend(children.get(identity, set()))
        return frozenset(visited)

    def invalidate(self, changed_ids: Sequence[str]) -> frozenset[str]:
        affected = self.affected(changed_ids)
        self._invalidated.update(identity for identity in affected if identity in self.nodes)
        return affected

    def acknowledge_recomputed(self, node_ids: Sequence[str]) -> None:
        """Clear stale flags only after the caller reruns the corresponding rule checks."""
        for identity in node_ids:
            if identity not in self.nodes:
                raise ValueError("Only inference nodes can be recomputation-acknowledged")
        self._invalidated.difference_update(node_ids)

    def route_new_evidence(
        self,
        *,
        asset_id: str,
        event_type: str,
        subject: str | None = None,
    ) -> frozenset[str]:
        """Route unseen evidence to existing hypotheses before computing descendants.

        Unknown subjects use conservative asset/event routing; an explicit subject must
        match the controlled hypothesis subject. The returned set is not an automatic edit.
        """
        seeds: list[str] = []
        records: list[Assumption | InferredNode] = list(self.assumptions.values())
        records.extend(self.nodes.values())
        for record in records:
            if record.asset_id != asset_id:
                continue
            if event_type not in record.event_types and "*" not in record.event_types:
                continue
            if subject is not None and record.subject != subject:
                continue
            seeds.append(record.id)
        return self.affected(seeds)

    def route_configuration_change(
        self,
        *,
        rule_id: str | None = None,
        source_quality_version: str | None = None,
        source_group_id: str | None = None,
    ) -> frozenset[str]:
        if rule_id is None and source_quality_version is None and source_group_id is None:
            raise ValueError("Specify the changed rule/source dependency")
        seeds: set[str] = set()
        for step in self.steps.values():
            if rule_id is not None and step.rule_id == rule_id:
                seeds.add(step.conclusion_id)
            if source_quality_version is not None and (
                step.source_quality_version == source_quality_version
            ):
                seeds.add(step.conclusion_id)
        if source_group_id is not None:
            seeds.update(
                claim.id
                for claim in self.claims.values()
                if claim.source_group_id == source_group_id
            )
        return self.affected(tuple(seeds))

    def features(
        self,
        *,
        asset_id: str,
        horizon: int,
        as_of: datetime,
        period: str | None = None,
        half_life_days: float = 90.0,
        mode: ReplayMode = ReplayMode.PUBLIC,
        decision_at: datetime | None = None,
    ) -> GraphFeatures:
        as_of = utc(as_of)
        decision = utc(decision_at) if decision_at is not None else as_of
        if decision < as_of:
            raise ValueError("Decision time cannot precede data cutoff")
        if horizon < 1:
            raise ValueError("Forecast horizon must be positive")
        # Validate freshness configuration even for an empty graph.
        temporal_weight(None, as_of=as_of, half_life_days=half_life_days)
        targets = [
            node
            for node in self.nodes.values()
            if node.asset_id == asset_id
            and node.horizon == horizon
            and (period is None or node.period == period)
            and node.available_at <= decision
        ]
        # Multiple periods must be explicitly selected rather than silently aggregated.
        if period is None and len({node.period for node in targets}) > 1:
            raise ValueError("Select period when multiple forecast scopes are present")
        leaves: set[tuple[str, int]] = set()
        unknown_assumptions: set[str] = set()
        invalidated = sum(node.id in self._invalidated for node in targets)
        incoming: dict[str, list[Step]] = {}
        for step in self.steps.values():
            incoming.setdefault(step.conclusion_id, []).append(step)

        def premise_visible(identity: str) -> bool:
            if identity in self.claims:
                return claim_visible(
                    self.claims[identity], cutoff=as_of, mode=mode, decision_at=decision
                )
            if identity in self.assumptions:
                return self.assumptions[identity].available_at <= decision
            if identity in self._invalidated or self.nodes[identity].available_at > decision:
                return False
            return any(
                step.available_at <= decision
                and all(premise_visible(item) for item in step.premises)
                for step in incoming.get(identity, [])
            )

        def collect(identity: str, sign: int) -> None:
            if identity in self.claims:
                claim = self.claims[identity]
                if claim_visible(claim, cutoff=as_of, mode=mode, decision_at=decision):
                    leaves.add((identity, sign))
                return
            if identity in self.assumptions:
                assumption = self.assumptions[identity]
                if assumption.available_at <= decision and not assumption.approved:
                    unknown_assumptions.add(identity)
                return
            if identity in self._invalidated or self.nodes[identity].available_at > decision:
                return
            for step in incoming.get(identity, []):
                if step.available_at > decision or step.stance == EvidenceStance.UNKNOWN:
                    continue
                if not all(premise_visible(item) for item in step.premises):
                    continue
                next_sign = sign if step.stance == EvidenceStance.SUPPORT else -sign
                for premise in step.premises:
                    collect(premise, next_sign)

        for target in targets:
            collect(target.id, 1)
        groups: dict[str, dict[int, float]] = {}
        unknown_claims: set[str] = set()
        for identity, sign in leaves:
            claim = self.claims[identity]
            state = verification_as_of(claim, cutoff=as_of)
            if not claim.applicable or state in {
                VerificationStatus.WITHDRAWN,
                VerificationStatus.REFUTED,
            }:
                continue
            if (
                claim.claim_probability is None
                or not claim.calibrated
                or claim.extraction_probability < 0.95
            ):
                unknown_claims.add(identity)
                continue
            weight = temporal_weight(
                claim.available_at, as_of=as_of, half_life_days=half_life_days
            ).weight
            strength = claim.claim_probability * (weight if weight is not None else 0)
            by_sign = groups.setdefault(claim.source_group_id, {})
            by_sign[sign] = max(by_sign.get(sign, 0), strength)
        support, oppose, conflicts = 0.0, 0.0, 0
        for by_sign in groups.values():
            if len(by_sign) > 1:
                conflicts += 1
                continue  # The same origin cannot be counted as independent pro and con.
            support += by_sign.get(1, 0)
            oppose += by_sign.get(-1, 0)
        count = len(groups)
        active_claim_ids = {
            identity
            for identity, _ in leaves
            if self.claims[identity].applicable
            and verification_as_of(self.claims[identity], cutoff=as_of)
            not in {VerificationStatus.WITHDRAWN, VerificationStatus.REFUTED}
        }
        calibrated_coverage = (
            (len(active_claim_ids) - len(unknown_claims)) / len(active_claim_ids)
            if active_claim_ids
            else 0.0
        )
        return GraphFeatures(
            support,
            oppose,
            count,
            conflicts / count if count else 0.0,
            calibrated_coverage,
            len(unknown_claims),
            len(unknown_assumptions),
            invalidated,
        )
