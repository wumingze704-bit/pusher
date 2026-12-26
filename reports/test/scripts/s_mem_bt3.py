"""回测内部各阶段的内存峰值（定位 D-06 的剩余峰值）。"""
from __future__ import annotations

import json
import resource
import sys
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
cap = float(config.CAPITAL)
panel = dm.load_panel(n_bars=int(sp.RETENTION_BARS), end_date=20261225)
mark("panel")
feats = ve.compute_features(panel, sp)
mark("features")
i0, i1 = ve._resolve_range(panel, 20211102, 20261225)
signals = ve._make_signals(panel, feats, sp, rp, bp, i0, i1, cap)
mark("signals")
states = ve.market_regime(panel, feats, sp, rp, bp, i0, i1 - 1)
mark("regime")
del feats
mark("del_feats")
shadow = ve._shadow_frame(panel, signals, sp, rp, bp)
mark("shadow")
trades, equity, skipped, zero = ve._run_portfolio(panel, signals, states, i0, i1, sp, rp, bp, cap)
mark("portfolio")
summary = ve._build_summary(trades, equity, shadow, skipped, zero, cap, states, i0, i1)
mark("summary")
print("JSON_RESULT " + json.dumps({"marks": marks, "n_signals": int(len(signals))}))
