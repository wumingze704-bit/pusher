"""复现 compute_features 的各步，定位峰值（D-06）。"""
from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402

marks: list[tuple[str, float]] = []


def mark(name: str) -> None:
    marks.append((name, round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)))


sp = config.STRATEGY
panel = dm.load_panel(n_bars=int(sp.RETENTION_BARS), end_date=20261225)
mark("panel")
close = np.asarray(panel.close, dtype=np.float32)
high = np.asarray(panel.high, dtype=np.float32)
low = np.asarray(panel.low, dtype=np.float32)
volume = np.asarray(panel.volume, dtype=np.float32)
amount = np.asarray(panel.amount, dtype=np.float32)
traded = np.asarray(panel.traded, dtype=bool)
is_st = np.asarray(panel.is_st, dtype=bool)
listed = np.asarray(panel.listed_days)
codes = np.asarray(panel.codes)
with np.errstate(divide="ignore", invalid="ignore"):
    ma50 = ve._rolling_mean(close, sp.MA_FAST)
    mark("ma50")
    ma200 = ve._rolling_mean(close, sp.MA_SLOW)
    mark("ma200")
    ma_trend = ve._ma_trend(close, ma50, ma200, sp)
    mark("ma_trend")
    tr = ve._true_range(high, low, close)
    mark("tr")
    atr50_pct = ve._atr_pct(tr, sp.ATR_LONG, close)
    mark("atr50")
    atr_ratio = ve._atr_ratio(tr, sp.ATR_SHORT, sp.ATR_LONG)
    mark("atr_ratio")
    atr20_pct = ve._atr_pct(tr, 20, close)
    mark("atr20")
    del tr
    vol_ratio = ve._vol_ratio(volume, sp)
    mark("vol_ratio")
    eligible = ve._eligible(codes, traded, is_st, listed, sp)
    mark("eligible")
    rs = ve._rs_raw(close, sp.RS_WEIGHTS)
    mark("rs_raw")
    rs_pct = ve._rs_percentile(rs, eligible)
    mark("rs_pct")
    del rs
    traded_60 = ve._traded_all(traded, int(sp.SUSPEND_LOOKBACK))
    mark("traded_60")
    clean = ve._yizi_clean(np.asarray(panel.lim, dtype=np.uint8), int(sp.YIZI_LOOKBACK))
    mark("clean")
    range_52w = ve._range_52w(close, high, low, sp)
    mark("range_52w")
    liquid = ve._liquidity(amount, np.asarray(panel.close_raw), sp)
    mark("liquid")
print("JSON_RESULT " + json.dumps({"marks": marks}))
