"""回测结果检查与 Parity（T11-2 回测信号、T12-2、T12-3、T13-1、T13-2）——在测试副本中运行。

用法：``.venv/bin/python reports/test/scripts/s_backtest.py checks <bt_dir>``
      ``.venv/bin/python reports/test/scripts/s_backtest.py parity``
输出：一行 ``JSON_RESULT {...}``。
"""
from __future__ import annotations

import json
import math
import resource
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


REQUIRED_SUMMARY = (
    "start", "end", "n_days", "initial_capital", "final_equity", "total_return", "annual_return", "max_drawdown",
    "exposure", "n_signals", "n_signals_filled", "fee_to_pnl_ratio", "skipped", "skipped_total", "signal_stats",
    "zero_share", "regime", "biases", "n_trades", "win_rate", "avg_win_pct", "avg_loss_pct", "payoff_ratio",
    "profit_factor", "expectancy_r", "max_consec_losses", "avg_hold_days", "total_fees", "total_pnl", "exit_reasons",
)


def _nan_paths(obj, prefix: str = "") -> list[str]:
    """递归找出 NaN 的字段路径（inf 不算 NaN）。"""
    hits: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            hits.extend(_nan_paths(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            hits.extend(_nan_paths(value, f"{prefix}[{idx}]"))
    elif isinstance(obj, float) and math.isnan(obj):
        hits.append(prefix or "<root>")
    return hits


def check_signal_row(row, close_raw_cents: int, date: int, rp, bp, capital: float) -> list[str]:
    """检查回测信号（signals.csv 的一行）的条件单参数；返回违反项。"""
    bad: list[str] = []
    trigger, buy_limit, stop = float(row["trigger"]), float(row["buy_limit"]), float(row["stop"])
    for name, value in (("trigger", trigger), ("buy_limit", buy_limit), ("stop", stop)):
        if abs(value * 100.0 - round(value * 100.0)) > 1e-6:
            bad.append(f"{name}={value} 不是 0.01 元的整数倍")
    up_c = ve.limit_up_cents(int(close_raw_cents), int(rp.LIMIT_PCT))
    down_c = ve.limit_down_cents(int(close_raw_cents), int(rp.LIMIT_PCT))
    t_c, b_c, s_c = int(round(trigger * 100)), int(round(buy_limit * 100)), int(round(stop * 100))
    if not (s_c < t_c <= b_c <= up_c):
        bad.append(f"价格顺序：{s_c}/{t_c}/{b_c}/{up_c}")
    if s_c <= down_c:
        bad.append("stop 不高于跌停价")
    shares = int(row["ref_shares"])
    if shares % 100 != 0:
        bad.append(f"ref_shares={shares}")
    stop_pct = float(row["stop_pct"])
    if not (rp.MIN_STOP_PCT - 1e-6 <= stop_pct <= rp.MAX_STOP_PCT + 1e-6):
        bad.append(f"stop_pct={stop_pct:.4f}")
    if abs(stop_pct - (buy_limit - stop) / buy_limit) > 1e-9:
        bad.append("stop_pct 与 (buy_limit-stop)/buy_limit 不一致")
    one_lot_risk = 100 * (buy_limit - stop) + ve.roundtrip_cost(buy_limit, stop, 100, int(date), bp)
    if abs(float(row["one_lot_risk"]) - one_lot_risk) > 0.005:
        bad.append(f"one_lot_risk={row['one_lot_risk']:.4f} vs {one_lot_risk:.4f}")
    budget = float(capital) * float(rp.RISK_PCT)
    if shares > 0:
        loss = shares * (buy_limit - stop) + ve.roundtrip_cost(buy_limit, stop, shares, int(date), bp)
        if loss > budget + 1e-6:
            bad.append(f"止损亏损 {loss:.2f} 超过预算 {budget:.2f}")
    else:
        if float(row["one_lot_risk"]) > float(capital) * float(rp.ONE_LOT_RISK_CAP) + 1e-6:
            bad.append("0 股且 1 手风险超过兜底上限")
    return bad


def checks(bt_dir: str) -> dict:
    """T12-2 结果完整性、T13-1 闸门状态分布、T11-2 回测信号的条件单参数。"""
    folder = Path(bt_dir)
    out: dict = {"bt_dir": str(folder)}
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    audit = json.loads((folder / "audit.json").read_text(encoding="utf-8"))
    trades = pd.read_csv(folder / "trades.csv")
    signals = pd.read_csv(folder / "signals.csv")
    regime = pd.read_csv(folder / "regime.csv")
    equity = pd.read_csv(folder / "equity.csv")
    shadow = pd.read_csv(folder / "shadow.csv")
    out["files"] = {name: (folder / name).exists() for name in
                    ("summary.json", "audit.json", "trades.csv", "equity.csv", "signals.csv", "shadow.csv", "regime.csv")}
    out["missing_summary_keys"] = [key for key in REQUIRED_SUMMARY if key not in summary]
    out["nan_in_summary"] = _nan_paths({k: v for k, v in summary.items() if k != "biases"})
    nan_cols = {}
    for name, frame in (("trades", trades), ("equity", equity), ("signals", signals), ("regime", regime)):
        cols = [c for c in frame.columns if pd.api.types.is_float_dtype(frame[c]) and frame[c].isna().any()]
        if cols:
            nan_cols[name] = cols
    out["nan_columns"] = nan_cols
    reasons = sorted(set(trades["reason"].astype(str))) if len(trades) else []
    out["exit_reasons"] = reasons
    out["exit_reasons_allowed"] = all(r in ve.EXIT_REASONS for r in reasons)
    skipped = summary.get("skipped", {})
    out["skipped_keys"] = sorted(skipped)
    out["skipped_sum_eq"] = int(sum(skipped.values())) == int(summary.get("skipped_total", -1))
    out["fees_ratio_ok"] = (
        summary["total_pnl"] == 0
        or abs(summary["fee_to_pnl_ratio"] - summary["total_fees"] / abs(summary["total_pnl"])) < 1e-9
    )
    filled = shadow[shadow["filled"].astype(bool)] if len(shadow) else shadow
    exp_r = float(np.mean(filled["r_multiple"].to_numpy(dtype=np.float64))) if len(filled) else 0.0
    out["signal_stats_expectancy_matches"] = abs(float(summary["signal_stats"].get("expectancy_r", 0.0)) - exp_r) < 1e-9
    out["r_definition_columns"] = sorted(set(shadow.columns) & {"r_multiple", "pnl", "fees", "filled"})
    out["zero_share_keys"] = sorted(summary.get("zero_share", {}))
    out["audit_ok"] = bool(audit.get("ok"))
    out["audit"] = {k: v for k, v in audit.items() if k in ("ok", "n_trades", "checks", "errors")}
    levels = regime["level"].astype(str).value_counts().to_dict()
    reasons_counter: dict[str, int] = {}
    for text in regime["reasons"].fillna("").astype(str):
        for part in [x for x in text.split("；") if x]:
            key = part.split("：")[0]
            reasons_counter[key] = reasons_counter.get(key, 0) + 1
    non_normal = regime[regime["level"] != "正常"] if len(regime) else regime
    out["t13_1"] = {
        "days": {str(k): int(v) for k, v in levels.items()},
        "summary_days": summary.get("regime", {}).get("days"),
        "rules": dict(sorted(reasons_counter.items(), key=lambda kv: -kv[1])),
        "summary_rules": summary.get("regime", {}).get("rules"),
        "first_non_normal_date": int(non_normal["date"].iloc[0]) if len(non_normal) else None,
    }
    panel = dm.load_panel()
    bad: list[dict] = []
    rp, bp = config.RISK, config.BACKTEST
    cap = float(config.CAPITAL)
    code_pos = {int(c): j for j, c in enumerate(panel.codes.tolist())}
    date_pos = {int(d): i for i, d in enumerate(panel.dates.tolist())}
    for row in signals.itertuples(index=False):
        j, t = code_pos.get(int(row.code)), date_pos.get(int(row.date))
        if j is None or t is None:
            bad.append({"code": int(row.code), "date": int(row.date), "problems": ["面板中找不到"]})
            continue
        problems = check_signal_row(pd.Series(row._asdict()), int(panel.close_raw[t, j]), int(row.date), rp, bp, cap)
        if problems:
            bad.append({"code": int(row.code), "date": int(row.date), "problems": problems})
    out["signal_plan_violations"] = bad[:20]
    out["signal_plan_violations_n"] = len(bad)
    out["signals"] = int(len(signals))
    out["trades"] = int(len(trades))
    out["rss_mb"] = rss_mb()
    return out


def parity() -> dict:
    """T12-3 / T13-2：任选 5 个日期，比较实盘扫描（400 根面板）与全区间回测的信号和闸门状态。"""
    sp, rp, bp = config.STRATEGY, config.RISK, config.BACKTEST
    capital = float(config.CAPITAL)
    panel = dm.load_panel()
    t0 = time.perf_counter()
    res = ve.backtest(panel, 20211102, 20261225, sp, rp, bp, capital, regime_on=True)
    bt_seconds = time.perf_counter() - t0
    dates = [int(d) for d in panel.dates]
    picks = [dates[int(len(dates) * f)] for f in (0.45, 0.55, 0.65, 0.75, 0.9)]
    meta = dm._load_meta()
    names = {int(c): str(n) for c, n in zip(meta["code"], meta["name"])} if meta is not None else {}
    details = []
    for day in picks:
        sub = dm.load_panel(n_bars=int(sp.LIVE_LOAD_BARS), end_date=int(day))
        res_scan = ve.scan(sub, int(sub.dates.size) - 1, sp, rp, bp, capital, names)
        mine = sorted(
            (int(c.code), round(c.plan.trigger, 2), round(c.plan.buy_limit, 2), round(c.plan.stop, 2))
            for c in res_scan.candidates
        )
        rows = res.signals[res.signals["date"] == int(day)] if len(res.signals) else res.signals
        theirs = sorted(
            (int(r.code), round(float(r.trigger), 2), round(float(r.buy_limit), 2), round(float(r.stop), 2))
            for r in rows.itertuples(index=False)
        )
        reg_row = res.regime[res.regime["date"] == int(day)]
        bt_regime = None
        if len(reg_row):
            r0 = reg_row.iloc[0]
            bt_regime = (float(r0["mult"]), str(r0["level"]), str(r0["reasons"] or ""))
        scan_regime = (float(res_scan.regime.mult), str(res_scan.regime.level), "；".join(res_scan.regime.reasons))
        details.append({
            "date": int(day), "signals_equal": mine == theirs, "n_scan": len(mine), "n_backtest": len(theirs),
            "scan": mine, "backtest": theirs, "regime_equal": bt_regime == scan_regime,
            "scan_regime": scan_regime, "backtest_regime": bt_regime,
        })
    return {
        "backtest_seconds": round(bt_seconds, 2), "dates": picks, "details": details,
        "all_signals_equal": all(d["signals_equal"] for d in details),
        "all_regime_equal": all(d["regime_equal"] for d in details),
        "n_trades": int(len(res.trades)), "n_signals": int(len(res.signals)), "rss_mb": rss_mb(),
    }


TASKS = {"checks": lambda: checks(sys.argv[2]), "parity": parity}


def main() -> int:
    task = sys.argv[1]
    out = TASKS[task]()
    out["task"] = task
    print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())