"""逐步复现 load_panel(n_bars=400) 的内存峰值，定位内存消耗点（T04-1 辅助）。"""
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

marks: list[tuple[str, float]] = []


def mark(name: str) -> None:
    marks.append((name, round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)))


mark("start")
n_bars = 400
hist = dm.read_daily(columns=["code", "date", "close", "preclose"])
h_codes = hist.column("code").to_numpy(zero_copy_only=False)
h_dates = hist.column("date").to_numpy(zero_copy_only=False)
h_close = hist.column("close").to_numpy(zero_copy_only=False)
h_pre = hist.column("preclose").to_numpy(zero_copy_only=False)
del hist
mark("read4cols")
data_dates = np.unique(h_dates)
mark("unique_dates")
anomalies = dm.find_g_anomalies(h_codes, h_close, h_pre)
mark("anomalies")
cal = dm._load_calendar()
dates = dm._panel_dates(data_dates, cal, None, n_bars)
d0, d1 = int(dates[0]), int(dates[-1])
rows = np.flatnonzero((h_dates >= d0) & (h_dates <= d1))
mark("rows_mask")
g_all = dm.compute_g(h_codes, h_close, h_pre, dm.read_gbase())
mark("compute_g")
starts_all, _ = dm._code_runs(h_codes)
first_dates = {int(c): int(d) for c, d in zip(h_codes[starts_all], h_dates[starts_all])}
r_codes = h_codes[rows]
r_dates = h_dates[rows]
r_close = h_close[rows]
r_pre = h_pre[rows]
r_g = g_all[rows]
del g_all
mark("subsets")
other = dm.read_daily(columns=list(dm._PANEL_OTHER_COLUMNS), date_from=d0, date_to=d1)
r_open = other.column("open").to_numpy(zero_copy_only=False)
r_high = other.column("high").to_numpy(zero_copy_only=False)
r_low = other.column("low").to_numpy(zero_copy_only=False)
r_vol = other.column("volume").to_numpy(zero_copy_only=False)
r_amt = other.column("amount").to_numpy(zero_copy_only=False)
r_st = other.column("is_st").to_numpy(zero_copy_only=False)
other = None
mark("read_other")
codes = np.unique(r_codes).astype(np.int32)
T, N = dates.size, codes.size
ti = np.searchsorted(dates, r_dates)
cj = np.searchsorted(codes, r_codes)
wide: dict[str, np.ndarray] = {}
with np.errstate(divide="ignore", invalid="ignore"):
    for name, raw in (("open", r_open), ("high", r_high), ("low", r_low), ("close", r_close)):
        buf = np.full((T, N), np.nan, dtype=np.float32)
        buf[ti, cj] = (raw.astype(np.float64) * r_g / 100.0).astype(np.float32)
        wide[name] = buf
mark("wide_ohlc")
mark("wide_ohlc")
volume = np.zeros((T, N), dtype=np.float32)
volume[ti, cj] = (r_vol.astype(np.float64) / r_g).astype(np.float32)
amount = np.zeros((T, N), dtype=np.float32)
amount[ti, cj] = r_amt.astype(np.float32)
g = np.ones((T, N), dtype=np.float64)
g[ti, cj] = r_g
close_raw = np.zeros((T, N), dtype=np.int32)
close_raw[ti, cj] = r_close
preclose_raw = np.zeros((T, N), dtype=np.int32)
preclose_raw[ti, cj] = r_pre
lim = np.zeros((T, N), dtype=np.uint8)
lim[ti, cj] = dm._lim_bits(r_high, r_low, r_close, r_pre, int(config.RISK.LIMIT_PCT))
mark("other_wide")
traded = np.zeros((T, N), dtype=bool)
traded[ti, cj] = True
is_st = np.zeros((T, N), dtype=bool)
is_st[ti, cj] = r_st != 0
mark("traded")
listed = dm._panel_listed_days(dates, codes, cal, dm._load_meta(), first_dates, data_dates)
mark("listed_days")
out = {"marks": marks, "T": T, "N": N, "rss_mb": marks[-1][1]}
print("JSON_RESULT " + json.dumps(out, ensure_ascii=False))
