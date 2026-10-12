"""Verify the persisted forecasts and simulation outputs independently."""

import faulthandler
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from ashare_agent.audit import verify_ledger
from ashare_agent.backtest import run_backtest
from ashare_agent.models import CalibratedForecast

faulthandler.dump_traceback_later(45, repeat=True)
root = Path(sys.argv[1]).resolve()
bars = pd.read_csv(root / "prepared-features.csv")
for horizon in (5, 20, 60):
    model = CalibratedForecast.load(root / f"forecast-{horizon}.joblib", trusted=True)
    saved = pd.read_csv(root / f"predictions-{horizon}.csv")
    result = model.predict(bars)
    result["date"] = result["date"].astype(str)
    matched = result.merge(saved, on=["date", "asset_id"], suffixes=("_reloaded", "_saved"))
    assert len(matched) == len(saved)
    for column in ("p_quant", "p_quant_calibrated", "p_final"):
        np.testing.assert_allclose(
            matched[f"{column}_reloaded"], matched[f"{column}_saved"], rtol=0, atol=1e-14
        )
    print(f"model_{horizon}: {len(saved)} identical predictions", flush=True)
start = time.perf_counter()
price_only = pd.read_csv(root / "predictions-price-only-20.csv")
print("starting independent backtest", flush=True)
test_bars = bars[pd.to_datetime(bars["date"]) >= pd.to_datetime(price_only["date"]).min()]
backtest = run_backtest(test_bars, price_only)
assert (backtest.equity["cash"] >= 0).all()
assert (backtest.equity["exposure"] <= 1).all()
print(
    json.dumps({"backtest_seconds": time.perf_counter() - start, "metrics": backtest.metrics}),
    flush=True,
)
if (root / "manifest.json").exists():
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    for name, digest in manifest.items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
    print(f"manifest: {len(manifest)} verified artifacts", flush=True)
print(f"audit: {len(verify_ledger(root / 'audit.jsonl'))} verified events", flush=True)
