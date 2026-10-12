from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

import ashare_agent.cli as cli
from ashare_agent.audit import AuditLedger
from ashare_agent.data import MarketBar, SourceFailure


def test_help_exposes_reproducible_workflow_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    for command in ("judge-demo", "fetch-market", "analyze", "train", "verify-audit"):
        assert command in output


def test_judge_demo_creates_artifacts_and_roundtrips_trusted_model(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "judge-run"
    assert cli.main(["judge-demo", "--output", str(output)]) == 0
    assert {item.name for item in output.iterdir()} == {
        "question.json",
        "labels.jsonl",
        "judge.joblib",
        "judge-training.json",
    }
    metadata = json.loads((output / "judge-training.json").read_text(encoding="utf-8"))
    assert metadata["synthetic"] is True
    assert metadata["example_prediction"]["calibration_status"] == "calibrated"
    assert len((output / "labels.jsonl").read_text(encoding="utf-8").splitlines()) == 120
    capsys.readouterr()
    assert (
        cli.main(
            [
                "judge",
                "--question",
                str(output / "question.json"),
                "--model",
                str(output / "judge.joblib"),
                "--text",
                "公告披露归母净利润同比增长，公司业绩改善。",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["calibration_status"] == "calibrated"
    assert set(result["distribution"]) == {"positive", "negative", "neutral"}
    assert sum(result["distribution"].values()) == pytest.approx(1)


def test_verify_audit_checks_real_chain_and_rejects_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "audit.jsonl"
    ledger = AuditLedger(path, run_id="cli-test", versions={"dataset": "fixture-v1"})
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append("decision", {"action": "ABSTAIN"}, generated_at=instant, data_cutoff=instant)
    assert cli.main(["verify-audit", "--input", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"valid": True, "events": 1}
    path.write_text(path.read_text(encoding="utf-8").replace("ABSTAIN", "LONG"), encoding="utf-8")
    assert cli.main(["verify-audit", "--input", str(path)]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "failed" and error["error_type"] == "ValueError"
    assert "mismatch" in error["reason"]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["unrecognized"],
        ["train", "--bars", "b.csv", "--windows", "w.json", "--horizon", "7"],
        ["fetch-market", "--asset", "SH.600000", "--start", "not-a-date", "--end", "2026-01-02"],
        ["judge", "--question", "q.json", "--text", "x"],
        ["judge", "--question", "q.json", "--text", "x", "--model", "m", "--laya-url", "http://x"],
    ],
)
def test_invalid_inputs_are_rejected_before_workflow_or_network(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(arguments)
    assert exit_info.value.code == 2


def test_missing_local_files_report_failure_without_creating_model(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    question = tmp_path / "question.json"
    question.write_text(
        json.dumps(
            {
                "id": "q",
                "type": "noul",
                "instructions": "判断披露内容是否明确。",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "judge",
                "--question",
                str(question),
                "--text",
                "测试",
                "--model",
                str(tmp_path / "absent.joblib"),
            ]
        )
        == 1
    )
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "failed" and error["error_type"] == "FileNotFoundError"
    assert not (tmp_path / "absent.joblib").exists()


def test_provider_failure_is_explicit_and_does_not_create_synthetic_bars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class OfflineFailureProvider:
        def market_bars(
            self,
            security: str,
            start_date: date,
            end_date: date,
            *,
            ingested_at: datetime | None = None,
        ) -> tuple[MarketBar, ...]:
            raise SourceFailure("baostock", "network", "controlled offline failure")

    monkeypatch.setattr(cli, "BaoStockProvider", OfflineFailureProvider)
    output = tmp_path / "market"
    assert (
        cli.main(
            [
                "fetch-market",
                "--asset",
                "SH.600000",
                "--start",
                "2026-01-01",
                "--end",
                "2026-01-02",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "failed" and "controlled offline failure" in error["reason"]
    assert not output.exists()


def test_naive_analysis_time_fails_with_explicit_error_and_no_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "analysis"
    assert (
        cli.main(
            [
                "analyze",
                "--database",
                "sqlite+pysqlite:///:memory:",
                "--asset",
                "SH.600000",
                "--cutoff",
                "2026-01-01T18:00:00",
                "--decision-at",
                "2026-01-01T18:15:00",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "failed" and "timezone" in error["reason"]
    assert not output.exists()


def test_analysis_cli_records_actual_run_and_artifact_hashes(tmp_path):
    from ashare_agent.audit import verify_ledger

    output = tmp_path / "analysis"
    assert (
        cli.main(
            [
                "analyze",
                "--database",
                "sqlite+pysqlite:///:memory:",
                "--asset",
                "SH.600000",
                "--cutoff",
                "2024-01-02T18:00:00+08:00",
                "--decision-at",
                "2024-01-02T18:15:00+08:00",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    events = verify_ledger(output / "audit.jsonl")
    assert events[0]["phase"] == "graph_features"
    assert events[-1]["phase"] == "analysis_artifacts"
    assert set(events[-1]["payload"]["output_sha256"]) == {
        "analysis.json",
        "raw.jsonl",
        "report.md",
    }
    assert events[-1]["payload"]["executed_at"] > events[0]["generated_at"]
