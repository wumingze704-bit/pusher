"""S8 设计迭代：几组条件（都只看样本内，关闸跑，看 shadow 与组合结果）。"""

from __future__ import annotations

import dataclasses
import json

import config
import data_manager as dm
import vcp_engine as ve
from strategies import oversold_bounce as ob
from strategies import validation as sv

CAPITAL = float(config.CAPITAL)

BASE = dict(ENTRY_MODE="dip_below", DROP_MAX=-0.12, VOL_RATIO_MAX=0.8)
VARIANTS = {
    "H_tp05": {**BASE, "TAKE_PROFIT": 0.05},
    "I_tp12_t10": {**BASE, "TAKE_PROFIT": 0.12, "TIME_STOP": 10},
    "J_be20": {**BASE, "BREAKEVEN_R": 2.0},
    "K_notimeout": {**BASE, "TIME_STOP": 15, "BREAKEVEN_R": 1.5},
}


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    out = {}
    for tag, overrides in VARIANTS.items():
        params = dataclasses.replace(ob.PARAMS, **overrides)
        res = sv.run_backtest("oversold_bounce", panel, start, end, bp, CAPITAL, False, params=params)
        s = res.summary
        out[tag] = {
            key: s.get(key) for key in (
                "n_signals", "n_signals_filled", "n_trades", "win_rate", "expectancy_r", "profit_factor",
                "max_drawdown", "avg_hold_days", "signal_stats", "exit_reasons",
            )
        }
        del res
        ve._trim_memory()
        with open("logs/_s8_sweep.json", "w", encoding="utf-8") as handle:
            json.dump(out, handle, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
