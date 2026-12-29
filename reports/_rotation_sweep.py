"""短线轮动参数扫描（2010 年长历史，研究用）：单参数敏感性 + 候选组合。

只做研究，**不改** ``config.RotationParams``：用 ``dataclasses.replace(config.ROTATION, ...)``
生成候选参数，策略/撮合/审计全部走 ``rotation`` / ``rotation_bt`` 原函数。
数据来自 ``tools/build_long_history.py`` 生成的研究目录（20080825–20261228，含退市股）。

用法::

    python reports/_rotation_sweep.py [--mode oat|combo|all] [--out logs/_rotation_sweep.json]
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import rotation  # noqa: E402
import rotation_bt  # noqa: E402
from build_long_history import long_root, use_long_paths  # noqa: E402

START, END = 20100104, 20261228
FEATURE_PARAMS = {
    "MIN_AVG_AMOUNT", "PRICE_MIN_UNIVERSE", "MIN_LISTED_BARS", "MAX_WINDOW",
    "ILLIQ_WINDOW", "DRAWDOWN_WINDOW", "AMOUNT_WINDOW", "MIN_VALID_BARS",
}
SEGMENTS = (
    ("2010_2013", 20100104, 20131231),
    ("2014_2017", 20140102, 20171229),
    ("2018_2021", 20180102, 20211231),
    ("2022_2026", 20220104, 20261228),
    ("2022_10_on", 20221028, 20261228),
)

# 单参数敏感性（其余保持现状）
OAT: dict[str, list] = {
    "SLOTS": [4, 5, 8, 10],
    "TOP_PCT": [0.01, 0.03, 0.05, 0.08],
    "KEEP_PCT": [0.50, 0.60, 0.80],
    "HOLD_MIN_DAYS": [2, 5, 8, 12],
    "STOP_RATIO": [0.75, 0.80, 0.90, 0.92],
    "MAX_BUYS_PER_DAY": [1, 3],
    "INDUSTRY_CAP": [1, 3, 4],
    "COOLDOWN_DAYS": [0, 5, 10, 20],
    "CHASE_MAX": [0.02, 0.09],
    "PRICE_MIN": [2.0, 5.0],
    "PRICE_MAX": [30.0, 50.0, 200.0],
    "SELL_LIMIT_MULT": [0.95, 0.99],
    "BUY_LIMIT_MULT": [1.01, 1.05],
    "MIN_AVG_AMOUNT": [3e7, 1e8, 2e8],
    "PRICE_MIN_UNIVERSE": [5.0, 10.0],
    "MIN_LISTED_BARS": [120, 500, 750],
    "MAX_WINDOW": [10, 40],
    "ILLIQ_WINDOW": [10, 40],
    "DRAWDOWN_WINDOW": [120, 250],
}


def _metrics(eq, res, rp) -> dict:
    """一段回测的核心指标：全段年化/回撤/Calmar + 分期年化与回撤 + 成交统计。"""
    buys = [f for f in res.fills if f.side == rotation.SIDE_BUY]
    sells = [f for f in res.fills if f.side == rotation.SIDE_SELL]
    annual = rotation_bt.annualized(eq)
    maxdd = rotation_bt.max_drawdown(eq)
    out = {
        "annual": round(float(annual), 4),
        "maxdd": round(float(maxdd), 4),
        "calmar": round(float(annual / abs(maxdd)), 3) if maxdd and maxdd < 0 else None,
        "final": round(float(eq.iloc[-1]), 0),
        "buys": len([f for f in buys if f.filled]),
        "sells": len([f for f in sells if f.filled]),
        "sell_unfilled": len(sells) - len([f for f in sells if f.filled]),
        "fees": round(float(sum(f.fee for f in res.fills if f.filled)), 0),
    }
    for name, a, b in SEGMENTS:
        seg = eq[(eq.index >= a) & (eq.index <= b)]
        out[name] = round(float(rotation_bt.annualized(seg)), 4) if len(seg) > 1 else None
        out[f"{name}_dd"] = round(float(rotation_bt.max_drawdown(seg)), 4) if len(seg) else None
    return out


def _evaluate(panel, industry, rp, feat=None, cache: dict | None = None) -> dict:
    """跑一次回测并返回指标；`cache` 用来复用同一套特征（特征只和 FEATURE_PARAMS 有关）。"""
    if feat is None:
        key = tuple(sorted((k, getattr(rp, k)) for k in FEATURE_PARAMS))
        if cache is not None and key in cache:
            feat = cache[key]
        else:
            feat = rotation.compute_features(panel, rp)
            if cache is not None:
                cache[key] = feat
    res = rotation_bt.backtest(panel, start=START, end=END, rp=rp, industry=industry, feat=feat)
    return _metrics(res.equity, res, rp)


def _row(tag: str, m: dict) -> str:
    """控制台一行表格。"""
    return (
        f"{tag:<28} 年化 {m['annual']*100:6.1f}%  回撤 {m['maxdd']*100:6.1f}%  Calmar {m['calmar']:>5}"
        f" | 10-13 {m['2010_2013']*100:6.1f}%  14-17 {m['2014_2017']*100:6.1f}%"
        f"  18-21 {m['2018_2021']*100:6.1f}%  22-26 {m['2022_2026']*100:6.1f}%"
        f" | 买 {m['buys']} 卖 {m['sells']} 未成交卖 {m['sell_unfilled']}"
    )


# 候选组合（在看到单参数结果后填写；key = 名称，value = 覆盖的参数）
COMBOS: dict[str, dict] = {
    # 单参数邻近档（看是否平台而非尖峰）
    "SELL0.93": {"SELL_LIMIT_MULT": 0.93},
    "SELL0.96": {"SELL_LIMIT_MULT": 0.96},
    "SELL0.945": {"SELL_LIMIT_MULT": 0.945},
    # SELL0.95 + STOP 邻域
    "SELL95+STOP0.72": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.72},
    "SELL95+STOP0.78": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.78},
    "SELL95+STOP0.82": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.82},
    # SELL0.95 + STOP0.75 + 其它
    "SELL95+STOP75+COOL3": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 3},
    "SELL95+STOP75+COOL8": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 8},
    "SELL95+STOP75+MB2": {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "MAX_BUYS_PER_DAY": 2},
    "SELL95+STOP75+COOL5+MB2": {
        "SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 5, "MAX_BUYS_PER_DAY": 2,
    },
    "SELL95+STOP75+COOL3+MB3": {
        "SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 3, "MAX_BUYS_PER_DAY": 3,
    },
    "SELL95+STOP75+COOL5+MB3": {
        "SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 5, "MAX_BUYS_PER_DAY": 3,
    },
}


def main(argv: list[str] | None = None) -> int:
    """跑基准 → 单参数扫描 → 候选组合，结果写入 JSON 并打印表格。"""
    parser = argparse.ArgumentParser(description="短线轮动参数扫描（2010 年长历史）")
    parser.add_argument("--mode", choices=["oat", "combo", "all"], default="oat")
    parser.add_argument("--out", default=str(ROOT / "logs" / "_rotation_sweep.json"))
    args = parser.parse_args(argv)
    root = use_long_paths(long_root())
    print(f"研究数据目录：{root}", flush=True)
    t0 = time.time()
    panel = dm.load_panel(n_bars=None)
    dm.trim_memory()
    industry = dm.industry_ids(panel.codes)
    feat_cache: dict = {}
    base_rp = config.ROTATION
    print(f"面板：{panel.dates.size} 个交易日 × {panel.codes.size} 只（加载 {time.time() - t0:.0f}s）", flush=True)
    out: dict = {"start": START, "end": END, "baseline": None, "oat": {}, "combos": {}}

    t1 = time.time()
    base_m = _evaluate(panel, industry, base_rp, cache=feat_cache)
    out["baseline"] = base_m
    print(_row("基准（现状）", base_m), flush=True)
    print(f"基准耗时 {time.time() - t1:.0f}s（含首次特征计算）", flush=True)

    if args.mode in ("oat", "all"):
        for name, values in OAT.items():
            out["oat"][name] = {}
            for value in values:
                rp = dataclasses.replace(base_rp, **{name: value})
                try:
                    m = _evaluate(panel, industry, rp, cache=feat_cache)
                except Exception as exc:  # noqa: BLE001 - 单个候选失败不影响其它
                    print(f"{name}={value} 失败：{type(exc).__name__}: {exc}", flush=True)
                    continue
                out["oat"][name][str(value)] = m
                print(_row(f"{name}={value}", m), flush=True)
            Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.mode in ("combo", "all"):
        for tag, overrides in COMBOS.items():
            rp = dataclasses.replace(base_rp, **overrides)
            try:
                m = _evaluate(panel, industry, rp, cache=feat_cache)
            except Exception as exc:  # noqa: BLE001
                print(f"{tag} 失败：{type(exc).__name__}: {exc}", flush=True)
                continue
            out["combos"][tag] = m
            print(_row(tag, m), flush=True)
        Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"总耗时 {time.time() - t0:.0f}s，结果：{args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
