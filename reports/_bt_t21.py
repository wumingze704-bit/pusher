"""T21 的全区间回测（S9 / S10 闸门开·关 + 10 策略组合），进程内复用面板。

与 ``reports/_bt_all.py`` 写同样的 JSON 格式到 reports/strategies/backtest_runs/。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import config
import data_manager as dm
import vcp_engine as ve
from strategies import validation as sv

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "strategies" / "backtest_runs"
START, END = 20211103, 20261227
CAPITAL = float(config.CAPITAL)

KEEP = (
    "start", "end", "n_days", "n_signals", "n_signals_filled", "n_trades", "win_rate", "expectancy_r",
    "profit_factor", "payoff_ratio", "avg_win_pct", "avg_loss_pct", "total_return", "annual_return",
    "max_drawdown", "avg_hold_days", "exposure", "max_consec_losses", "total_fees", "total_pnl",
    "fee_to_pnl_ratio", "final_equity", "initial_capital", "exit_reasons", "skipped", "skipped_total",
    "signal_stats", "zero_share", "by_strategy", "regime",
)


def compress_regime(regime: dict) -> dict:
    rules = regime.get("rules") or {}
    merged: dict[str, int] = {}
    for key, count in rules.items():
        base = str(key).split("：")[0].split(" ")[0]
        merged[base] = merged.get(base, 0) + int(count)
    top = sorted(merged.items(), key=lambda item: (-item[1], item[0]))[:12]
    return {"days": regime.get("days"), "rules": dict(top), "n_rule_keys": len(rules)}


def run(panel, names, regime_on: bool, tag: str) -> dict:
    t0 = time.time()
    res = ve.backtest(panel, START, END, config.STRATEGY, config.RISK, config.BACKTEST, CAPITAL,
                      regime_on=regime_on, strategies=names)
    audit = ve.audit_trades(res, panel, config.STRATEGY, config.RISK, config.BACKTEST)
    summary = res.summary
    record = {
        "strategy": ",".join(names) if len(names) > 1 else names[0],
        "regime_on": regime_on,
        "start": START,
        "end": END,
        "exit_code": 0,
        "seconds": round(time.time() - t0, 1),
        "summary": {key: summary.get(key) for key in KEEP if key in summary},
        "audit": {"ok": bool(audit.get("ok")), "keys": sorted(audit.keys())[:12]},
        "report_dir": "",
    }
    if isinstance(record["summary"].get("regime"), dict):
        record["summary"]["regime"] = compress_regime(record["summary"]["regime"])
    (OUT / f"{tag}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {tag}: trades={summary.get('n_trades')} signals={summary.get('n_signals')} {record['seconds']}s")
    return record


def main() -> int:
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=END, with_extras=True)
    dm.trim_memory()
    run(panel, ["industry_momentum"], True, "industry_momentum")
    run(panel, ["industry_momentum"], False, "industry_momentum_no_regime")
    run(panel, ["low_turn_trend"], True, "low_turn_trend")
    run(panel, ["low_turn_trend"], False, "low_turn_trend_no_regime")
    run(panel, list(__import__("strategies").STRATEGY_NAMES), True, "all")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
