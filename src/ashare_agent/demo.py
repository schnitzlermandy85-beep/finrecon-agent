"""Deterministic synthetic integration data, explicitly not a financial benchmark."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ashare_agent import __version__
from ashare_agent.audit import AuditLedger, verify_ledger
from ashare_agent.backtest import run_backtest
from ashare_agent.data import RawStore, make_raw_document
from ashare_agent.domain import SHANGHAI, RawDocument, ReplayMode
from ashare_agent.evidence import extract_claims
from ashare_agent.models import (
    TemporalWindows,
    attach_fundamentals,
    fit_walk_forward,
    fundamental_feature_columns,
    probability_metrics,
)
from ashare_agent.workflow import Budget, analyze_snapshot


def synthetic_bars(*, seed: int = 42, sessions: int = 780, assets: int = 6) -> pd.DataFrame:
    if sessions < 300 or not 1 <= assets <= 20:
        raise ValueError("Demo needs at least 300 synthetic sessions and 1..20 assets")
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-08-29", periods=sessions)
    records: list[dict[str, Any]] = []
    market = rng.normal(0.0001, 0.008, sessions)
    for index in range(assets):
        price = 10.0 + index * 4
        previous_return = 0.0
        for day, stamp in enumerate(dates):
            # Synthetic process has mild autocorrelation; no future input features.
            opening = price * np.exp(rng.normal(0, 0.003))
            change = 0.18 * previous_return + market[day] + rng.normal(0.0001, 0.012)
            close = opening * np.exp(np.clip(change, -0.08, 0.08))
            records.append(
                {
                    "date": stamp,
                    "asset_id": f"SH.{600001 + index}",
                    "open": opening,
                    "high": max(opening, close) * 1.005,
                    "low": min(opening, close) * 0.995,
                    "close": close,
                    "volume": int(rng.integers(2000000, 10000000)),
                    "amount": close * 5000000,
                    "suspended": False,
                    "eligible": True,
                    "synthetic": True,
                }
            )
            price, previous_return = close, change
    return pd.DataFrame(records).sort_values(["date", "asset_id"]).reset_index(drop=True)


def write_synthetic_archive(
    store: RawStore, frame: pd.DataFrame, *, version: str = "synthetic-v2"
) -> None:
    for asset, group in frame.groupby("asset_id", sort=True):
        asset_name = str(asset)
        for index, row in enumerate(group.iloc[::40].to_dict("records")):
            stamp = pd.Timestamp(row["date"]).to_pydatetime().replace(tzinfo=SHANGHAI, hour=17)
            reporting_period = pd.Period(stamp.date(), freq="Q") - 1
            content = (
                f"{reporting_period.year}年第{reporting_period.quarter}季度"
                f"营业收入{10 + index}亿元，"
                f"营业成本{6 + index * 0.6:.1f}亿元，归母净利润{0.8 + index * 0.05:.2f}亿元；"
                "公司公告合同金额2亿元。"
            )
            document = make_raw_document(
                source_id="synthetic_issuer",
                source_record_id=f"{asset_name}:{reporting_period}",
                record_version=index + 1,
                source_group_id=f"synthetic_origin:{asset_name}:{reporting_period}",
                asset_ids=(asset_name,),
                event_type="financial",
                content=content,
                source_uri=f"synthetic://{asset_name}/{index}",
                published_at=stamp,
                available_at=stamp,
                ingested_at=stamp + timedelta(minutes=3),
            )
            store.append(document, version)


def run_demo(output: Path, *, seed: int = 42, sessions: int = 780) -> dict[str, Any]:
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use an empty output directory to preserve prior audit results")
    output.mkdir(parents=True, exist_ok=True)
    bars = synthetic_bars(seed=seed, sessions=sessions)
    bars.to_csv(output / "bars.csv", index=False, encoding="utf-8")
    store = RawStore(f"sqlite+pysqlite:///{(output / 'archive.db').resolve().as_posix()}")
    write_synthetic_archive(store, bars)
    dates = sorted(bars["date"].unique())
    as_of = pd.Timestamp(dates[-1]).to_pydatetime().replace(tzinfo=SHANGHAI, hour=18)
    ledger = AuditLedger(
        output / "audit.jsonl",
        run_id=f"synthetic-{seed}",
        versions={
            "code": __version__,
            "data": "synthetic-v2",
            "configuration": f"demo-seed-{seed}",
            "rules": "mainboard-research-v1",
        },
    )
    analyses = []
    for asset in sorted(bars["asset_id"].unique()):
        analysis = analyze_snapshot(
            store,
            asset,
            data_cutoff=as_of,
            decision_at=as_of + timedelta(minutes=15),
            dataset_version="synthetic-v2",
            ledger=ledger,
            budget=Budget(max_steps=100),
        )
        analyses.append(analysis)
        (output / f"evidence-{asset}.md").write_text(analysis.report, encoding="utf-8")
        (output / f"proof-graph-{asset}.json").write_text(
            json.dumps(analysis.graph.export_snapshot(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    store.export_jsonl(output / "raw.jsonl", "synthetic-v2")
    documents = tuple(
        RawDocument.model_validate_json(line)
        for line in (output / "raw.jsonl").read_text(encoding="utf-8").splitlines()
    )
    fundamental_predicates = ("revenue", "operating_cost", "net_profit_parent")
    bars = attach_fundamentals(bars, documents, predicates=fundamental_predicates)
    fundamental_columns = fundamental_feature_columns(fundamental_predicates)
    (output / "fundamental-provenance.json").write_text(
        json.dumps(bars.attrs["fundamental_contract"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    bars.attrs.clear()  # Provenance is persisted; keep it out of repeated numeric slices.
    # Use causal graph covariates obtained only from documents available at each session.
    # Uncalibrated fixture claims contribute unknown coverage, never invented truth probabilities.
    vectors: dict[tuple[str, str], tuple[float, ...]] = {}
    from ashare_agent.reasoning import (
        ReasoningGraph,
        financial_margin_rule,
        install_rule,
        order_conversion_rule,
    )

    for asset in sorted(bars["asset_id"].unique()):
        for date_stamp in dates:
            graph = ReasoningGraph()
            cutoff = pd.Timestamp(date_stamp).to_pydatetime().replace(tzinfo=SHANGHAI, hour=18)
            snapshot = store.load_snapshot(asset, cutoff, ReplayMode.PUBLIC, "synthetic-v2")
            period = cutoff.date().isoformat()
            for doc in snapshot.documents:
                claims = extract_claims(doc, generated_at=cutoff, asset_id=asset)
                for claim in claims:
                    graph.add_claim(claim)
                mapping = {claim.predicate: claim for claim in claims}
                if "revenue" in mapping and "operating_cost" in mapping:
                    install_rule(
                        graph,
                        financial_margin_rule(
                            mapping["revenue"],
                            mapping["operating_cost"],
                            horizon=20,
                            forecast_period=period,
                            available_at=cutoff,
                        ),
                    )
                for claim in claims:
                    if claim.predicate == "contract_value":
                        install_rule(
                            graph,
                            order_conversion_rule(
                                claim,
                                horizon=20,
                                forecast_period=period,
                                available_at=cutoff,
                            ),
                        )
            vectors[(str(asset), pd.Timestamp(date_stamp).date().isoformat())] = graph.features(
                asset_id=asset, horizon=20, as_of=cutoff, period=period
            ).vector
    for feature_index in range(8):
        bars[f"graph_{feature_index}"] = [
            vectors[(str(row["asset_id"]), pd.Timestamp(row["date"]).date().isoformat())][
                feature_index
            ]
            for row in bars.to_dict("records")
        ]
    n_dates = len(dates)
    windows = TemporalWindows(
        train_start=pd.Timestamp(dates[0]),
        fusion_start=pd.Timestamp(dates[int(n_dates * 0.40)]),
        calibration_start=pd.Timestamp(dates[int(n_dates * 0.66)]),
        test_start=pd.Timestamp(dates[int(n_dates * 0.82)]),
        test_end=pd.Timestamp(dates[-1]) + pd.Timedelta(days=1),
    )
    bars.to_csv(output / "prepared-features.csv", index=False)
    (output / "windows.json").write_text(
        json.dumps({key: str(value.date()) for key, value in asdict(windows).items()}, indent=2),
        encoding="utf-8",
    )
    all_predictions = []
    experiments: dict[str, Any] = {}
    for horizon in (5, 20, 60):
        graph_columns = tuple(f"graph_{index}" for index in range(8)) if horizon == 20 else ()
        result = fit_walk_forward(
            bars,
            horizon,
            windows=windows,
            graph_columns=graph_columns,
            fundamental_columns=fundamental_columns,
        )
        result.predictions.to_csv(output / f"predictions-{horizon}.csv", index=False)
        result.model.save(output / f"forecast-{horizon}.joblib")
        prediction = result.predictions.copy()
        prediction["horizon"] = horizon
        if graph_columns:
            prediction["evidence_tier"] = "hypothetical"
        all_predictions.append(prediction)
        mature = prediction.loc[prediction["label"].notna() & prediction["p_final"].notna()]
        experiments[str(horizon)] = {
            "scored_rows": len(mature),
            "predicted_rows": len(prediction),
            "metadata": result.metadata,
            "quant_raw": probability_metrics(mature["label"].tolist(), mature["p_quant"].tolist()),
            "quant_calibrated": probability_metrics(
                mature["label"].tolist(), mature["p_quant_calibrated"].tolist()
            ),
            "fusion": probability_metrics(mature["label"].tolist(), mature["p_final"].tolist()),
        }
    pd.concat(all_predictions).to_csv(output / "predictions.csv", index=False)
    decision_predictions = all_predictions[1]
    test_start = pd.Timestamp(decision_predictions["date"].min())
    test_bars = bars.loc[pd.to_datetime(bars["date"]) >= test_start]
    backtest = run_backtest(test_bars, decision_predictions)
    baseline_result = fit_walk_forward(bars, 20, windows=windows)
    baseline_result.model.save(output / "forecast-price-only-20.joblib")
    baseline_pred = baseline_result.predictions.copy()
    baseline_pred["p_final"] = baseline_pred["p_quant_calibrated"]
    baseline_pred["decision_basis"] = "quantitative"
    baseline_pred.to_csv(output / "predictions-price-only-20.csv", index=False)
    baseline = run_backtest(test_bars, baseline_pred)
    fundamental_pred = decision_predictions.copy()
    fundamental_pred["p_final"] = fundamental_pred["p_quant_calibrated"]
    fundamental_pred["decision_basis"] = "quantitative"
    fundamental_pred = fundamental_pred.drop(columns=["evidence_tier"], errors="ignore")
    fundamental_backtest = run_backtest(test_bars, fundamental_pred)
    mature_baseline = baseline_pred.loc[baseline_pred["label"].notna()]
    backtest.equity.to_csv(output / "equity.csv", index=False)
    baseline.equity.to_csv(output / "equity-price-only.csv", index=False)
    fundamental_backtest.equity.to_csv(output / "equity-fundamental-quant.csv", index=False)
    (output / "orders.json").write_text(
        json.dumps(
            [asdict(order) for order in backtest.orders], ensure_ascii=False, indent=2, default=str
        ),
        encoding="utf-8",
    )
    for name, portfolio_result in (
        ("price-only", baseline),
        ("fundamental-quant", fundamental_backtest),
    ):
        (output / f"orders-{name}.json").write_text(
            json.dumps(
                [asdict(order) for order in portfolio_result.orders],
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
    bars_hash = hashlib.sha256((output / "bars.csv").read_bytes()).hexdigest()
    summary: dict[str, Any] = {
        "synthetic": True,
        "seed": seed,
        "code_version": __version__,
        "bars_sha256": bars_hash,
        "row_count": len(bars),
        "sessions": n_dates,
        "assets": bars["asset_id"].nunique(),
        "artifact_hashes": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.iterdir())
            if path.suffix in {".joblib", ".csv", ".jsonl"} and path.name != "audit.jsonl"
        },
        "experiments": experiments,
        "portfolio_fusion": backtest.metrics,
        "portfolio_quant": baseline.metrics,
        "portfolio_fundamental_quant": fundamental_backtest.metrics,
        "price_only_20": {
            "metadata": baseline_result.metadata,
            "calibrated_metrics": probability_metrics(
                mature_baseline["label"].tolist(), mature_baseline["p_final"].tolist()
            ),
        },
        "facts_calibrated": False,
        "limitations": [
            "Synthetic calendar and prices; not investment performance evidence",
            "Uncalibrated claims remain hypothetical",
            "Evidence-fusion portfolio cannot open positions without assessed usable claims",
            "Laya weights not loaded in this demo",
        ],
    }
    ledger.append(
        "training_and_backtest",
        summary,
        generated_at=as_of + timedelta(minutes=15),
        data_cutoff=as_of,
    )
    summary["audit_events"] = len(verify_ledger(output / "audit.jsonl"))
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str, allow_nan=False),
        encoding="utf-8",
    )
    (output / "report.md").write_text(
        "# 可复现的合成数据集成实验\n\n"
        "此结果验证数据、证据、训练、校准、执行与审计能够连接；不证明真实市场预测能力。\n\n"
        + "| 周期 | 基础模型校准后Brier | 融合模型校准后Brier |\n|---|---|---|\n"
        + "\n".join(
            f"| {h} | {item['quant_calibrated']['brier']:.6f} | {item['fusion']['brier']:.6f} |"
            for h, item in experiments.items()
        )
        + "\n\n完整训练边界、订单、账务和版本见summary.json、predictions.csv、"
        "orders.json和audit.jsonl。\n",
        encoding="utf-8",
    )
    (output / "manifest.json").write_text(
        json.dumps(
            {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(output.iterdir())
                if path.is_file()
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    store.close()
    return summary
