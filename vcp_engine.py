"""策略引擎（纯函数，不做 I/O）：A 股规则工具、N1 滚动函数、向量化特征与预筛。

对应 DESIGN_SPEC §4.0–§4.3；本文件目前覆盖 T09，后续任务（T10–T14、T16）
继续在这里追加 ZigZag、条件单、回测、闸门与稳健性检验。

约定：
- 所有计算都在后复权价 ``P^h`` 上进行；阈值参数从传入的 ``sp / rp / bp`` 读取。
- 滚动计算只能调用 ``rolling_sum / rolling_max / rolling_min``（N1）。
- 禁止未来函数：t 日特征只使用 ``[0, t]`` 的数据（R1）。
- 本模块不导入 data_manager（data_manager 需要本模块的涨跌停函数，避免循环导入）。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np

import config
from config import BacktestParams, StrategyParams

logger = logging.getLogger(__name__)

# 主板代码前缀（§3.1；与 data_manager.MAIN_BOARD_PREFIXES 一致，这里复制是因为
# vcp_engine 是纯函数模块，不反向依赖 data_manager）
_MAIN_BOARD_PREFIXES: tuple[str, ...] = ("600", "601", "603", "605", "000", "001", "002", "003")

# §4.2 的 20 日成交额窗口与 §4.5 的 atr20_q 使用 20 日 ATR；§9 参数表没有单列这两个窗口
_AMOUNT_WINDOW = 20
ATR_STOP_WINDOW = 20


# ---------------------------------------------------------------------------
# §4.1 A 股规则工具（整数分运算）
# ---------------------------------------------------------------------------


def limit_up_cents(preclose_cents: int, pct: int = 10) -> int:
    """涨停价（分）：(preclose × (100 + pct) + 50) // 100，四舍五入（§4.1）。"""
    if int(pct) <= 0:
        raise ValueError(f"涨跌幅必须为正数：{pct}")
    return (int(preclose_cents) * (100 + int(pct)) + 50) // 100


def limit_down_cents(preclose_cents: int, pct: int = 10) -> int:
    """跌停价（分）：(preclose × (100 − pct) + 50) // 100，四舍五入（§4.1）。"""
    if not 0 < int(pct) < 100:
        raise ValueError(f"涨跌幅必须在 (0, 100) 内：{pct}")
    return (int(preclose_cents) * (100 - int(pct)) + 50) // 100


def _eps_cents() -> float:
    """TICK_EPS 换算成“分”（N4：容差 0.0005 元 = 0.05 分）。"""
    return float(config.RISK.TICK_EPS) * 100.0


def floor_tick(x: float) -> float:
    """向下取整到最小价位 0.01 元，``TICK_EPS`` 吸收 float32 存储误差（§4.1）。"""
    return math.floor(float(x) * 100.0 + _eps_cents()) / 100.0


def ceil_tick(x: float) -> float:
    """向上取整到最小价位 0.01 元，``TICK_EPS`` 吸收 float32 存储误差（§4.1）。"""
    return math.ceil(float(x) * 100.0 - _eps_cents()) / 100.0


def _rate_at(schedule: tuple[tuple[int, float], ...], date: int) -> float:
    """按生效日期在升序费率表里取费率（第一项生效日期为 0）。"""
    rate = 0.0
    for start, value in schedule:
        if int(date) >= int(start):
            rate = float(value)
        else:
            break
    return rate


def trade_cost(amount: float, side: str, date: int, bp: BacktestParams) -> float:
    """单边交易费用（§4.1）：佣金（含最低 5 元）+ 过户费 + 卖出印花税。

    ``side`` 只能是 ``"buy"`` 或 ``"sell"``；费率和生效日期全部来自 ``bp.FEE_SCHEDULE``。
    """
    value = float(amount)
    if value < 0:
        raise ValueError(f"成交额不能为负：{amount}")
    kind = str(side).lower()
    if kind not in ("buy", "sell"):
        raise ValueError(f"side 必须是 buy/sell：{side!r}")
    if value == 0:
        return 0.0
    commission = max(value * bp.COMMISSION, bp.MIN_COMMISSION)
    transfer = value * _rate_at(bp.transfer_fee_schedule, date)
    stamp = value * _rate_at(bp.stamp_duty_schedule, date) if kind == "sell" else 0.0
    return commission + transfer + stamp


def roundtrip_cost(buy_price: float, sell_price: float, shares: int, date: int, bp: BacktestParams) -> float:
    """买入 + 卖出（同一日期计费）的往返费用（§8）。"""
    qty = int(shares)
    if qty <= 0:
        return 0.0
    buy_amount = float(buy_price) * qty
    sell_amount = float(sell_price) * qty
    return trade_cost(buy_amount, "buy", date, bp) + trade_cost(sell_amount, "sell", date, bp)


# ---------------------------------------------------------------------------
# N1 滚动函数：逐偏移累加（与加载长度、股票数无关的逐位一致结果）
# ---------------------------------------------------------------------------


def _check_window(arr: np.ndarray, w: int) -> None:
    """校验滚动窗口与数组形状。"""
    if not isinstance(w, (int, np.integer)) or int(w) < 1:
        raise ValueError(f"滚动窗口必须是正整数：{w!r}")
    if arr.ndim not in (1, 2):
        raise ValueError(f"只支持 1D/2D 数组：ndim={arr.ndim}")


def rolling_sum(x: np.ndarray, w: int) -> np.ndarray:
    """滚动求和（N1）：前 w−1 行为 NaN，其余为 float64 逐偏移累加的结果。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]  # 视图：前 n−1 行保持 NaN
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        acc += arr[n - 1 - k : T - k]
    return out


def rolling_max(x: np.ndarray, w: int) -> np.ndarray:
    """滚动最大值（N1）：用 ``np.maximum`` 逐偏移合并；窗口内出现 NaN 则结果为 NaN。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        np.maximum(acc, arr[n - 1 - k : T - k], out=acc, casting="unsafe")
    return out


def rolling_min(x: np.ndarray, w: int) -> np.ndarray:
    """滚动最小值（N1）：用 ``np.minimum`` 逐偏移合并；窗口内出现 NaN 则结果为 NaN。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        np.minimum(acc, arr[n - 1 - k : T - k], out=acc, casting="unsafe")
    return out


# ---------------------------------------------------------------------------
# §4.2 指标与 §4.3 向量化预筛（T09）
# ---------------------------------------------------------------------------


def _rolling_mean(x: np.ndarray, w: int) -> np.ndarray:
    """SMA：``rolling_sum(x, w) / w``，结果转为 float32。"""
    acc = rolling_sum(x, w)
    np.divide(acc, float(w), out=acc)
    out = acc.astype(np.float32)
    del acc
    return out


def _is_main_board_code(code: int) -> bool:
    """主板代码判断（§3.1）。"""
    return f"{int(code):06d}"[:3] in _MAIN_BOARD_PREFIXES


def _atr_pct(tr: np.ndarray, w: int, close: np.ndarray) -> np.ndarray:
    """ATR_w / C（float32）：§4.2 的 ATR 用 SMA，不用 Wilder。"""
    acc = rolling_sum(tr, w)
    np.divide(acc, float(w), out=acc)
    out = acc.astype(np.float32)
    np.divide(out, close, out=out)
    del acc
    return out


def _atr_ratio(tr: np.ndarray, short: int, long: int) -> np.ndarray:
    """ATR_short / ATR_long（float32）。"""
    acc_short = rolling_sum(tr, short)
    np.divide(acc_short, float(short), out=acc_short)
    acc_long = rolling_sum(tr, long)
    np.divide(acc_long, float(long), out=acc_long)
    np.divide(acc_short, acc_long, out=acc_short)
    out = acc_short.astype(np.float32)
    del acc_short, acc_long
    return out


def _rs_raw(close: np.ndarray, weights: dict[int, float]) -> np.ndarray:
    """RS_raw(t) = Σ w_k · (C_t / C_{t−k} − 1)，float64；任一窗口缺失则为 NaN。"""
    T, N = close.shape
    total = np.zeros((T, N), dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        for k, weight in sorted(weights.items()):
            step = int(k)
            if step <= 0:
                raise ValueError(f"RS_WEIGHTS 的窗口必须为正数：{k}")
            if step >= T:
                return np.full((T, N), np.nan, dtype=np.float64)
            part = np.full((T, N), np.nan, dtype=np.float32)
            np.divide(close[step:], close[:-step], out=part[step:])
            part[step:] -= 1.0
            total += float(weight) * part
            del part
    return total


def _rs_percentile(rs: np.ndarray, eligible: np.ndarray) -> np.ndarray:
    """逐日横截面百分位（0–100）：只在当日合格且 RS 有效的股票中排名，并列取平均名次。

    ``pct = 平均名次 / 合格数 × 100``（与 pandas ``rank(method="average", pct=True) × 100`` 一致）。
    """
    T, N = rs.shape
    out = np.full((T, N), np.nan, dtype=np.float32)
    for t in range(T):
        idx = np.flatnonzero(eligible[t] & np.isfinite(rs[t]))
        n = idx.size
        if n == 0:
            continue
        values = rs[t, idx]
        order = np.argsort(values, kind="stable")
        ordered = values[order]
        starts = np.flatnonzero(np.r_[True, ordered[1:] != ordered[:-1]])
        ends = np.r_[starts[1:], n]
        avg_rank = (starts + 1.0 + ends) / 2.0  # 1-based 平均名次
        ranks = np.repeat(avg_rank, ends - starts)
        row = np.empty(n, dtype=np.float32)
        row[order] = (ranks / n * 100.0).astype(np.float32)
        out[t, idx] = row
    return out


@dataclass
class Features:
    """§4.2/§4.3 的 T×N 特征（t 行只依赖 ``[0, t]`` 的数据，R1）。

    字段都是 (T, N) 数组，顺序与 ``panel.dates`` / ``panel.codes`` 一致：

    - ``close``：后复权收盘 ``P^h``（直接引用 ``panel.close``，不复制）
    - ``ma50`` / ``ma200``：50 / 200 日均线（float32）
    - ``atr_ratio``：``ATR10 / ATR50``；``atr20_pct`` / ``atr50_pct``：``ATR20 / C``、``ATR50 / C``
    - ``rs_pct``：相对强度百分位（0–100，只在当日 ``eligible`` 中排名）
    - ``vol_ratio``：``mean(V[5]) / mean(V[50])``
    - ``eligible``：主板、非 ST、上市 ≥ MIN_LISTED_BARS 且当日有成交（§4.2 的 E_t）
    - ``traded_60``：近 SUSPEND_LOOKBACK 日全部有成交
    - ``clean``：近 YIZI_LOOKBACK 日没有一字涨停或一字跌停（lim bit0/bit1）
    - ``ma_trend``：``C > MA50 > MA150 > MA200`` 且 MA200 相对 MA_SLOW_RISING_BARS 日前上升
    - ``range_52w``：``C ≥ LOW_52W_MULT·L240`` 且 ``C ≥ HIGH_52W_MULT·H240``
    - ``liquid``：20 日平均成交额 / 20 日最小成交额达标且不复权收盘价 ≥ MIN_PRICE
    """

    dates: np.ndarray
    codes: np.ndarray
    close: np.ndarray
    ma50: np.ndarray
    ma200: np.ndarray
    atr_ratio: np.ndarray
    atr20_pct: np.ndarray
    atr50_pct: np.ndarray
    rs_pct: np.ndarray
    vol_ratio: np.ndarray
    eligible: np.ndarray
    traded_60: np.ndarray
    clean: np.ndarray
    ma_trend: np.ndarray
    range_52w: np.ndarray
    liquid: np.ndarray


def _ma_trend(close: np.ndarray, ma50: np.ndarray, ma200: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """``C > MA50 > MA150 > MA200`` 且 MA200 相对 ``MA_SLOW_RISING_BARS`` 日前上升（bool）。"""
    ma_mid = _rolling_mean(close, sp.MA_MID)
    rising = np.zeros(close.shape, dtype=bool)
    back = int(sp.MA_SLOW_RISING_BARS)
    if back < close.shape[0]:
        rising[back:] = ma200[back:] > ma200[:-back]
    trend = (close > ma50) & (ma50 > ma_mid) & (ma_mid > ma200) & rising
    del ma_mid, rising
    return trend


def _true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """TR(t) = max(H_t, C_{t−1}) − min(L_t, C_{t−1})；第 0 行为 NaN。"""
    prev = np.empty_like(close)
    prev[0] = np.nan
    prev[1:] = close[:-1]
    tr = np.maximum(high, prev)
    tr -= np.minimum(low, prev)
    del prev
    return tr


def _vol_ratio(volume: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """量比 = mean(V[t−VOL_SHORT+1 .. t]) / mean(V[t−VOL_LONG+1 .. t])（float32）。"""
    short = rolling_sum(volume, sp.VOL_SHORT)
    np.divide(short, float(sp.VOL_SHORT), out=short)
    long = rolling_sum(volume, sp.VOL_LONG)
    np.divide(long, float(sp.VOL_LONG), out=long)
    np.divide(short, long, out=short)
    out = short.astype(np.float32)
    del short, long
    return out


def _eligible(
    codes: np.ndarray, traded: np.ndarray, is_st: np.ndarray, listed_days: np.ndarray, sp: StrategyParams
) -> np.ndarray:
    """§4.2 的合格股票 E_t：主板、非 ST、上市 ≥ MIN_LISTED_BARS 个交易日、当日有成交。"""
    main_board = np.fromiter((_is_main_board_code(c) for c in codes), dtype=bool, count=codes.size)
    mask = traded & ~is_st
    mask &= listed_days >= int(sp.MIN_LISTED_BARS)
    mask &= main_board[None, :]
    return mask


def _traded_all(traded: np.ndarray, w: int) -> np.ndarray:
    """近 w 个交易日每天都有成交（窗口内数据不足为 False）。"""
    flags = traded.astype(np.float32)
    lowest = rolling_min(flags, w)
    out = lowest >= 1.0
    del flags, lowest
    return out


def _yizi_clean(lim: np.ndarray, w: int) -> np.ndarray:
    """近 w 个交易日没有一字涨停或一字跌停（lim bit0 = 一字涨停，bit1 = 一字跌停）。"""
    flags = ((lim & np.uint8(3)) != 0).astype(np.float32)
    hit = rolling_max(flags, w)
    out = hit <= 0.0
    del flags, hit
    return out


def _range_52w(close: np.ndarray, high: np.ndarray, low: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """``C ≥ LOW_52W_MULT·L240`` 且 ``C ≥ HIGH_52W_MULT·H240``。"""
    window = int(sp.LOOKBACK_52W)
    top = rolling_max(high, window).astype(np.float32)
    out = close >= np.float32(sp.HIGH_52W_MULT) * top
    del top
    bottom = rolling_min(low, window).astype(np.float32)
    out &= close >= np.float32(sp.LOW_52W_MULT) * bottom
    del bottom
    return out


def _liquidity(amount: np.ndarray, close_raw: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """流动性：20 日最小成交额、20 日平均成交额达标，且不复权收盘价 ≥ MIN_PRICE（元）。"""
    window = _AMOUNT_WINDOW
    min_day = rolling_min(amount, window)
    out = min_day >= float(sp.MIN_DAY_AMOUNT_20)
    del min_day
    avg = rolling_sum(amount, window)
    np.divide(avg, float(window), out=avg)
    out &= avg >= float(sp.MIN_AVG_AMOUNT_20)
    del avg
    out &= close_raw >= int(round(float(sp.MIN_PRICE) * 100.0))
    return out


def compute_features(panel, sp: StrategyParams) -> Features:
    """计算 §4.2/§4.3 的全部 T×N 特征（T09）。

    ``panel`` 只要是带 §3.7 字段的对象即可（data_manager.Panel 或测试替身）。
    中间数组用完立即 ``del``，价格类指标为 float32（§3.8 内存控制）。
    """
    close = np.asarray(panel.close, dtype=np.float32)
    high = np.asarray(panel.high, dtype=np.float32)
    low = np.asarray(panel.low, dtype=np.float32)
    volume = np.asarray(panel.volume, dtype=np.float32)
    amount = np.asarray(panel.amount, dtype=np.float32)
    traded = np.asarray(panel.traded, dtype=bool)
    is_st = np.asarray(panel.is_st, dtype=bool)
    listed = np.asarray(panel.listed_days)
    codes = np.asarray(panel.codes)
    with np.errstate(divide="ignore", invalid="ignore"):
        ma50 = _rolling_mean(close, sp.MA_FAST)
        ma200 = _rolling_mean(close, sp.MA_SLOW)
        ma_trend = _ma_trend(close, ma50, ma200, sp)
        tr = _true_range(high, low, close)
        atr50_pct = _atr_pct(tr, sp.ATR_LONG, close)
        atr_ratio = _atr_ratio(tr, sp.ATR_SHORT, sp.ATR_LONG)
        atr20_pct = _atr_pct(tr, ATR_STOP_WINDOW, close)
        del tr
        vol_ratio = _vol_ratio(volume, sp)
        eligible = _eligible(codes, traded, is_st, listed, sp)
        rs = _rs_raw(close, sp.RS_WEIGHTS)
        rs_pct = _rs_percentile(rs, eligible)
        del rs
        traded_60 = _traded_all(traded, int(sp.SUSPEND_LOOKBACK))
        clean = _yizi_clean(np.asarray(panel.lim, dtype=np.uint8), int(sp.YIZI_LOOKBACK))
        range_52w = _range_52w(close, high, low, sp)
        liquid = _liquidity(amount, np.asarray(panel.close_raw), sp)
    del high, low, volume, amount, traded, is_st, listed
    return Features(
        dates=np.asarray(panel.dates),
        codes=codes,
        close=close,
        ma50=ma50,
        ma200=ma200,
        atr_ratio=atr_ratio,
        atr20_pct=atr20_pct,
        atr50_pct=atr50_pct,
        rs_pct=rs_pct,
        vol_ratio=vol_ratio,
        eligible=eligible,
        traded_60=traded_60,
        clean=clean,
        ma_trend=ma_trend,
        range_52w=range_52w,
        liquid=liquid,
    )


def prefilter(f: Features, panel, sp: StrategyParams) -> np.ndarray:
    """§4.3 第一阶段向量化预筛 → T×N bool（NaN 参与的比较一律为 False）。

    ``panel`` 参数按 §8 契约保留（为后续任务可能的扩展），当前不使用。
    """
    del panel  # 预筛所需信息都已在 Features 里
    mask = f.eligible & f.traded_60 & f.ma_trend & f.range_52w & f.liquid & f.clean
    mask &= f.rs_pct >= np.float32(sp.RS_MIN_PCT)
    mask &= f.atr_ratio <= np.float32(sp.ATR_RATIO_MAX)
    mask &= f.vol_ratio <= np.float32(sp.VOL_RATIO_MAX)
    return mask

