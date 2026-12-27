"""S8 的样本内试跑：看信号量、期望 R、回撤（只看样本内）。"""

from __future__ import annotations

import json

import config
import data_manager as dm
import vcp_engine as ve
from strategies import validation as sv

CAPITAL = float(config.CAPITAL)


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    out = {}
    for regime_on in (True, False):
        res = sv.run_backtest("oversold_bounce", panel, start, end, bp, CAPITAL, regime_on)
        s = res.summary
        out[f"regime_{regime_on}"] = {
            key: s.get(key) for key in (
                "n_signals", "n_signals_filled", "n_trades", "win_rate", "expectancy_r", "profit_factor",
                "total_return", "max_drawdown", "avg_hold_days", "skipped", "exit_reasons", "signal_stats",
            )
        }
        del res
        ve._trim_memory()
    with open("logs/_s8_is.json", "w", encoding="utf-8") as handle:
        json.dump(out, handle, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
