"""A trained three-horizon integration and persisted audit/model round trip."""

import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from ashare_agent import demo
from ashare_agent.audit import verify_ledger
from ashare_agent.models import CalibratedForecast


def test_three_horizon_training_and_persisted_delivery(tmp_path, monkeypatch):
    original = demo.synthetic_bars
    monkeypatch.setattr(demo, "synthetic_bars", lambda **kwargs: original(**kwargs, assets=2))
    output = tmp_path / "complete"
    summary = demo.run_demo(output, sessions=780)
    assert summary["synthetic"] is True
    assert summary["row_count"] == 1560
    assert set(summary["experiments"]) == {"5", "20", "60"}
    assert all(
        item["scored_rows"] < item["predicted_rows"] for item in summary["experiments"].values()
    )
    # Uncalibrated evidence never authorizes new exposure, regardless of model probability.
    assert json.loads((output / "orders.json").read_text(encoding="utf-8")) == []
    assert summary["portfolio_fusion"]["transaction_cost"] == 0
    events = verify_ledger(output / "audit.jsonl")
    assert len(events) == summary["audit_events"]
    proof = json.loads((output / "proof-graph-SH.600001.json").read_text(encoding="utf-8"))
    identities = {
        item["id"] for kind in ("claims", "assumptions", "inferences") for item in proof[kind]
    }
    assert proof["steps"] and proof["assumptions"]
    for step in proof["steps"]:
        assert set(step["premises"]).issubset(identities)
        assert step["conclusion_id"] in identities and step["rule_version"]
    prepared = pd.read_csv(output / "prepared-features.csv")
    restored = CalibratedForecast.load(output / "forecast-20.joblib", trusted=True)
    predictions = restored.predict(prepared)
    predictions["date"] = predictions["date"].astype(str)
    persisted = pd.read_csv(output / "predictions-20.csv")
    matched = predictions.merge(persisted, on=["date", "asset_id"], suffixes=("_new", "_old"))
    assert len(matched) == len(persisted)
    np.testing.assert_allclose(matched["p_final_new"], matched["p_final_old"], atol=1e-14, rtol=0)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    for name, digest in manifest.items():
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == digest
    with pytest.raises(ValueError, match="empty output"):
        demo.run_demo(output)
