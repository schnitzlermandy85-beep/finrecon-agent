"""Prediction-to-position contract, independent of any model implementation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from .execution import Portfolio


@dataclass(frozen=True)
class RiskConfig:
    buy_probability: float = 0.60
    exit_probability: float = 0.48
    max_position: float = 0.20
    max_total_exposure: float = 0.80
    max_positions: int = 4
    max_drawdown: float = 0.15
    stop_loss: float = 0.10
    candidate_weight_cap: float = 0.05

    def __post_init__(self) -> None:
        values = (
            self.buy_probability,
            self.exit_probability,
            self.max_position,
            self.max_total_exposure,
            self.max_drawdown,
            self.stop_loss,
            self.candidate_weight_cap,
        )
        if not all(math.isfinite(value) and 0 < value <= 1 for value in values):
            raise ValueError("Risk parameters must be finite and in (0,1]")
        if self.exit_probability >= self.buy_probability or self.max_positions < 1:
            raise ValueError("Use hysteresis and a positive holding limit")


@dataclass(frozen=True)
class StrategySignal:
    asset_id: str
    probability: float | None
    status: str = "ok"
    evidence_tier: str = "accepted"
    eligible: bool = True

    def __post_init__(self) -> None:
        if self.probability is not None and (
            not math.isfinite(self.probability) or not 0 <= self.probability <= 1
        ):
            raise ValueError("Invalid forecast probability")


class Strategy:
    def __init__(self, config: RiskConfig | None = None) -> None:
        self.config = config or RiskConfig()

    def targets(
        self,
        signals: list[StrategySignal],
        portfolio: Portfolio,
        prices: dict[str, Decimal],
        *,
        peak_equity: Decimal,
    ) -> tuple[dict[str, float], list[str]]:
        equity = portfolio.equity(prices)
        if equity <= 0 or peak_equity <= 0:
            raise ValueError("Positive account value required")
        reasons: list[str] = []
        current = {
            asset: float(prices[asset] * pos.quantity / equity)
            for asset, pos in portfolio.positions.items()
            if pos.quantity
        }
        if float(1 - equity / peak_equity) >= self.config.max_drawdown:
            return {asset: 0.0 for asset in current}, ["maximum_drawdown"]
        by_asset = {signal.asset_id: signal for signal in signals}
        targets: dict[str, float] = {}
        for asset, weight in current.items():
            position = portfolio.positions[asset]
            signal = by_asset.get(asset)
            if prices[asset] <= position.average_cost * Decimal(str(1 - self.config.stop_loss)):
                targets[asset] = 0.0
                reasons.append(f"{asset}:stop_loss")
            elif signal is not None and not signal.eligible:
                targets[asset] = 0.0
                reasons.append(f"{asset}:universe_exit")
            elif (
                signal is not None
                and signal.status == "ok"
                and signal.probability is not None
                and signal.probability <= self.config.exit_probability
            ):
                targets[asset] = 0.0
                reasons.append(f"{asset}:forecast_exit")
            else:
                # ABSTAIN or missing data retains holdings without increasing exposure.
                targets[asset] = min(weight, self.config.max_position)
        candidates = sorted(
            (
                signal
                for signal in signals
                if signal.status == "ok"
                and signal.eligible
                and signal.evidence_tier in {"accepted", "candidate"}
                and signal.probability is not None
                and signal.probability >= self.config.buy_probability
            ),
            key=lambda signal: (-float(signal.probability or 0), signal.asset_id),
        )
        for signal in candidates:
            if signal.asset_id in targets and targets[signal.asset_id] == 0:
                continue  # risk exit cannot be undone by a bullish model in the same session
            slots = sum(weight > 0 for weight in targets.values())
            if signal.asset_id not in targets and slots >= self.config.max_positions:
                continue
            cap = (
                self.config.candidate_weight_cap
                if signal.evidence_tier == "candidate"
                else self.config.max_position
            )
            room = max(
                0.0,
                self.config.max_total_exposure
                - sum(weight for asset, weight in targets.items() if asset != signal.asset_id),
            )
            targets[signal.asset_id] = min(cap, room)
        exposure = sum(targets.values())
        if exposure > self.config.max_total_exposure:
            targets = {
                asset: weight * self.config.max_total_exposure / exposure
                for asset, weight in targets.items()
            }
            reasons.append("exposure_cap")
        return targets, reasons
