"""§6.3 调参的样本内扫描（只看样本内区间，不碰样本外）。

对每个策略：从上一轮 ±20% 的样本内敏感性结果里挑「期望 R 最高」的那一档方向，
再往该方向多走 1–2 档；对 panic_rebound 额外细化 DROP_MAX 的邻档（稳定性检查）。
结果写入 reports/strategies/is_tuning_scan.json。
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
OUT = ROOT / "reports" / "strategies" / "is_tuning_scan.json"
LOG = ROOT / "logs" / "_is_scan.log"
CAPITAL = float(config.CAPITAL)

# 上一轮 ±20% 报告里「样本内期望 R 最高」的方向（(策略, 参数, 方向)）
DIRECTIONS: dict[str, tuple[str, str]] = {
    "vcp": ("DECAY_MAX", "up"),
    "fb_relay": ("BAD_BOARD", "down"),
    "zt_pullback": ("TIME_STOP", "up"),
    "momentum_pullback": ("TRAIL_MA", "up"),
    "box_breakout": ("BOX_DAYS", "up"),
    "panic_rebound": ("DROP_MAX", "down"),
    "breakout20": ("EXIT_DAYS", "down"),
}
# panic_rebound：DROP_MAX 的细化网格（含候选值的 ±20% 邻档，用于稳定性检查）
EXTRA: dict[str, tuple[str, list[float]]] = {
    "panic_rebound": ("DROP_MAX", [-0.06, -0.09, -0.096, -0.12, -0.144]),
}


def main() -> int:
    split = sv.load_split()
    oos_start = int(split["oos_start"])
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    start = int(panel.dates[0])
    end = oos_start  # 样本内 = [start, oos_start)
    bp = sv.validation_params(config.BACKTEST, 1.0)
    result: dict[str, dict] = {}
    with LOG.open("a", encoding="utf-8") as log:
        def emit(text: str) -> None:
            log.write(text + "\n")
            log.flush()

        emit(f"=== is scan start {time.strftime('%Y-%m-%d %H:%M:%S')} is=[{start}, {end})")
        for name in strategies.STRATEGY_NAMES:
            base_params = strategies.get_strategy(name).params
            param, direction = DIRECTIONS[name]
            base_value = getattr(base_params, param)
            values = [base_value]
            factor = 1.2 if direction == "up" else 0.8
            for step in (2, 3):
                values.append(_scale(base_value, factor, step))
            if name in EXTRA:
                values = [base_value] + list(EXTRA[name][1])
            rows = []
            for value in values:
                value = _cast(base_value, value)
                if value == base_value:
                    continue
                try:
                    changed = dataclasses.replace(base_params, **{param: value})
                    res = sv.run_backtest(name, panel, start, end, bp, CAPITAL, True, params=changed)
                    s = res.summary
                    row = {"param": param, "value": value, "n_trades": int(s["n_trades"]),
                           "expectancy_r": float(s["expectancy_r"]), "profit_factor": float(s["profit_factor"]),
                           "max_drawdown": float(s["max_drawdown"])}
                    del res
                except Exception as exc:  # noqa: BLE001 - 非法参数只记录
                    row = {"param": param, "value": value, "error": str(exc)[:120]}
                ve._trim_memory()
                rows.append(row)
                emit(f"{name} {json.dumps(row, ensure_ascii=False)}")
            result[name] = {"param": param, "base": base_value, "direction": direction, "rows": rows}
            OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        emit(f"=== is scan done {time.strftime('%Y-%m-%d %H:%M:%S')}")
    return 0


def _scale(base: float, factor: float, step: int):
    return base * (factor ** step)


def _cast(base, value):
    return type(base)(round(value)) if isinstance(base, int) else float(value)


if __name__ == "__main__":
    raise SystemExit(main())
