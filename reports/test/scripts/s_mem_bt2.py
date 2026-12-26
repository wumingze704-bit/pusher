"""按 main.py 的真实顺序量回测峰值内存：load_panel → backtest() → audit_trades()（T12-1 预算 480MB）。"""
from __future__ import annotations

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
sp, rp, bp = config.STRATEGY, config.RISK, config.BACKTEST
panel = dm.load_panel(n_bars=int(sp.RETENTION_BARS), end_date=20261225)
mark("panel_loaded")
t0 = time.perf_counter()
res = ve.backtest(panel, 20211102, 20261225, sp, rp, bp, float(config.CAPITAL), True)
bt_seconds = time.perf_counter() - t0
mark("backtest")
audit = ve.audit_trades(res, panel, sp, rp, bp)
mark("audit")
print("JSON_RESULT " + json.dumps({"marks": marks, "audit_ok": audit.get("ok"), "trades": len(res.trades),
                                  "backtest_seconds": round(bt_seconds, 2)}))
