"""Archive -> extracted statements -> controlled mechanism graph -> audit."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Annotated

from pydantic import Field, field_validator

from ashare_agent.audit import AuditLedger
from ashare_agent.data import RawStore
from ashare_agent.domain import Claim, Record, ReplayMode, Snapshot, VerificationStatus, utc
from ashare_agent.evidence import extract_claims, validate_claim_span
from ashare_agent.reasoning import (
    ReasoningGraph,
    financial_margin_rule,
    install_rule,
    order_conversion_rule,
)
from ashare_agent.workflow.state import Budget, BudgetExhaustedError, Workflow


class ClaimAssessment(Record):
    claim_id: str
    probability: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None
    calibrated: bool = False
    status: VerificationStatus = VerificationStatus.UNRESOLVED
    generated_at: datetime
    calibration_fit_cutoff: datetime | None = None
    resolved_at: datetime | None = None
    major_conflict: bool = False
    applicable: bool = True
    actor: str
    reason: str
    version: str

    @field_validator("generated_at", "calibration_fit_cutoff", "resolved_at")
    @classmethod
    def aware(cls, value: datetime | None) -> datetime | None:
        return utc(value) if value is not None else None


@dataclass
class AnalysisResult:
    snapshot: Snapshot
    claims: tuple[Claim, ...]
    graph: ReasoningGraph
    graph_vector: tuple[float, ...]
    status: str
    report: str
    steps: list[dict[str, str]]


def analyze_snapshot(
    store: RawStore,
    asset_id: str,
    *,
    data_cutoff: datetime,
    decision_at: datetime,
    horizon: int = 20,
    replay_mode: ReplayMode = ReplayMode.PUBLIC,
    dataset_version: str = "default",
    assessments: tuple[ClaimAssessment, ...] = (),
    ledger: AuditLedger | None = None,
    budget: Budget | None = None,
) -> AnalysisResult:
    cutoff, decision = utc(data_cutoff), utc(decision_at)
    if decision < cutoff or horizon < 1:
        raise ValueError("Invalid analysis time or horizon")
    flow = Workflow(budget or Budget())
    snapshot = flow.execute(
        "load_snapshot",
        lambda: store.load_snapshot(
            asset_id, cutoff, replay_mode, dataset_version, decision_at=decision
        ),
    )
    claims: list[Claim] = []
    graph = ReasoningGraph()
    accepted_assessments: dict[str, ClaimAssessment] = {}
    for assessment in sorted(assessments, key=lambda item: item.generated_at):
        if assessment.generated_at > decision:
            continue
        if assessment.resolved_at is not None and assessment.resolved_at > cutoff:
            continue
        if assessment.calibrated and (
            assessment.calibration_fit_cutoff is None or assessment.calibration_fit_cutoff > cutoff
        ):
            continue
        accepted_assessments[assessment.claim_id] = assessment
    for document in snapshot.documents:
        try:
            extracted = flow.execute(
                "extract_claims",
                partial(extract_claims, document, generated_at=decision, asset_id=asset_id),
            )
        except BudgetExhaustedError:
            break
        prior_graph = deepcopy(graph)
        prior_claim_count = len(claims)
        document_claims: list[Claim] = []
        for claim in extracted:
            validate_claim_span(claim, document)
            selected_assessment = accepted_assessments.get(claim.id)
            if selected_assessment is not None:
                updated = claim.model_dump()
                updated.update(
                    claim_probability=selected_assessment.probability,
                    calibrated=selected_assessment.calibrated,
                    verification_status=selected_assessment.status,
                    resolved_at=selected_assessment.resolved_at,
                    applicable=selected_assessment.applicable,
                    major_conflict=selected_assessment.major_conflict,
                )
                claim = Claim.model_validate(updated)
            graph.add_claim(claim)
            claims.append(claim)
            document_claims.append(claim)
        by_predicate = {claim.predicate: claim for claim in document_claims}
        if "revenue" in by_predicate and "operating_cost" in by_predicate:
            install_rule(
                graph,
                financial_margin_rule(
                    by_predicate["revenue"],
                    by_predicate["operating_cost"],
                    horizon=horizon,
                    forecast_period=cutoff.date().isoformat(),
                    available_at=cutoff,
                ),
            )
        for claim in document_claims:
            if claim.predicate in {"order_value", "contract_value"}:
                install_rule(
                    graph,
                    order_conversion_rule(
                        claim,
                        horizon=horizon,
                        forecast_period=cutoff.date().isoformat(),
                        available_at=cutoff,
                    ),
                )
        if (
            len(graph.claims) + len(graph.assumptions) + len(graph.nodes)
            > flow.budget.max_graph_nodes
        ):
            flow.status = "abstain"
            graph = prior_graph
            del claims[prior_claim_count:]
            flow.steps.append({"name": "graph_budget", "status": "abstain"})
            break
        if ledger:
            ledger.append(
                "extract_and_validate",
                {
                    "document_id": document.id,
                    "content_hash": document.content_hash,
                    "claims": [claim.model_dump(mode="json") for claim in document_claims],
                    "assessments": [
                        accepted_assessments[claim.id].model_dump(mode="json")
                        for claim in document_claims
                        if claim.id in accepted_assessments
                    ],
                },
                generated_at=decision,
                data_cutoff=cutoff,
            )
    features = graph.features(
        asset_id=asset_id, horizon=horizon, as_of=cutoff, mode=replay_mode, decision_at=decision
    )
    status = "abstain" if flow.status == "abstain" or not claims else "analyzed"
    lines = [
        f"# {asset_id} 的证据分析",
        "",
        f"数据截止：{cutoff.isoformat()}；决策完成：{decision.isoformat()}；周期：{horizon}交易日。",
        "",
        f"状态：{status}；这是证据分析结果，价格预测由独立训练模型产生。",
        "",
        "| 陈述ID | 字段及值 | 原始资料ID及位置 | 允许用途 |",
        "|---|---|---|---|",
    ]
    for claim in claims:
        lines.append(
            f"| {claim.id} | {claim.predicate}={claim.value} {claim.unit} | "
            f"{claim.raw_document_id} [{claim.span_start}:{claim.span_end}] | "
            f"{claim.tier().value} |"
        )
    lines.extend(["", "## 条件性推断及待核查假设", ""])
    for node in graph.nodes.values():
        lines.append(f"- 推断 `{node.id}`：{node.hypothesis}")
    for step in graph.steps.values():
        lines.append(
            f"- 规则 `{step.rule_id}@{step.rule_version}`：{step.mechanism}；"
            f"前提 {', '.join(step.premises)} → `{step.conclusion_id}`。"
        )
    for assumption in graph.assumptions.values():
        lines.append(
            f"- 假设 `{assumption.id}`：{assumption.description}；人工批准：{assumption.approved}。"
        )
    lines.extend(
        [
            "",
            f"图特征：`{features.vector}`",
            "",
            "未来盈利或收入转换仍依赖已记录的口径、交付、费用及市场预期假设；"
            "未校准陈述只进入假设材料。",
            "",
            "原文按原始资料ID保存在raw.jsonl，可结合字符起止位置逐条复核。",
        ]
    )
    report = "\n".join(lines) + "\n"
    if ledger:
        ledger.append(
            "graph_features",
            {
                "asset_id": asset_id,
                "horizon": horizon,
                "vector": list(features.vector),
                "status": status,
                "proof_graph": graph.export_snapshot(),
            },
            generated_at=decision,
            data_cutoff=cutoff,
        )
    return AnalysisResult(
        snapshot,
        tuple(claims),
        graph,
        features.vector,
        status,
        report,
        [{"name": str(step["name"]), "status": str(step["status"])} for step in flow.steps],
    )
