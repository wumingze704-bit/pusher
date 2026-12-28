"""短线轮动回测：逐日调用 ``rotation`` 的 ``settle`` / ``decide`` / ``apply_decision``（与实盘同一套代码）。

每个交易日 x：开盘结算上一日的委托 → 收盘估值 → 收盘决策生成次日委托。
``audit`` 用独立的朴素循环逐笔复核成交价、限价、T+1、股数、费用、现金与期末权益。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

import config
import rotation as rot
from strategies.base import floor_tick, limit_up_cents, trade_cost

logger = logging.getLogger(__name__)


class RotationAuditError(Exception):
    """回测逐笔审计没有通过。"""


@dataclass(frozen=True)
class RotationBacktest:
    """回测结果：每日收盘权益（index = 日期）、全部委托结算记录、期末账本。"""

    equity: pd.Series
    fills: tuple
    book: rot.Book
    capital: float
    start: int
    end: int
    seed: int | None = None


def backtest(panel, start: int | None = None, end: int | None = None, rp=None, bp=None, industry=None,
             feat: rot.RotationFeatures | None = None, seed: int | None = None,
             capital: float | None = None) -> RotationBacktest:
    """在 ``[start, end]``（含两端）上回测；``seed`` 不为空时是随机对照（随机选股、满 N 天卖出）。"""
    rp = config.ROTATION if rp is None else rp
    bp = config.BACKTEST if bp is None else bp
    feat = rot.compute_features(panel, rp) if feat is None else feat
    dates = np.asarray(panel.dates)
    t0 = int(np.searchsorted(dates, int(rp.BT_START if start is None else start)))
    t1 = int(dates.size - 1) if end is None else int(np.searchsorted(dates, int(end), side="right")) - 1
    if t0 > t1:
        raise ValueError(f"回测区间为空：start={start} end={end}")
    col = rot.code_index(panel)
    rng = np.random.default_rng(seed) if seed is not None else None
    cap = float(rp.CAPITAL if capital is None else capital)
    book = rot.Book(cash=cap)
    values: list[float] = []
    fills: list = []
    for x in range(t0, t1 + 1):
        if book.pending is not None:
            book, done = rot.settle(book, book.pending, panel, x, rp, bp, col)
            fills.extend(done)
        values.append(rot.equity(book, panel, x, col))
        if x == t1:
            break
        orders = replace(rot.decide(feat, panel, x, book, industry, rp, col, rng), for_date=int(dates[x + 1]))
        book = rot.apply_decision(book, orders)
    series = pd.Series(values, index=dates[t0 : t1 + 1].astype(int))
    return RotationBacktest(series, tuple(fills), book, cap, int(dates[t0]), int(dates[t1]), seed)


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


def annualized(series: pd.Series) -> float:
    """年化收益（按 242 个交易日）。"""
    if len(series) < 2 or float(series.iloc[0]) <= 0:
        return float("nan")
    return float((float(series.iloc[-1]) / float(series.iloc[0])) ** (242.0 / (len(series) - 1)) - 1.0)


def max_drawdown(series: pd.Series) -> float:
    """最大回撤（负数）。"""
    if len(series) == 0:
        return float("nan")
    values = series.to_numpy(dtype=np.float64)
    return float((values / np.maximum.accumulate(values) - 1.0).min())


def benchmark(panel, feat: rot.RotationFeatures, start: int, end: int) -> pd.Series:
    """股票池等权基准：t 日收益 = 前一日在股票池里、当天有交易的股票的当日涨跌幅均值。"""
    dates = np.asarray(panel.dates)
    t0 = int(np.searchsorted(dates, int(start)))
    t1 = int(np.searchsorted(dates, int(end), side="right")) - 1
    level, out = 1.0, []
    for t in range(t0, t1 + 1):
        if t > t0 and t > 0:
            r = feat.ret[t][feat.univ[t - 1] & np.isfinite(feat.ret[t])]
            if r.size:
                level *= 1.0 + math.fsum(r.tolist()) / r.size
        out.append(level)
    return pd.Series(out, index=dates[t0 : t1 + 1].astype(int))


def summary(res: RotationBacktest, oos_start: int | None = None, bench: pd.Series | None = None) -> dict:
    """回测摘要：年化（全段 / 样本内 / 样本外）、回撤、成交统计、费用、分年度。"""
    oos = int(config.ROTATION.OOS_START if oos_start is None else oos_start)
    eq = res.equity
    buys = [f for f in res.fills if f.side == rot.SIDE_BUY]
    sells = [f for f in res.fills if f.side == rot.SIDE_SELL]
    done_buys = [f for f in buys if f.filled]
    done_sells = [f for f in sells if f.filled]
    pnl = np.array([f.pnl for f in done_sells], dtype=np.float64)
    weeks = max(len(eq) / 5.0, 1e-9)
    yearly = {}
    for year, grp in eq.groupby(eq.index // 10000):
        prev = eq[eq.index < grp.index[0]]
        base = float(prev.iloc[-1]) if len(prev) else float(grp.iloc[0])
        yearly[int(year)] = float(grp.iloc[-1]) / base - 1.0
    out = {
        "start": res.start, "end": res.end, "capital": res.capital, "final": float(eq.iloc[-1]),
        "annual": annualized(eq), "annual_is": annualized(eq[eq.index < oos]), "annual_oos": annualized(eq[eq.index >= oos]),
        "max_drawdown": max_drawdown(eq), "buys": len(done_buys), "sells": len(done_sells),
        "buy_unfilled": len(buys) - len(done_buys), "sell_unfilled": len(sells) - len(done_sells),
        "trades_per_week": (len(done_buys) + len(done_sells)) / weeks,
        "fees": float(sum(f.fee for f in res.fills if f.filled)),
        "win_rate": float(np.mean(pnl > 0)) if pnl.size else float("nan"),
        "open_positions": len(res.book.positions), "yearly": yearly,
    }
    if pnl.size:
        top = np.sort(pnl)[::-1][:10].sum()
        out["top10_pnl_share"] = float(top / pnl.sum()) if pnl.sum() != 0 else float("nan")
    if bench is not None and len(bench):
        out["bench_annual"] = annualized(bench)
        out["bench_max_drawdown"] = max_drawdown(bench)
    return out


# ---------------------------------------------------------------------------
# 逐笔审计（独立实现，不调用 rotation.settle）
# ---------------------------------------------------------------------------


def _audit_price(f, panel, x: int, j: int, rp, bp, errors: list) -> None:
    """单笔成交：有交易、开盘价与限价关系、成交价 = 开盘价 × (1 ± 滑点)、股数、费用。"""
    pre_c = int(panel.preclose_raw[x, j])
    open_c = int(round(float(panel.open[x, j]) / float(panel.g[x, j]) * 100.0))
    if f.side == rot.SIDE_BUY:
        lim_c = min(int(round(floor_tick(pre_c / 100.0 * rp.BUY_LIMIT_MULT) * 100)), limit_up_cents(pre_c))
        ok = open_c <= lim_c and abs(f.price - open_c / 100.0 * (1 + rp.OPEN_SLIPPAGE)) < 1e-9
    else:
        lim_c = int(round(floor_tick(pre_c / 100.0 * rp.SELL_LIMIT_MULT) * 100))
        ok = open_c >= lim_c and abs(f.price - open_c / 100.0 * (1 - rp.OPEN_SLIPPAGE)) < 1e-9
    if not bool(panel.traded[x, j]) or not ok:
        errors.append(f"{f.date} {f.side} {f.code:06d}：开盘 {open_c / 100:.2f} / 限价 {lim_c / 100:.2f} / 成交价 {f.price:.4f} 不符合成交规则")
    if f.shares <= 0 or f.shares % 100:
        errors.append(f"{f.date} {f.side} {f.code:06d}：股数 {f.shares} 不是 100 的正整数倍")
    if abs(f.fee - trade_cost(f.amount, f.side, int(f.date), bp)) > 1e-6:
        errors.append(f"{f.date} {f.side} {f.code:06d}：费用 {f.fee:.4f} 与重算不一致")


def _audit_unfilled(f, panel, x: int, j, rp, errors: list) -> None:
    """未成交：确实停牌，或开盘价越过限价。"""
    if j is None or not bool(panel.traded[x, j]):
        return
    pre_c = int(panel.preclose_raw[x, j])
    open_c = int(round(float(panel.open[x, j]) / float(panel.g[x, j]) * 100.0))
    if f.side == rot.SIDE_BUY:
        ok = f.reason == "现金不足" or open_c > min(int(round(floor_tick(pre_c / 100.0 * rp.BUY_LIMIT_MULT) * 100)), limit_up_cents(pre_c))
    else:
        ok = open_c < int(round(floor_tick(pre_c / 100.0 * rp.SELL_LIMIT_MULT) * 100))
    if not ok:
        errors.append(f"{f.date} {f.side} {f.code:06d}：按规则应成交却记为未成交")


def audit(res: RotationBacktest, panel, rp=None, bp=None) -> dict:
    """逐笔复核 + 现金重放 + 期末权益重算；有任何问题抛 ``RotationAuditError``。"""
    rp = config.ROTATION if rp is None else rp
    bp = config.BACKTEST if bp is None else bp
    dates = np.asarray(panel.dates)
    col = rot.code_index(panel)
    errors: list[str] = []
    cash = float(res.capital)
    held: dict[int, tuple[int, float, int]] = {}  # code → (股数, G_买入日, 买入日)
    for f in res.fills:
        x = int(np.searchsorted(dates, int(f.date)))
        j = col.get(int(f.code))
        if not f.filled:
            _audit_unfilled(f, panel, x, j, rp, errors)
            continue
        _audit_price(f, panel, x, j, rp, bp, errors)
        if f.side == rot.SIDE_BUY:
            cash -= f.amount + f.fee
            held[int(f.code)] = (int(f.shares), float(panel.g[x, j]), int(f.date))
            if cash < -1e-6:
                errors.append(f"{f.date} 买入 {f.code:06d} 后现金为负：{cash:.2f}")
        else:
            shares, g0, d0 = held.pop(int(f.code), (0, 1.0, 0))
            if shares != f.shares or int(f.date) <= d0:
                errors.append(f"{f.date} 卖出 {f.code:06d}：股数或日期与买入记录不一致（T+1）")
            expect = shares * f.price * float(panel.g[x, j]) / g0
            if abs(expect - f.amount) > 1e-6 * max(1.0, expect):
                errors.append(f"{f.date} 卖出 {f.code:06d}：成交额 {f.amount:.2f} 与重算 {expect:.2f} 不一致")
            cash += f.amount - f.fee
    t1 = int(np.searchsorted(dates, int(res.end)))
    final = cash + sum(
        sh * int(panel.close_raw[t1, col[c]]) / 100.0 * float(panel.g[t1, col[c]]) / g0 for c, (sh, g0, _) in held.items()
    )
    if abs(final - float(res.equity.iloc[-1])) > 1e-4 * max(1.0, final):
        errors.append(f"期末权益 {float(res.equity.iloc[-1]):.2f} 与重算 {final:.2f} 不一致")
    if errors:
        raise RotationAuditError(f"审计发现 {len(errors)} 个问题：" + "；".join(errors[:10]))
    return {"checked": len(res.fills), "final_equity": final, "cash": cash, "open_positions": len(held)}


# ---------------------------------------------------------------------------
# 报表
# ---------------------------------------------------------------------------


def trades_frame(res: RotationBacktest, names: dict | None = None) -> pd.DataFrame:
    """全部委托结算记录（含未成交）→ DataFrame。"""
    names = names or {}
    rows = [{
        "日期": f.date, "方向": "买入" if f.side == rot.SIDE_BUY else "卖出", "代码": f"{f.code:06d}",
        "名称": names.get(int(f.code), ""), "成交": "是" if f.filled else "否", "股数": f.shares,
        "成交价": round(f.price, 4), "成交额": round(f.amount, 2), "费用": round(f.fee, 2),
        "限价": f.limit, "开盘价": f.open, "原因": f.reason, "买入日": f.entry_date or "",
        "买入价": round(f.entry_price, 4) if f.entry_price else "", "盈亏": round(f.pnl, 2) if f.side == rot.SIDE_SELL and f.filled else "",
    } for f in res.fills]
    return pd.DataFrame(rows)
