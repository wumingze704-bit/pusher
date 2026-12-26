"""§6.3 的外圈扫描：所有策略的全部 key_params 各取 ±40% 一档（仍只看样本内）。

结果写入 reports/strategies/is_tuning_scan_outer.json。
"""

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
OUT = ROOT / "reports" / "strategies" / "is_tuning_scan_outer.json"
LOG = ROOT / "logs" / "_is_scan2.log"
FACTORS = (0.6, 1.4)  # ±40%（±20% 已经由 strategy-validate 的敏感性表给出）
CAPITAL = float(config.CAPITAL)


def _cast(base, value):
    return type(base)(round(value)) if isinstance(base, int) else float(value)


def main() -> int:
    split = sv.load_split()
    oos_start = int(split["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start, end = int(panel.dates[0]), oos_start
    bp = sv.validation_params(config.BACKTEST, 1.0)
    result: dict[str, list] = {}
    with LOG.open("a", encoding="utf-8") as log:
        log.write(f"=== outer scan start {time.strftime('%Y-%m-%d %H:%M:%S')} is=[{start}, {end})\n")
        log.flush()
        for name in strategies.STRATEGY_NAMES:
            base_params = strategies.get_strategy(name).params
            rows = []
            for param in strategies.allowed_params(name):
                base_value = getattr(base_params, param)
                for factor in FACTORS:
                    value = _cast(base_value, float(base_value) * factor)
                    if value == base_value:
                        continue
                    try:
                        changed = dataclasses.replace(base_params, **{param: value})
                        res = sv.run_backtest(name, panel, start, end, bp, CAPITAL, True, params=changed)
                        s = res.summary
                        row = {"param": param, "factor": factor, "value": value,
                               "n_trades": int(s["n_trades"]), "expectancy_r": float(s["expectancy_r"]),
                               "profit_factor": float(s["profit_factor"]),
                               "max_drawdown": float(s["max_drawdown"])}
                        del res
                    except Exception as exc:  # noqa: BLE001
                        row = {"param": param, "factor": factor, "value": value, "error": str(exc)[:120]}
                    ve._trim_memory()
                    rows.append(row)
                    log.write(f"{name} {json.dumps(row, ensure_ascii=False)}\n")
                    log.flush()
            result[name] = rows
            OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        log.write(f"=== outer scan done {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
