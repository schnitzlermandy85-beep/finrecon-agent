"""Evidence APIs: original spans, conditional quality, PIT retrieval, and calibration."""

from ashare_agent.evidence.extraction import extract_claims, validate_claim_span
from ashare_agent.evidence.reliability import (
    BetaQuality,
    CalibrationExample,
    EvidenceStance,
    PlattCalibrator,
    Posterior,
    SourceOutcome,
    SourceRates,
    StatementEvidence,
    aggregate_claim_probability,
    estimate_source_quality,
    estimate_source_rates,
)
from ashare_agent.evidence.retrieval import HybridRetriever, RetrievalHit, classify_stance
from ashare_agent.evidence.temporal import (
    TemporalWeight,
    claim_visible,
    temporal_weight,
    verification_as_of,
)

__all__ = [
    "BetaQuality",
    "CalibrationExample",
    "EvidenceStance",
    "HybridRetriever",
    "PlattCalibrator",
    "Posterior",
    "RetrievalHit",
    "SourceOutcome",
    "SourceRates",
    "StatementEvidence",
    "TemporalWeight",
    "aggregate_claim_probability",
    "claim_visible",
    "classify_stance",
    "estimate_source_quality",
    "estimate_source_rates",
    "extract_claims",
    "temporal_weight",
    "validate_claim_span",
    "verification_as_of",
]
