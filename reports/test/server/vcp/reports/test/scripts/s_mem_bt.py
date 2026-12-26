"""定位全区间回测的内存峰值（T12-1 的 480MB 预算）。"""
from __future__ import annotations

import gc
import json
import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402

marks: list[tuple[str, float]] = []


def mark(name: str) -> None:
    marks.append((name, round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)))


mark("start")
panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=20261225)
mark("panel_loaded")
feats = ve.compute_features(panel, config.STRATEGY)
mark("features")
i0, i1 = ve._resolve_range(panel, 20211102, 20261225)
res = ve._backtest_core(panel, feats, i0, i1, config.STRATEGY, config.RISK, config.BACKTEST, float(config.CAPITAL), True)
mark("backtest")
del feats
gc.collect()
audit = ve.audit_trades(res, panel, config.STRATEGY, config.RISK, config.BACKTEST)
mark("audit")
print("JSON_RESULT " + json.dumps({"marks": marks, "audit_ok": audit.get("ok"), "trades": len(res.trades)}))
