"""§6.3 版本 3 候选的稳定区间检查（样本内；基准 = DROP_MAX −0.10）。"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import config
import data_manager as dm
import strategies
import vcp_engine as ve
from strategies import validation as sv

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "strategies" / "is_tuning_stability3.json"
LOG = ROOT / "logs" / "_is_stability3.log"
CAPITAL = float(config.CAPITAL)

GRIDS: list[tuple[str, list]] = [
    ("TAKE_PROFIT", [0.096, 0.12, 0.144]),
    ("TIME_STOP", [5, 6, 7]),
]


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    base_params = strategies.get_strategy("panic_rebound").params  # 已含 DROP_MAX −0.10
    rows = []
    with LOG.open("a", encoding="utf-8") as log:
        for param, values in GRIDS:
            for value in values:
                cast = type(getattr(base_params, param))(value)
                changed = dataclasses.replace(base_params, **{param: cast})
                res = sv.run_backtest("panic_rebound", panel, start, end, bp, CAPITAL, True, params=changed)
                s = res.summary
                row = {"param": param, "value": cast, "n_trades": int(s["n_trades"]),
                       "expectancy_r": float(s["expectancy_r"]), "profit_factor": float(s["profit_factor"]),
                       "max_drawdown": float(s["max_drawdown"])}
                del res
                ve._trim_memory()
                rows.append(row)
                log.write(json.dumps(row, ensure_ascii=False) + "\n")
                log.flush()
    OUT.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
