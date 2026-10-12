"""Integration regressions discovered in independent implementation review."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ashare_agent import cli, demo
from ashare_agent.backtest import run_backtest
from ashare_agent.risk import TradeRule


def no_cost_rule() -> TradeRule:
    from decimal import Decimal

    return TradeRule(
        commission_rate=Decimal("0"),
        min_commission=Decimal("0"),
        sell_tax_rate=Decimal("0"),
        slippage_rate=Decimal("0"),
        participation_rate=Decimal("1"),
    )


def market(assets: tuple[str, ...], prices: tuple[float, ...]) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=len(prices))
    return pd.DataFrame(
        [
            {
                "date": day,
                "asset_id": asset,
                "open": price,
                "close": price,
                "volume": 1000000,
                "eligible": True,
                "suspended": False,
            }
            for day, price in zip(dates, prices, strict=True)
            for asset in assets
        ]
    )


def test_next_open_gap_cannot_create_and_fill_same_open_stop_decision() -> None:
    bars = market(("A",), (10.0, 10.0, 8.0))
    dates = sorted(bars["date"].unique())
    predictions = pd.DataFrame(
        [
            {"date": dates[0], "asset_id": "A", "p_final": 0.9},
            {"date": dates[1], "asset_id": "A", "p_final": 0.9},
        ]
    )
    result = run_backtest(bars, predictions, rules=[no_cost_rule()])
    # Day 2 close=10 has no stop; day 3 opening gap is observable only at execution.
    # A day 3 stop may inform day 4 orders, not an exit filled at that same day 3 open.
    assert not any(
        order.id == "2-A" and order.side == "sell" and order.filled_quantity > 0
        for order in result.orders
    )


def test_blocked_exit_does_not_free_actual_slots_or_exposure() -> None:
    bars = market(("A", "B", "C", "D", "E"), (10.0, 10.0, 10.0))
    dates = sorted(bars["date"].unique())
    bars.loc[(bars["date"] == dates[2]) & (bars["asset_id"] == "A"), "limit_down"] = 10.0
    rows = [{"date": dates[0], "asset_id": asset, "p_final": 0.9} for asset in ("A", "B", "C", "D")]
    rows.extend(
        [
            {"date": dates[1], "asset_id": "A", "p_final": 0.1},
            {"date": dates[1], "asset_id": "E", "p_final": 0.99},
        ]
    )
    result = run_backtest(bars, pd.DataFrame(rows), rules=[no_cost_rule()])
    assert result.equity.iloc[-1]["exposure"] <= 0.80 + 1e-9
    assert not any(order.asset_id == "E" and order.filled_quantity > 0 for order in result.orders)


def test_cli_train_scores_only_mature_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SavedModel:
        def save(self, path: Path) -> None:
            path.write_bytes(b"test-artifact")

    predictions = pd.DataFrame(
        {
            "date": ["2024-01-02", "2024-01-03"],
            "asset_id": ["A", "A"],
            "p_quant": [0.8, 0.7],
            "p_final": [0.8, 0.7],
            "label": [1.0, np.nan],
            "status": ["OK", "OK"],
        }
    )
    result = SimpleNamespace(predictions=predictions, metadata={}, model=SavedModel())
    monkeypatch.setattr(cli, "fit_walk_forward", lambda *args, **kwargs: result)
    bars = tmp_path / "bars.csv"
    predictions.to_csv(bars, index=False)
    windows = tmp_path / "windows.json"
    windows.write_text(
        json.dumps(
            {
                "train_start": "2020-01-01",
                "fusion_start": "2021-01-01",
                "calibration_start": "2022-01-01",
                "test_start": "2023-01-01",
                "test_end": "2025-01-01",
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "train",
                "--bars",
                str(bars),
                "--windows",
                str(windows),
                "--output",
                str(tmp_path / "training"),
            ]
        )
        == 0
    )


def test_demo_graph_can_reach_training_with_multiple_document_periods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stop once graph preparation completes: this tests integration scopes, not training.
    fixture = demo.synthetic_bars(sessions=300, assets=1).iloc[:45].copy()
    monkeypatch.setattr(demo, "synthetic_bars", lambda **kwargs: fixture.copy())

    class ReachedTraining(RuntimeError):
        pass

    def stop_at_training(*args: object, **kwargs: object) -> None:
        raise ReachedTraining("graph preparation completed")

    monkeypatch.setattr(demo, "fit_walk_forward", stop_at_training)
    with pytest.raises(ReachedTraining, match="graph preparation completed"):
        demo.run_demo(tmp_path / "demo", sessions=300)
