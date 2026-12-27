"""S9 行业动量：收紧筛选后的样本内对照（只看样本内）。"""

from __future__ import annotations

import dataclasses
import json

import config
import data_manager as dm
import vcp_engine as ve
from strategies import industry_momentum as im
from strategies import validation as sv

CAPITAL = float(config.CAPITAL)

VARIANTS = {
    "dip_ind90_rs85": dict(ENTRY_MODE="dip_below", IND_PCT_MIN=90.0, RS_MIN_PCT=85.0),
    "brk_ind90_rs85": dict(ENTRY_MODE="break_above", IND_PCT_MIN=90.0, RS_MIN_PCT=85.0),
}


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), with_extras=True)
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    out = {}
    for tag, overrides in VARIANTS.items():
        params = dataclasses.replace(im.PARAMS, **overrides)
        res = sv.run_backtest("industry_momentum", panel, start, end, bp, CAPITAL, False, params=params)
        s = res.summary
        out[tag] = {
            key: s.get(key) for key in (
                "n_signals", "n_signals_filled", "n_trades", "win_rate", "expectancy_r", "profit_factor",
                "max_drawdown", "avg_hold_days", "exit_reasons", "signal_stats",
            )
        }
        del res
        ve._trim_memory()
        with open("logs/_s9_sweep2.json", "w", encoding="utf-8") as handle:
            json.dump(out, handle, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
