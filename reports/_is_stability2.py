"""§6.3 稳定区间检查（续）：候选值与其 ±20% 邻档（只看样本内）。"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path

import config
import data_manager as dm
import strategies
import vcp_engine as ve
from strategies import validation as sv

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "strategies" / "is_tuning_stability2.json"
LOG = ROOT / "logs" / "_is_stability2.log"
CAPITAL = float(config.CAPITAL)

GRIDS: dict[str, tuple[str, list[float]]] = {
    "panic_rebound": ("DROP_MAX", [-0.08, -0.10, -0.12]),
    "zt_pullback": ("VOL_RATIO_MAX", [0.2304, 0.288, 0.3456]),
}


def main() -> int:
    oos_start = int(sv.load_split()["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    result: dict[str, list] = {}
    with LOG.open("a", encoding="utf-8") as log:
        log.write(f"=== stability2 start {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        for name, (param, values) in GRIDS.items():
            base_params = strategies.get_strategy(name).params
            rows = []
            for value in values:
                changed = dataclasses.replace(base_params, **{param: float(value)})
                res = sv.run_backtest(name, panel, start, end, bp, CAPITAL, True, params=changed)
                s = res.summary
                row = {"param": param, "value": value, "n_trades": int(s["n_trades"]),
                       "expectancy_r": float(s["expectancy_r"]), "profit_factor": float(s["profit_factor"])}
                del res
                ve._trim_memory()
                rows.append(row)
                log.write(f"{name} {json.dumps(row, ensure_ascii=False)}\n")
                log.flush()
            result[name] = rows
            OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        log.write(f"=== stability2 done {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
