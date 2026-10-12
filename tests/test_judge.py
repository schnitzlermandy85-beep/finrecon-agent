from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ashare_agent.judge import (
    DecisionResult,
    LayaHttpJudge,
    LocalTextJudge,
    Question,
    TrainingExample,
    decision_from_distribution,
    parse_laya_answer,
)


def question() -> Question:
    return Question(
        id="direction",
        type="choice",
        instructions="判断披露变化方向",
        criteria={"up": "增加", "down": "减少"},
    )


def examples() -> list[TrainingExample]:
    start = datetime(2024, 1, 1, tzinfo=UTC)
    results = []
    for index in range(24):
        label = "up" if index % 2 else "down"
        phrase = "收入增长订单增加" if label == "up" else "收入减少订单下滑"
        observed = start + timedelta(days=index)
        results.append(
            TrainingExample(
                id=str(index),
                text=f"公司{index}披露{phrase}",
                label=label,
                observed_at=observed,
                resolved_at=observed + timedelta(hours=1),
            )
        )
    return results


def test_temporal_fit_calibration_distribution_and_save(tmp_path: Path) -> None:
    start = datetime(2024, 1, 1, tzinfo=UTC)
    training = examples()
    training.append(
        TrainingExample(
            id="future",
            text="未来才解决的争议",
            label="up",
            observed_at=start,
            resolved_at=start + timedelta(days=90),
        )
    )
    model = LocalTextJudge().fit(
        training,
        question(),
        calibration_start=start + timedelta(days=12),
        cutoff=start + timedelta(days=24),
    )
    assert "future" not in model.metadata["train_ids"]
    assert "future" not in model.metadata["calibration_ids"]
    assert set(model.metadata["train_ids"]).isdisjoint(model.metadata["calibration_ids"])
    assert model.metadata["train_max_resolved_at"] < model.metadata["calibration_start"]
    output = model.predict("公司披露订单增加收入增长", question())
    assert not output.abstain and output.calibration_status == "calibrated"
    assert set(output.distribution) == {"up", "down"}
    assert sum(output.distribution.values()) == pytest.approx(1)
    assert model.predict("", question()).abstain
    assert model.predict("😀😀😀", question()).abstain
    path = tmp_path / "judge.joblib"
    model.save(path)
    with pytest.raises(ValueError, match="trusted"):
        LocalTextJudge.load(path)
    assert (
        LocalTextJudge.load(path, trusted=True).predict("公司披露订单增加收入增长", question())
        == output
    )


def test_unfitted_insufficient_schema_and_time_checks() -> None:
    assert LocalTextJudge().predict("收入增长", question()).reason == "model_not_fitted"
    with pytest.raises(ValueError, match="every question class"):
        LocalTextJudge().fit(
            examples()[:3],
            question(),
            calibration_start=datetime(2024, 1, 2, tzinfo=UTC),
            cutoff=datetime(2024, 1, 25, tzinfo=UTC),
        )
    with pytest.raises(ValueError, match="timezone"):
        TrainingExample(
            id="naive", text="text", label="up", observed_at=datetime(2024, 1, 1), resolved_at=None
        )
    with pytest.raises(ValueError):
        Question(id="x", type="choice", instructions="x", criteria={"only": "one"})


def test_score_noul_and_invalid_complete_distributions() -> None:
    score = Question(
        id="impact", type="score", instructions="影响强度", criteria=("低", "中", "高")
    )
    result = decision_from_distribution(
        score,
        {"0": 0.1, "1": 0.3, "2": 0.6},
        backend="test",
        version="1",
        calibration_status="unverified",
    )
    assert result.score == pytest.approx(1.5)
    noul = Question(id="stated", type="noul", instructions="是否明确披露订单")
    boolean = parse_laya_answer(noul, {"type": "noul", "noul": 0.7})
    assert boolean.noul == 0.7
    assert boolean.distribution["false"] == pytest.approx(0.3)
    assert boolean.distribution["true"] == pytest.approx(0.7)
    for distribution in (
        {"up": 0.2},
        {"up": 0.7, "down": 0.7},
        {"up": float("nan"), "down": 0.3},
        {"up": -0.1, "down": 1.1},
    ):
        with pytest.raises(ValueError):
            decision_from_distribution(
                question(),
                distribution,
                backend="test",
                version="1",
                calibration_status="unverified",
            )
    with pytest.raises(ValueError):
        DecisionResult(
            question_id="x",
            type="score",
            score=2,
            distribution={"0": 0.5, "1": 0.5},
            backend="x",
            backend_version="1",
            calibration_status="unverified",
        )


def test_real_laya_http_schema_with_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert request.url.path == "/v1/systemone"
        assert payload["model"] == "multilingual" and payload["max_len"] == 8192
        assert payload["questions"]["direction"]["type"] == "choice"
        return httpx.Response(
            200,
            json={
                "model": "laya-multilingual",
                "answers": {
                    "direction": {
                        "type": "choice",
                        "choice": "up",
                        "probabilities": {"up": 0.8, "down": 0.2},
                        "confidence": 0.3,
                    }
                },
            },
        )

    backend = LayaHttpJudge(transport=httpx.MockTransport(handler))
    result = backend.predict("收入增长", question())
    assert result.choice == "up" and result.calibration_status == "unverified"
    assert result.distribution["up"] == 0.8  # entropy confidence is not P(answer).
    invalid = LayaHttpJudge(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "answers": {
                        "direction": {
                            "type": "choice",
                            "choice": "up",
                            "probabilities": {"up": 1.2, "down": -0.2},
                        }
                    }
                },
            )
        )
    )
    assert invalid.predict("增长", question()).abstain
    unavailable = LayaHttpJudge(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(503, json={"detail": "model unavailable"})
        )
    )
    assert unavailable.predict("增长", question()).abstain


def test_backend_low_probability_abstains_without_actionable_value() -> None:
    result = decision_from_distribution(
        question(),
        {"up": 0.55, "down": 0.45},
        backend="test",
        version="1",
        calibration_status="unverified",
        minimum_probability=0.8,
    )
    assert result.abstain and result.choice is None and result.distribution["up"] == 0.55
