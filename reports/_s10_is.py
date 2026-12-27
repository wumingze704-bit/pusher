"""S10 低换手趋势：样本内试跑（需要 turn）。"""

from __future__ import annotations

import dataclasses
import json

import config
import data_manager as dm
import vcp_engine as ve
from strategies import low_turn_trend as ltt
from strategies import validation as sv

CAPITAL = float(config.CAPITAL)

VARIANTS = {
    "base": {},
    "tight_turn_06": {"TURN_RATIO_MAX": 0.6},
}


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), with_extras=True)
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    out = {}
    for tag, overrides in VARIANTS.items():
        params = dataclasses.replace(ltt.PARAMS, **overrides)
        res = sv.run_backtest("low_turn_trend", panel, start, end, bp, CAPITAL, False, params=params)
        s = res.summary
        out[tag] = {
            key: s.get(key) for key in (
                "n_signals", "n_signals_filled", "n_trades", "win_rate", "expectancy_r", "profit_factor",
                "max_drawdown", "avg_hold_days", "exit_reasons", "signal_stats",
            )
        }
        del res
        ve._trim_memory()
        with open("logs/_s10_is.json", "w", encoding="utf-8") as handle:
            json.dump(out, handle, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
