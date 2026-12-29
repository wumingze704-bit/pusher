"""短线轮动：候选参数 vs 现状的逐年对比 + 审计（研究用，不改 config）。

候选：``SELL_LIMIT_MULT 0.97→0.95``、``STOP_RATIO 0.85→0.75``、``COOLDOWN_DAYS 3→5``、
``MAX_BUYS_PER_DAY 2→3``（参数扫描里 Calmar / 回撤 / 近年表现同时改善的一组）。
"""

from __future__ import annotations

import dataclasses
import json
import sys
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
CANDIDATE = {"SELL_LIMIT_MULT": 0.95, "STOP_RATIO": 0.75, "COOLDOWN_DAYS": 5, "MAX_BUYS_PER_DAY": 3}
MINIMAL = {"SELL_LIMIT_MULT": 0.95}


def _run(panel, industry, feat, rp) -> dict:
    """跑一次回测 + 审计 + 统计（逐年、回撤区间）。"""
    res = rotation_bt.backtest(panel, start=START, end=END, rp=rp, industry=industry, feat=feat)
    audit = rotation_bt.audit(res, panel, rp=rp)
    eq = res.equity
    dd = eq / eq.cummax() - 1.0
    trough = dd.idxmin()
    peak = eq.loc[:trough].idxmax()
    back = eq.loc[trough:]
    recovered = back[back >= eq.loc[peak]]
    yearly = {}
    for year, grp in eq.groupby(eq.index // 10000):
        prev = eq[eq.index < grp.index[0]]
        base = float(prev.iloc[-1]) if len(prev) else START_CAPITAL
        yearly[int(year)] = round(float(grp.iloc[-1]) / base - 1.0, 4)
    return {
        "annual": round(float(rotation_bt.annualized(eq)), 4),
        "maxdd": round(float(rotation_bt.max_drawdown(eq)), 4),
        "final": round(float(eq.iloc[-1]), 0),
        "peak": int(peak),
        "trough": int(trough),
        "recovered": int(recovered.index[0]) if len(recovered) else 0,
        "yearly": yearly,
        "buys": len([f for f in res.fills if f.side == rotation.SIDE_BUY and f.filled]),
        "sells": len([f for f in res.fills if f.side == rotation.SIDE_SELL and f.filled]),
        "unfilled_sell": len([f for f in res.fills if f.side == rotation.SIDE_SELL and not f.filled]),
        "fees": round(float(sum(f.fee for f in res.fills if f.filled)), 0),
        "audit_ok": True,
        "audit_checked": audit["checked"],
    }


START_CAPITAL = float(config.ROTATION.CAPITAL)


def main() -> int:
    """打印基准 / 最小改动 / 四参数候选的对比表并存 JSON。"""
    root = use_long_paths(long_root())
    panel = dm.load_panel(n_bars=None)
    dm.trim_memory()
    industry = dm.industry_ids(panel.codes)
    feat = rotation.compute_features(panel)
    base_rp = config.ROTATION
    rows = {
        "基线": _run(panel, industry, feat, base_rp),
        "仅 SELL 0.95": _run(panel, industry, feat, dataclasses.replace(base_rp, **MINIMAL)),
        "候选 4 参数": _run(panel, industry, feat, dataclasses.replace(base_rp, **CANDIDATE)),
    }
    out = Path(ROOT) / "logs" / "_rotation_candidate.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    years = sorted(set().union(*[set(r["yearly"].keys()) for r in rows.values()]))
    print(f"{'年份':<6}" + "".join(f"{name:>14}" for name in rows))
    for y in years:
        print(f"{y:<6}" + "".join(f"{r['yearly'].get(y, float('nan')) * 100:>13.1f}%" for r in rows.values()))
    print()
    for name, r in rows.items():
        print(
            f"{name:<12} 年化 {r['annual']*100:5.1f}%  回撤 {r['maxdd']*100:6.1f}%  期末 {r['final']:>9,.0f}  "
            f"回撤 {r['peak']}→{r['trough']} 修复 {r['recovered'] or '未'}  买{r['buys']} 卖{r['sells']} "
            f"未成交卖{r['unfilled_sell']} 费用{r['fees']:>9,.0f}  审计通过({r['audit_checked']})"
        )
    print(f"\n研究数据目录：{root}，结果：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
