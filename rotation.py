"""短线轮动（rotation）：因子、打分、每日决策、委托结算与账本。

每个交易日收盘后（``main.run_scan`` 调用 ``run_daily``）：

1. 读账本 ``data/rotation_book.json``（不存在时按 ``ROTATION.CAPITAL`` 新建）；
2. 结算：上一次推送的委托（``pending.for_date`` = 今天）按今天的开盘价、用与回测相同的成交规则推算；
3. 决策：用今天收盘的数据生成「明日卖出 / 明日买入」清单（``decide``）；
4. 推送成功后 ``main`` 调用 ``commit``，把结算后的账本和新委托写回文件。

回测（``rotation_bt.backtest``）逐日调用同一套 ``decide`` / ``settle`` / ``apply_decision``，实盘与回测一致。

价格约定：``panel.open / close`` 是后复权价 P^h，实际价 = P^h / G；``close_raw / preclose_raw`` 是实际价（整数分）。
持仓的市值 = 股数 × 实际收盘价 × G_t / G_买入日（送转、分红按再投资折算，与回测一致）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

import config
from strategies.base import floor_tick, limit_up_cents, rolling_max, rolling_sum, trade_cost

logger = logging.getLogger(__name__)

BOOK_VERSION = 1
SIDE_BUY = "buy"
SIDE_SELL = "sell"


class RotationBookError(Exception):
    """账本文件损坏或内容不合法（不会自动重置，避免把真实持仓和现金清零）。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    """一笔持仓。``entry_price`` 是实际成交价（含滑点），``entry_g`` 是买入日的累计复权因子 G。"""

    code: int
    shares: int
    entry_date: int
    entry_price: float
    entry_g: float
    sell_reason: str = ""  # 已发出卖单但没有成交时记录原因，下一个交易日继续卖


@dataclass(frozen=True)
class SellOrder:
    """卖出委托：集合竞价限价卖出全部持仓。"""

    code: int
    shares: int
    limit: float
    reason: str
    retry: bool = False  # True = 上一次卖单没有成交，这次是重挂


@dataclass(frozen=True)
class BuyOrder:
    """买入委托：集合竞价限价买入。``pct`` 是信号日的总分百分位（0–1）。"""

    code: int
    shares: int
    limit: float
    pct: float


@dataclass(frozen=True)
class Orders:
    """一次收盘决策的结果：``signal_date`` 收盘决策，``for_date`` 开盘执行。"""

    signal_date: int
    for_date: int
    sells: tuple[SellOrder, ...] = ()
    buys: tuple[BuyOrder, ...] = ()


@dataclass(frozen=True)
class Fill:
    """一笔委托的结算结果（成交或未成交）。价格均为实际价（元）。"""

    date: int
    side: str
    code: int
    shares: int
    filled: bool
    price: float
    amount: float
    fee: float
    limit: float
    open: float
    reason: str = ""
    entry_date: int = 0
    entry_price: float = 0.0
    pnl: float = 0.0  # 卖出：扣除买卖费用后的盈亏（元）


@dataclass(frozen=True)
class Book:
    """轮动账本：现金、持仓、卖出冷却期（代码 → 卖出决策日）、待执行委托、按年已实现盈亏。"""

    cash: float
    positions: tuple[Position, ...] = ()
    cooldown: dict = field(default_factory=dict)
    pending: Orders | None = None
    settled_through: int = 0
    updated: int = 0
    realized: dict = field(default_factory=dict)  # 年份（int）→ 已实现盈亏（元，扣除买卖费用）
    realized_base: dict = field(default_factory=dict)  # 年份（int）→ 本年初权益（元，算已实现盈亏百分比用）


@dataclass(frozen=True)
class RotationFeatures:
    """T×N 特征：当日涨跌幅、股票池、总分百分位（0–1，股票池外为 NaN）与三个因子原值。"""

    ret: np.ndarray
    univ: np.ndarray
    pct: np.ndarray
    lowmax: np.ndarray
    illiq: np.ndarray
    drawdown: np.ndarray


@dataclass(frozen=True)
class RotationResult:
    """``run_daily`` 的结果（推送与 ``commit`` 用）。"""

    date: int
    next_date: int
    book: Book  # 结算后的账本（还没有写入新委托）
    orders: Orders
    fills: tuple[Fill, ...]
    settled_date: int  # 今天结算的是哪一天的委托（0 = 没有）
    equity: float
    holdings: tuple[dict, ...]
    names: dict = field(default_factory=dict)
    industries: dict = field(default_factory=dict)
    ex_notes: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 因子与打分
# ---------------------------------------------------------------------------


def rank_pct(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """逐日横截面百分位（0, 1]：只在 ``mask`` 且数值有效的股票中排名，并列取平均名次（N2）。"""
    vals = np.asarray(values, dtype=np.float64)
    T, N = vals.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    ok_all = np.asarray(mask, dtype=bool) & np.isfinite(vals)
    for t in range(T):
        idx = np.flatnonzero(ok_all[t])
        n = int(idx.size)
        if n == 0:
            continue
        row = vals[t, idx]
        order = np.argsort(row, kind="stable")
        ordered = row[order]
        starts = np.flatnonzero(np.r_[True, ordered[1:] != ordered[:-1]])
        ends = np.r_[starts[1:], n]
        ranks = np.repeat((starts + 1.0 + ends) / 2.0, ends - starts)
        res = np.empty(n, dtype=np.float64)
        res[order] = ranks / n
        out[t, idx] = res
    return out


def _window_mean(values: np.ndarray, valid: np.ndarray, w: int, min_valid: int) -> np.ndarray:
    """窗口内有效值的均值；有效天数 < ``min_valid`` 时为 NaN（逐偏移累加，N1）。"""
    vals = np.where(valid, values, 0.0)
    total = rolling_sum(vals, int(w))
    count = rolling_sum(valid.astype(np.float64), int(w))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(count >= int(min_valid), total / count, np.nan)


def compute_features(panel, rp: config.RotationParams | None = None) -> RotationFeatures:
    """计算股票池与总分百分位。只用 t 日及以前的数据（R1），与加载长度无关（R6）。"""
    rp = config.ROTATION if rp is None else rp
    traded = np.asarray(panel.traded, dtype=bool)
    close_c = np.asarray(panel.close_raw, dtype=np.float64)
    pre_c = np.asarray(panel.preclose_raw, dtype=np.float64)
    amount = np.asarray(panel.amount, dtype=np.float64)
    valid = traded & (pre_c > 0) & (close_c > 0)
    ret = np.full(close_c.shape, np.nan)
    ret[valid] = close_c[valid] / pre_c[valid] - 1.0
    amt_avg = _window_mean(amount, traded, rp.AMOUNT_WINDOW, rp.MIN_VALID_BARS)
    univ = (
        traded
        & ~np.asarray(panel.is_st, dtype=bool)
        & (close_c >= rp.PRICE_MIN_UNIVERSE * 100.0)
        & (np.nan_to_num(amt_avg, nan=-1.0) >= rp.MIN_AVG_AMOUNT)
        & (np.asarray(panel.listed_days, dtype=np.int64) >= rp.MIN_LISTED_BARS)
    )
    max_ret = rolling_max(np.where(valid, ret, -np.inf), rp.MAX_WINDOW)
    n_valid = rolling_sum(valid.astype(np.float64), rp.MAX_WINDOW)
    lowmax = np.where(n_valid >= rp.MIN_VALID_BARS, -max_ret, np.nan)
    ill_ok = valid & (amount > 0)
    with np.errstate(invalid="ignore", divide="ignore"):
        ill_raw = np.where(ill_ok, np.abs(ret) / np.where(amount > 0, amount, 1.0), 0.0)
    illiq = _window_mean(ill_raw, ill_ok, rp.ILLIQ_WINDOW, rp.MIN_VALID_BARS)
    adj = np.where(close_c > 0, close_c / 100.0 * np.asarray(panel.g, dtype=np.float64), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        drawdown = -(adj / rolling_max(adj, rp.DRAWDOWN_WINDOW))
    ranks = np.stack([rank_pct(f, univ) for f in (lowmax, illiq, drawdown)])
    n_ok = np.isfinite(ranks).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        raw = np.where(n_ok > 0, np.nansum(ranks, axis=0) / np.maximum(n_ok, 1), np.nan)
    return RotationFeatures(ret=ret, univ=univ, pct=rank_pct(raw, univ), lowmax=lowmax, illiq=illiq, drawdown=drawdown)


# ---------------------------------------------------------------------------
# 价格与估值工具
# ---------------------------------------------------------------------------


def code_index(panel) -> dict[int, int]:
    """代码 → 面板列号。"""
    return {int(code): j for j, code in enumerate(np.asarray(panel.codes).tolist())}


def _open_cents(panel, x: int, j: int) -> int:
    """x 日实际开盘价（整数分）= round(P^h_open / G × 100)。"""
    return int(round(float(panel.open[x, j]) / float(panel.g[x, j]) * 100.0))


def buy_limit_cents(preclose_cents: int, rp: config.RotationParams) -> int:
    """买入限价（分）= min(floor_tick(昨收 × BUY_LIMIT_MULT), 涨停价)。"""
    lim = int(round(floor_tick(int(preclose_cents) / 100.0 * rp.BUY_LIMIT_MULT) * 100.0))
    return min(lim, limit_up_cents(int(preclose_cents), int(config.RISK.LIMIT_PCT)))


def sell_limit_cents(preclose_cents: int, rp: config.RotationParams) -> int:
    """卖出限价（分）= floor_tick(昨收 × SELL_LIMIT_MULT)。"""
    return int(round(floor_tick(int(preclose_cents) / 100.0 * rp.SELL_LIMIT_MULT) * 100.0))


def position_value(pos: Position, panel, t: int, col: dict[int, int]) -> float:
    """持仓市值（元）：股数 × 实际收盘价 × G_t / G_买入日；不在面板里的按买入成本计。"""
    j = col.get(int(pos.code))
    if j is None or int(panel.close_raw[t, j]) <= 0:
        return float(pos.shares) * float(pos.entry_price)
    return float(pos.shares) * int(panel.close_raw[t, j]) / 100.0 * float(panel.g[t, j]) / float(pos.entry_g)


def equity(book: Book, panel, t: int, col: dict[int, int]) -> float:
    """账户总资产 = 现金 + 持仓市值（t 日收盘）。"""
    return float(book.cash) + sum(position_value(p, panel, t, col) for p in book.positions)


def held_days(entry_date: int, dates: np.ndarray, t: int) -> int:
    """持有天数（买入当天算第 1 天）；买入日早于面板起点时按很大的天数处理。"""
    k = int(np.searchsorted(dates, int(entry_date)))
    if k >= dates.size or int(dates[k]) != int(entry_date):
        return 10**6 if int(entry_date) < int(dates[0]) else 1
    return int(t) - k + 1


def _price_ratio(pos: Position, panel, t: int, j: int) -> float:
    """复权收盘 / 复权买入价。"""
    return int(panel.close_raw[t, j]) / 100.0 * float(panel.g[t, j]) / (float(pos.entry_price) * float(pos.entry_g))


# ---------------------------------------------------------------------------
# 决策
# ---------------------------------------------------------------------------


def sell_reason(pos: Position, feat: RotationFeatures, panel, t: int, j: int, rp, random_mode: bool = False) -> str:
    """t 日收盘后这笔持仓是否要卖出；返回原因文字，不卖返回空字符串。顺序：ST → 止损 → 得分 → 持有天数。"""
    if bool(panel.is_st[t, j]) and bool(panel.traded[t, j]):
        return "被 ST"
    if _price_ratio(pos, panel, t, j) <= rp.STOP_RATIO:
        return f"止损（跌到买入价的 {rp.STOP_RATIO * 100:.0f}%）"
    days = held_days(pos.entry_date, np.asarray(panel.dates), t)
    if random_mode:
        return f"随机对照满 {rp.RANDOM_HOLD_DAYS} 天" if days >= rp.RANDOM_HOLD_DAYS else ""
    p = float(feat.pct[t, j])
    if math.isfinite(p) and p < rp.KEEP_PCT:
        return f"总分跌出前 {(1 - rp.KEEP_PCT) * 100:.0f}%"
    if days >= rp.HOLD_MIN_DAYS and not (math.isfinite(p) and p >= 1 - rp.TOP_PCT):
        return f"持有满 {rp.HOLD_MIN_DAYS} 天且跌出前 {rp.TOP_PCT * 100:g}%"
    return ""


def _sell_orders(book: Book, feat, panel, t: int, col, rp, random_mode: bool) -> list[SellOrder]:
    """卖出清单：没成交的卖单继续卖；其余持仓按 ``sell_reason`` 判断。"""
    orders = []
    for pos in book.positions:
        j = col.get(int(pos.code))
        if j is None:
            continue
        reason = pos.sell_reason or sell_reason(pos, feat, panel, t, j, rp, random_mode)
        if reason:
            limit = floor_tick(int(panel.close_raw[t, j]) / 100.0 * rp.SELL_LIMIT_MULT)
            orders.append(SellOrder(int(pos.code), int(pos.shares), float(limit), reason, retry=bool(pos.sell_reason)))
    return orders


def _in_cooldown(code: int, book: Book, dates: np.ndarray, t: int, rp) -> bool:
    """卖出决策后 ``COOLDOWN_DAYS`` 个交易日内不买回。"""
    day = book.cooldown.get(int(code))
    if day is None:
        return False
    k = int(np.searchsorted(dates, int(day)))
    if k >= dates.size or int(dates[k]) != int(day):
        return False
    return int(t) - k < int(rp.COOLDOWN_DAYS)


def _candidates(feat, panel, t: int, rp, rng) -> np.ndarray:
    """买入候选（列号，按优先级排序）：股票池、价格区间、当天涨幅不超过 CHASE_MAX、总分在前 TOP_PCT。"""
    close_c = np.asarray(panel.close_raw[t], dtype=np.float64)
    ret = feat.ret[t]
    base = (
        feat.univ[t]
        & np.asarray(panel.traded[t], dtype=bool)
        & (close_c >= rp.PRICE_MIN * 100.0)
        & (close_c <= rp.PRICE_MAX * 100.0)
        & (np.nan_to_num(ret, nan=np.inf) <= rp.CHASE_MAX)
    )
    if rng is not None:
        return rng.permutation(np.flatnonzero(base))
    pct = feat.pct[t]
    cand = np.flatnonzero(base & (np.nan_to_num(pct, nan=-1.0) >= 1 - rp.TOP_PCT))
    return cand[np.argsort(-pct[cand], kind="stable")]


def _buy_orders(book: Book, feat, panel, t: int, col, industry, rp, selling: set, rng) -> list[BuyOrder]:
    """买入清单：补足空仓位（每天最多 MAX_BUYS_PER_DAY 只），同一行业最多 INDUSTRY_CAP 只。"""
    keep = [p for p in book.positions if int(p.code) not in selling]
    n_new = min(int(rp.MAX_BUYS_PER_DAY), int(rp.SLOTS) - len(keep))
    if n_new <= 0:
        return []
    codes = np.asarray(panel.codes)
    dates = np.asarray(panel.dates)
    held = {int(p.code) for p in book.positions}
    counts: dict[int, int] = {}
    for p in keep:
        j = col.get(int(p.code))
        if j is not None and industry is not None:
            counts[int(industry[j])] = counts.get(int(industry[j]), 0) + 1
    total = equity(book, panel, t, col)
    orders = []
    for j in _candidates(feat, panel, t, rp, rng):
        if len(orders) >= n_new:
            break
        code = int(codes[j])
        if code in held or _in_cooldown(code, book, dates, t, rp):
            continue
        ind = int(industry[j]) if industry is not None else -1
        if ind >= 0 and counts.get(ind, 0) >= int(rp.INDUSTRY_CAP):
            continue
        close_c = int(panel.close_raw[t, j])
        lots = max(1, int(round(total / int(rp.SLOTS) / close_c)))
        limit = buy_limit_cents(close_c, rp) / 100.0
        orders.append(BuyOrder(code, lots * 100, float(limit), float(feat.pct[t, j])))
        if ind >= 0:
            counts[ind] = counts.get(ind, 0) + 1
    return orders


def decide(feat: RotationFeatures, panel, t: int, book: Book, industry=None, rp=None, col=None, rng=None) -> Orders:
    """t 日收盘后的决策：卖出清单 + 买入清单（``for_date`` 由调用方填写）。纯函数，不改账本。

    ``rng`` 不为空时是随机对照：买入候选随机排列，离场只看 ST、止损和持有满 ``RANDOM_HOLD_DAYS`` 天。
    """
    rp = config.ROTATION if rp is None else rp
    col = code_index(panel) if col is None else col
    sells = _sell_orders(book, feat, panel, t, col, rp, rng is not None)
    selling = {o.code for o in sells}
    buys = _buy_orders(book, feat, panel, t, col, industry, rp, selling, rng)
    return Orders(signal_date=int(panel.dates[t]), for_date=0, sells=tuple(sells), buys=tuple(buys))


def apply_decision(book: Book, orders: Orders, keep_cooldown: int = 400) -> Book:
    """把新委托写入账本：新的卖出决策记入冷却期（重挂的卖单不刷新），``pending`` = 新委托。"""
    cooldown = dict(book.cooldown)
    for order in orders.sells:
        if not order.retry:
            cooldown[int(order.code)] = int(orders.signal_date)
    if len(cooldown) > keep_cooldown:
        cooldown = dict(sorted(cooldown.items(), key=lambda kv: kv[1])[-keep_cooldown:])
    return replace(book, cooldown=cooldown, pending=orders)


# ---------------------------------------------------------------------------
# 结算（x 日开盘集合竞价）
# ---------------------------------------------------------------------------


def _settle_sell(order: SellOrder, pos: Position, panel, x: int, j, day: int, rp, bp) -> Fill:
    """卖出：x 日有交易且开盘价 ≥ 卖出限价 → 按开盘价 × (1 − 滑点) 卖出全部。"""
    pre_c = int(panel.preclose_raw[x, j]) if j is not None else 0
    lim_c = sell_limit_cents(pre_c, rp) if pre_c > 0 else 0
    open_c = _open_cents(panel, x, j) if j is not None and bool(panel.traded[x, j]) else 0
    if j is None or not bool(panel.traded[x, j]) or open_c < lim_c:
        return Fill(day, SIDE_SELL, order.code, pos.shares, False, 0.0, 0.0, 0.0, lim_c / 100.0, open_c / 100.0,
                    order.reason, pos.entry_date, pos.entry_price)
    price = open_c / 100.0 * (1.0 - rp.OPEN_SLIPPAGE)
    amount = float(pos.shares) * price * float(panel.g[x, j]) / float(pos.entry_g)
    fee = trade_cost(amount, "sell", day, bp)
    cost = float(pos.shares) * float(pos.entry_price)
    pnl = amount - fee - cost - trade_cost(cost, "buy", int(pos.entry_date), bp)
    return Fill(day, SIDE_SELL, order.code, pos.shares, True, price, amount, fee, lim_c / 100.0, open_c / 100.0,
                order.reason, pos.entry_date, pos.entry_price, pnl)


def _settle_buy(order: BuyOrder, panel, x: int, j, day: int, cash: float, rp, bp) -> tuple[Fill, Position | None]:
    """买入：x 日有交易且开盘价 ≤ 买入限价 → 按开盘价 × (1 + 滑点) 成交；现金不够时减少手数。"""
    traded = j is not None and bool(panel.traded[x, j])
    pre_c = int(panel.preclose_raw[x, j]) if traded else 0
    lim_c = buy_limit_cents(pre_c, rp) if pre_c > 0 else 0
    open_c = _open_cents(panel, x, j) if traded else 0
    miss = Fill(day, SIDE_BUY, order.code, order.shares, False, 0.0, 0.0, 0.0, lim_c / 100.0, open_c / 100.0)
    if not traded or pre_c <= 0 or open_c > lim_c:
        return miss, None
    price = open_c / 100.0 * (1.0 + rp.OPEN_SLIPPAGE)
    lots = min(int(order.shares) // 100, int(max(cash, 0.0) // (price * 100.0)) + 1)
    while lots > 0 and lots * 100 * price + trade_cost(lots * 100 * price, "buy", day, bp) > cash:
        lots -= 1
    if lots <= 0:
        return replace(miss, reason="现金不足"), None
    amount = lots * 100 * price
    fee = trade_cost(amount, "buy", day, bp)
    pos = Position(int(order.code), lots * 100, day, float(price), float(panel.g[x, j]))
    return Fill(day, SIDE_BUY, order.code, lots * 100, True, price, amount, fee, lim_c / 100.0, open_c / 100.0), pos


def settle(book: Book, orders: Orders, panel, x: int, rp=None, bp=None, col=None) -> tuple[Book, list[Fill]]:
    """按 x 日开盘价结算 ``orders``：先卖后买；没成交的卖单记下原因（次日重挂），没成交的买单作废。"""
    rp = config.ROTATION if rp is None else rp
    bp = config.BACKTEST if bp is None else bp
    col = code_index(panel) if col is None else col
    day = int(panel.dates[x])
    cash = float(book.cash)
    positions = {int(p.code): p for p in book.positions}
    realized = dict(book.realized)  # 年份 → 已实现盈亏（本笔卖出成交时累加）
    fills: list[Fill] = []
    for order in orders.sells:
        pos = positions.get(int(order.code))
        if pos is None:
            continue
        fill = _settle_sell(order, pos, panel, x, col.get(int(order.code)), day, rp, bp)
        fills.append(fill)
        if fill.filled:
            cash += fill.amount - fill.fee
            year = day // 10000
            realized[year] = float(realized.get(year, 0.0)) + float(fill.pnl)
            del positions[int(order.code)]
        else:
            positions[int(order.code)] = replace(pos, sell_reason=order.reason)
    for order in orders.buys:
        if int(order.code) in positions:
            continue
        fill, pos = _settle_buy(order, panel, x, col.get(int(order.code)), day, cash, rp, bp)
        fills.append(fill)
        if pos is not None:
            cash -= fill.amount + fill.fee
            positions[int(order.code)] = pos
    # dict 保持插入顺序：原有持仓在前（卖出的已删除），新买入的追加在后
    return replace(
        book, cash=cash, positions=tuple(positions.values()), pending=None, settled_through=day, realized=realized
    ), fills


# ---------------------------------------------------------------------------
# 账本文件
# ---------------------------------------------------------------------------


def _orders_to_dict(orders: Orders | None) -> dict | None:
    if orders is None:
        return None
    return {
        "signal_date": int(orders.signal_date),
        "for_date": int(orders.for_date),
        "sells": [vars(o) for o in orders.sells],
        "buys": [vars(o) for o in orders.buys],
    }


def _orders_from_dict(raw) -> Orders | None:
    if raw is None:
        return None
    return Orders(
        signal_date=int(raw["signal_date"]),
        for_date=int(raw["for_date"]),
        sells=tuple(SellOrder(int(o["code"]), int(o["shares"]), float(o["limit"]), str(o["reason"]),
                              bool(o.get("retry", False))) for o in raw.get("sells", [])),
        buys=tuple(BuyOrder(int(o["code"]), int(o["shares"]), float(o["limit"]), float(o["pct"]))
                   for o in raw.get("buys", [])),
    )


def book_to_dict(book: Book) -> dict:
    """账本 → 可写入 JSON 的字典。"""
    return {
        "version": BOOK_VERSION,
        "cash": round(float(book.cash), 4),
        "positions": [vars(p) for p in book.positions],
        "cooldown": {str(k): int(v) for k, v in sorted(book.cooldown.items())},
        "pending": _orders_to_dict(book.pending),
        "settled_through": int(book.settled_through),
        "updated": int(book.updated),
        "realized": {str(int(k)): round(float(v), 4) for k, v in sorted(book.realized.items())},
        "realized_base": {str(int(k)): round(float(v), 4) for k, v in sorted(book.realized_base.items())},
    }


def book_from_dict(raw: dict) -> Book:
    """字典 → 账本；字段缺失或类型不对时抛 ``RotationBookError``。"""
    try:
        positions = tuple(
            Position(int(p["code"]), int(p["shares"]), int(p["entry_date"]), float(p["entry_price"]),
                     float(p["entry_g"]), str(p.get("sell_reason", "") or ""))
            for p in raw.get("positions", [])
        )
        for p in positions:
            if p.shares <= 0 or p.shares % 100 or p.entry_price <= 0 or p.entry_g <= 0:
                raise ValueError(f"持仓字段不合法：{p}")
        return Book(
            cash=float(raw["cash"]),
            positions=positions,
            cooldown={int(k): int(v) for k, v in (raw.get("cooldown") or {}).items()},
            pending=_orders_from_dict(raw.get("pending")),
            settled_through=int(raw.get("settled_through", 0) or 0),
            updated=int(raw.get("updated", 0) or 0),
            # 旧账本没有 realized / realized_base 字段：按空字典处理（2026-12-29 起才开始按年累计）
            realized={int(str(k)): float(v) for k, v in (raw.get("realized") or {}).items()},
            realized_base={int(str(k)): float(v) for k, v in (raw.get("realized_base") or {}).items()},
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RotationBookError(f"账本内容不合法：{exc}") from exc


def book_path(path: Path | str | None = None) -> Path:
    """账本文件路径（默认 ``config.PATHS.rotation_book_file``）。"""
    return Path(config.PATHS.rotation_book_file if path is None else path)


def load_book(path: Path | str | None = None, rp=None) -> Book:
    """读取账本；文件不存在时按 ``ROTATION.CAPITAL`` 新建（只在内存里，``save_book`` 后才落盘）。"""
    rp = config.ROTATION if rp is None else rp
    file_path = book_path(path)
    if not file_path.exists():
        return Book(cash=float(rp.CAPITAL))
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RotationBookError(f"读取账本 {file_path} 失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise RotationBookError(f"账本 {file_path} 顶层不是对象")
    return book_from_dict(raw)


def save_book(book: Book, path: Path | str | None = None) -> Path:
    """原子写入账本（先写 ``.tmp`` 再 ``os.replace``）。"""
    file_path = book_path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = file_path.with_name(file_path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(book_to_dict(book), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, file_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return file_path


# ---------------------------------------------------------------------------
# 每日流程（main.run_scan 调用）
# ---------------------------------------------------------------------------


def _settle_pending(book: Book, panel, col, rp, bp) -> tuple[Book, list[Fill], int, list[str]]:
    """结算账本里的待执行委托（``for_date`` 已到且还没结算过）；返回 (账本, 成交, 结算日, 提示)。"""
    pending = book.pending
    dates = np.asarray(panel.dates)
    if pending is None:
        return book, [], 0, []
    day = int(pending.for_date)
    if day <= int(book.settled_through):
        return replace(book, pending=None), [], 0, []
    if day > int(dates[-1]):
        return book, [], 0, []  # 今天的委托已经生成过（同一天重跑），保持不变
    k = int(np.searchsorted(dates, day))
    if k >= dates.size or int(dates[k]) != day:
        msg = f"待执行委托的日期 {day} 不在行情里，已作废"
        logger.warning(msg)
        return replace(book, pending=None), [], 0, [msg]
    new_book, fills = settle(book, pending, panel, k, rp, bp, col)
    notes = [] if k == dates.size - 1 else [f"补结算了 {day} 的委托（中间有交易日没有运行）"]
    return new_book, fills, day, notes


def _holding_rows(book: Book, feat, panel, t: int, col) -> tuple[dict, ...]:
    """推送用的持仓明细。"""
    rows = []
    dates = np.asarray(panel.dates)
    for pos in book.positions:
        j = col.get(int(pos.code))
        value = position_value(pos, panel, t, col)
        cost = float(pos.shares) * float(pos.entry_price)
        rows.append({
            "code": int(pos.code),
            "shares": int(pos.shares),
            "entry_date": int(pos.entry_date),
            "entry_price": float(pos.entry_price),
            "last_close": int(panel.close_raw[t, j]) / 100.0 if j is not None else float("nan"),
            "value": value,
            "pnl_pct": value / cost - 1.0 if cost > 0 else 0.0,
            "held_days": held_days(pos.entry_date, dates, t),
            "pct": float(feat.pct[t, j]) if j is not None else float("nan"),
            "in_panel": j is not None,
            "sell_reason": pos.sell_reason,
        })
    return tuple(rows)


def run_daily(panel, today: int, next_day: int, industry=None, names=None, industries=None,
              rp=None, bp=None, path: Path | str | None = None) -> RotationResult:
    """每日流程：读账本 → 结算到期委托 → 收盘决策。不写文件（推送成功后由 ``commit`` 写）。"""
    rp = config.ROTATION if rp is None else rp
    bp = config.BACKTEST if bp is None else bp
    dates = np.asarray(panel.dates)
    if int(dates[-1]) != int(today):
        raise ValueError(f"面板最后一天 {int(dates[-1])} 不是今天 {int(today)}")
    col = code_index(panel)
    book, fills, settled, notes = _settle_pending(load_book(path, rp), panel, col, rp, bp)
    for pos in book.positions:
        if int(pos.code) not in col:
            notes.append(f"{int(pos.code):06d} 不在最近的行情里（可能已退市或长期停牌），请手工处理")
    feat = compute_features(panel, rp)
    t = int(dates.size) - 1
    eq = equity(book, panel, t, col)
    year = int(today) // 10000
    if year not in book.realized_base:  # 本年初权益：账本在该年第一次运行时按当日收盘权益记录
        book = replace(book, realized_base={**book.realized_base, year: float(eq)})
    orders = replace(decide(feat, panel, t, book, industry, rp, col), for_date=int(next_day))
    return RotationResult(
        date=int(today), next_date=int(next_day), book=book, orders=orders, fills=tuple(fills),
        settled_date=int(settled), equity=eq,
        holdings=_holding_rows(book, feat, panel, t, col), names=dict(names or {}),
        industries=dict(industries or {}), warnings=tuple(notes),
    )


def commit(result: RotationResult, path: Path | str | None = None) -> Path:
    """推送成功后写回账本：结算后的持仓与现金 + 新委托（同一天重复调用结果相同）。"""
    book = replace(apply_decision(result.book, result.orders), updated=int(result.date))
    return save_book(book, path)


def orders_digest(orders: Orders) -> str:
    """委托摘要（用来判断是否需要发更正推送）。"""
    parts = [f"S{o.code}:{o.shares}:{int(round(o.limit * 100))}" for o in orders.sells]
    parts += [f"B{o.code}:{o.shares}:{int(round(o.limit * 100))}" for o in orders.buys]
    return hashlib.sha256(";".join(parts).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 手工修正账本（main.py rotation-book 子命令）
# ---------------------------------------------------------------------------


def set_cash(book: Book, cash: float) -> Book:
    """手工设置现金。"""
    if not math.isfinite(float(cash)) or float(cash) < 0:
        raise ValueError(f"现金必须 ≥ 0：{cash}")
    return replace(book, cash=float(cash))


def add_position(book: Book, code: int, shares: int, price: float, entry_date: int, panel) -> Book:
    """手工加入（或替换）一笔持仓；G 取买入日的值，买入日不在面板里时取最近一天并记警告。"""
    if int(shares) <= 0 or int(shares) % 100:
        raise ValueError(f"股数必须是 100 的正整数倍：{shares}")
    if float(price) <= 0:
        raise ValueError(f"买入价必须 > 0：{price}")
    col = code_index(panel)
    j = col.get(int(code))
    if j is None:
        raise ValueError(f"{int(code):06d} 不在行情里")
    dates = np.asarray(panel.dates)
    k = int(np.searchsorted(dates, int(entry_date)))
    if k >= dates.size or int(dates[k]) != int(entry_date):
        k = min(max(k, 0), dates.size - 1)
        logger.warning("买入日 %d 不在面板里，复权因子取 %d 的值", int(entry_date), int(dates[k]))
    pos = Position(int(code), int(shares), int(entry_date), float(price), float(panel.g[k, j]))
    others = tuple(p for p in book.positions if int(p.code) != int(code))
    return replace(book, positions=others + (pos,))


def remove_position(book: Book, code: int) -> Book:
    """手工删除一笔持仓（已经卖掉但账本没记上时用）。"""
    others = tuple(p for p in book.positions if int(p.code) != int(code))
    if len(others) == len(book.positions):
        raise ValueError(f"账本里没有 {int(code):06d}")
    return replace(book, positions=others)


def clear_pending(book: Book) -> Book:
    """清空待执行委托。"""
    return replace(book, pending=None)
