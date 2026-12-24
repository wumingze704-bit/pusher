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
from dataclasses import dataclass, field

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



# ---------------------------------------------------------------------------
# §4.4 ZigZag 拐点与 VCP 判定（T10）
# ---------------------------------------------------------------------------


@dataclass
class VcpPattern:
    """VCP 判定结果（§4.4）。

    ``depths`` 为小数（0.24 表示 24%）；``pivots_idx`` 是收缩拐点在窗口中的下标（H、L 依次排列）。
    """

    pivot: float
    last_low: float
    depths: list[float]
    n_contractions: int
    base_len: int
    delta: float
    pivots_idx: list[int] = field(default_factory=list)


def zigzag(
    h: np.ndarray, l: np.ndarray, delta: float
) -> tuple[list[tuple[str, int, float]], int, tuple | None]:
    """幅度确认的 ZigZag 拐点（§4.4；只看过去，O(n)）。

    返回 ``(pivots, direction, tentative)``：``pivots`` 是已确认的 ``(kind, idx, price)``，
    ``kind`` ∈ {'H','L'}；``direction`` ∈ {-1, 0, +1} 为当前走势方向；
    ``tentative`` 是尚未确认的极值 ``('H'|'L', idx)`` 或 None。已确认的拐点不会被后续 K 线改写。
    """
    if not (float(delta) > 0.0):
        raise ValueError(f"delta 必须 > 0：{delta}")
    hh = np.asarray(h, dtype=np.float64)
    ll = np.asarray(l, dtype=np.float64)
    if hh.ndim != 1 or ll.ndim != 1 or hh.shape != ll.shape:
        raise ValueError("h / l 必须是等长一维数组")
    d = float(delta)
    pivots: list[tuple[str, int, float]] = []
    direction = 0
    hi = lo = 0
    for i in range(1, hh.size):
        if direction == 0:
            if hh[i] > hh[hi]:
                hi = i
            if ll[i] < ll[lo]:
                lo = i
            if hh[hi] >= ll[lo] * (1.0 + d) and lo < hi:
                pivots.append(("L", lo, float(ll[lo])))
                direction = 1
            elif ll[lo] <= hh[hi] * (1.0 - d) and hi < lo:
                pivots.append(("H", hi, float(hh[hi])))
                direction = -1
        elif direction == 1:  # 上升段：同一根 K 线先延伸、后判断反转
            if hh[i] > hh[hi]:
                hi = i
            elif ll[i] <= hh[hi] * (1.0 - d):
                pivots.append(("H", hi, float(hh[hi])))
                direction = -1
                lo = i
        else:  # 下降段：寻找波谷
            if ll[i] < ll[lo]:
                lo = i
            elif hh[i] >= ll[lo] * (1.0 + d):
                pivots.append(("L", lo, float(ll[lo])))
                direction = 1
                hi = i
    tentative = None
    if direction == 1:
        tentative = ("H", hi)
    elif direction == -1:
        tentative = ("L", lo)
    return pivots, direction, tentative


def _vcp_window(h, l, c, v, sp: StrategyParams) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, str]:
    """取窗口（固定 ``VCP_WINDOW`` 根，多于窗口时取最后一段）并检查 NaN；返回 (h, l, c, v, reason)。"""
    arrays = [np.asarray(arr, dtype=np.float64) for arr in (h, l, c, v)]
    if any(arr.ndim != 1 for arr in arrays) or len({arr.size for arr in arrays}) != 1:
        raise ValueError("detect_vcp 需要等长一维的 h / l / c / v")
    w = int(sp.VCP_WINDOW)
    if arrays[0].size < w:
        return arrays[0], arrays[1], arrays[2], arrays[3], f"窗口不足 {w} 根"
    hh, ll, cc, vv = (arr[-w:] for arr in arrays)
    if not all(np.isfinite(arr).all() for arr in (hh, ll, cc, vv)):
        return hh, ll, cc, vv, "窗口内有 NaN"
    return hh, ll, cc, vv, ""


def _vcp_delta(atr50_pct: float, sp: StrategyParams) -> float:
    """δ = clip(ZZ_ATR_MULT × ATR50 / C, ZZ_MIN, ZZ_MAX)；ATR 非法时返回 0。"""
    atr = float(atr50_pct)
    if not np.isfinite(atr):
        return 0.0
    return float(min(max(float(sp.ZZ_ATR_MULT) * atr, float(sp.ZZ_MIN)), float(sp.ZZ_MAX)))



def _vcp_contractions(
    pivots: list[tuple[str, int, float]],
    direction: int,
    tentative: tuple | None,
    hh: np.ndarray,
    ll: np.ndarray,
    p1_idx: int,
    sp: StrategyParams,
    *,
    include_tail: bool,
) -> list[tuple[tuple[str, int, float], tuple[str, int, float]]]:
    """从 P1 开始依次配对 (H_i → 其后第一个 L_i)；``include_tail=True`` 时把末尾未完成的一段也补上。

    末尾未完成的一段 = 「最后的高点 → 之后的最低价」：
    - 最后一个已确认拐点是 'H'（处于下降段）：该 H 之后的低点可能还没被 δ 确认；
    - 仍处上升段（``tentative`` 是未确认的高点）：该高点之后的低点，可以识别幅度小于 δ 的最后一次收缩。
    补上的那一段同样要求高点之后至少有 ``LAST_CONTRACTION_MIN_BARS`` 根 K 线。
    """
    k0 = next(i for i, item in enumerate(pivots) if item[0] == "H" and item[1] == p1_idx)
    seq: list[tuple[tuple[str, int, float], tuple[str, int, float]]] = []
    i = k0
    while i + 1 < len(pivots) and pivots[i][0] == "H" and pivots[i + 1][0] == "L":
        seq.append((pivots[i], pivots[i + 1]))
        i += 2
    if not include_tail:
        return seq
    tail: tuple[int, float] | None = None
    if i < len(pivots) and pivots[i][0] == "H":
        tail = (pivots[i][1], pivots[i][2])
    elif direction == 1 and tentative is not None and tentative[0] == "H":
        tail = (int(tentative[1]), float(hh[tentative[1]]))
    if tail is None:
        return seq
    h_idx, h_price = tail
    if ll.size - 1 - h_idx < int(sp.LAST_CONTRACTION_MIN_BARS):
        return seq
    low_idx = h_idx + 1 + int(np.argmin(ll[h_idx + 1 :]))
    if float(ll[low_idx]) < h_price:
        seq.append((("H", h_idx, h_price), ("L", low_idx, float(ll[low_idx]))))
    return seq


def _vcp_metrics(
    seq: list[tuple[tuple[str, int, float], tuple[str, int, float]]]
) -> tuple[list[float], list[float], list[float]]:
    """由收缩配对算出 (每次回撤 d_i, 每次低点 L_i, 每次高点 H_i)。"""
    highs = [pair[0][2] for pair in seq]
    lows = [pair[1][2] for pair in seq]
    depths = [1.0 - lows[i] / highs[i] for i in range(len(seq))]
    return depths, lows, highs


def _vcp_evaluate(
    seq: list[tuple[tuple[str, int, float], tuple[str, int, float]]],
    hh: np.ndarray,
    cc: np.ndarray,
    vv: np.ndarray,
    p1_price: float,
    sp: StrategyParams,
) -> tuple[list[float], list[float], list[float], str]:
    """校验 §4.4 第 5 步 a–h 的全部条件；返回 (depths, lows, highs, reason)，reason 为空表示通过。"""
    n = cc.size
    n_c = len(seq)
    if n_c < int(sp.N_CONTRACTIONS_MIN):
        return [], [], [], f"收缩次数不足（{n_c} 次）"
    if n_c > int(sp.N_CONTRACTIONS_MAX):
        return [], [], [], f"收缩次数过多（{n_c} 次）"
    depths, lows, highs = _vcp_metrics(seq)
    first, last = depths[0], depths[-1]
    if not float(sp.D1_MIN) <= first <= float(sp.D1_MAX):
        return [], [], [], (
            f"第一次回撤 {first * 100:.1f}% 超出范围"
            f"（{sp.D1_MIN * 100:.0f}%–{sp.D1_MAX * 100:.0f}%）"
        )
    for i in range(1, n_c):
        if depths[i] > float(sp.DECAY_MAX) * depths[i - 1]:
            return [], [], [], (
                f"收缩未递减（第 {i + 1} 次 {depths[i] * 100:.1f}% > 上一次的 {sp.DECAY_MAX * 100:.0f}%）"
            )
    for i in range(1, n_c):
        if lows[i] < lows[i - 1] * (1.0 - float(sp.HIGHER_LOW_TOL)):
            return [], [], [], (
                f"低点下移（第 {i + 1} 次低点 {lows[i]:.2f} 低于上一次 {lows[i - 1]:.2f}）"
            )
    if last > float(sp.LAST_VS_FIRST_MAX) * first:
        return [], [], [], (
            f"最后一次回撤 {last * 100:.1f}% 大于第一次的 {sp.LAST_VS_FIRST_MAX * 100:.0f}%"
        )
    if not float(sp.DLAST_MIN) <= last <= float(sp.DLAST_MAX):
        return [], [], [], (
            f"最后一次回撤 {last * 100:.1f}% 超出范围"
            f"（{sp.DLAST_MIN * 100:.0f}%–{sp.DLAST_MAX * 100:.0f}%）"
        )
    pivot = highs[-1]
    if pivot < float(sp.PIVOT_MIN_OF_BASE) * p1_price:
        return [], [], [], f"枢轴 {pivot:.2f} 低于基底高点的 {sp.PIVOT_MIN_OF_BASE * 100:.0f}%"
    last_low_idx = seq[-1][1][1]
    after_high = float(hh[last_low_idx + 1 :].max()) if last_low_idx + 1 < n else float("-inf")
    cur = float(cc[-1])
    if after_high > pivot or cur > pivot:
        return [], [], [], "已突破枢轴"
    if (pivot - cur) / pivot > float(sp.PIVOT_MAX_DIST):
        return [], [], [], (
            f"收盘价距枢轴 {(pivot - cur) / pivot * 100:.1f}% 超过 {sp.PIVOT_MAX_DIST * 100:.0f}%"
        )
    first_vol = float(vv[seq[0][0][1] : seq[0][1][1] + 1].mean())
    last_vol = float(vv[seq[-1][0][1] : seq[-1][1][1] + 1].mean())
    if not last_vol < first_vol:
        return [], [], [], "最后一次收缩的均量未低于第一次"
    return depths, lows, highs, ""



def _vcp_build(
    seq: list[tuple[tuple[str, int, float], tuple[str, int, float]]],
    hh: np.ndarray,
    cc: np.ndarray,
    vv: np.ndarray,
    p1_idx: int,
    p1_price: float,
    delta: float,
    sp: StrategyParams,
) -> tuple[VcpPattern | None, str]:
    """对给定的收缩序列执行 §4.4 的全部判定并构造 ``VcpPattern``。"""
    if not seq:
        return None, "收缩次数不足（0 次）"
    depths, lows, _, reason = _vcp_evaluate(seq, hh, cc, vv, p1_price, sp)
    if reason:
        return None, reason
    pivots_idx: list[int] = []
    for high_p, low_p in seq:
        pivots_idx.extend([int(high_p[1]), int(low_p[1])])
    pattern = VcpPattern(
        pivot=float(seq[-1][0][2]),
        last_low=float(lows[-1]),
        depths=[float(x) for x in depths],
        n_contractions=len(seq),
        base_len=int(cc.size - p1_idx),
        delta=float(delta),
        pivots_idx=pivots_idx,
    )
    return pattern, ""


def detect_vcp_detail(h, l, c, v, atr50_pct: float, sp: StrategyParams) -> tuple[VcpPattern | None, str]:
    """§4.4 的 VCP 判定：返回 ``(pattern, reason)``。

    通过时 ``reason`` 为空字符串；不通过时 ``pattern`` 为 None，``reason`` 是拒绝原因
    （空仓日的推送与测试都依赖这些原因文字）。所有条件都是比值，与价格尺度无关。

    先用「已确认的成对收缩」判定；不通过时再把末尾未完成的一段（可能小于 δ）作为最后一次收缩
    重新判定。这样既不会把收缩结束后的轻微回落当成新的收缩，也能识别幅度小于 δ 的最后一次收缩。
    """
    hh, ll, cc, vv, reason = _vcp_window(h, l, c, v, sp)
    if reason:
        return None, reason
    delta = _vcp_delta(atr50_pct, sp)
    if delta <= 0.0:
        return None, "ATR 无效"
    n = cc.size
    pivots, direction, tentative = zigzag(hh, ll, delta)
    lo_idx, hi_idx = n - int(sp.BASE_MAX), n - int(sp.BASE_MIN)
    highs = [(idx, price) for kind, idx, price in pivots if kind == "H" and lo_idx <= idx <= hi_idx]
    if not highs:
        return None, "基底窗口内没有已确认的高点"
    p1_idx, p1_price = max(highs, key=lambda item: (item[1], -item[0]))
    if p1_idx + 1 < n and float(hh[p1_idx + 1 :].max()) > p1_price:
        return None, "价格已创新高，不是基底"
    pairs = _vcp_contractions(pivots, direction, tentative, hh, ll, p1_idx, sp, include_tail=False)
    pattern, tail_reason = _vcp_build(pairs, hh, cc, vv, p1_idx, p1_price, delta, sp)
    if pattern is not None:
        return pattern, ""
    with_tail = _vcp_contractions(pivots, direction, tentative, hh, ll, p1_idx, sp, include_tail=True)
    if len(with_tail) > len(pairs):
        pattern, reason2 = _vcp_build(with_tail, hh, cc, vv, p1_idx, p1_price, delta, sp)
        if pattern is not None:
            return pattern, ""
        return None, reason2
    return None, tail_reason


def detect_vcp(h, l, c, v, atr50_pct: float, sp: StrategyParams) -> VcpPattern | None:
    """§4.4 的 VCP 判定：通过返回 ``VcpPattern``，否则返回 None（原因见 ``detect_vcp_detail``）。"""
    pattern, _ = detect_vcp_detail(h, l, c, v, atr50_pct, sp)
    return pattern



# ---------------------------------------------------------------------------
# §4.5 条件单参数与参考股数（T11）
# ---------------------------------------------------------------------------


@dataclass
class OrderPlan:
    """§4.5 条件单参数（价格单位：元；比例字段为小数，0.054 表示 5.4%）。

    ``ref_loss`` / ``one_lot_risk`` 都是止损亏损（含往返费用）；``est_roundtrip_fee`` 是参考股数
    （为 0 时按 1 手）的往返费用，``fee_pct`` 是它占买入金额的比例。
    """

    trigger: float
    buy_limit: float
    stop: float
    stop_pct: float
    ref_shares: int
    ref_loss: float
    est_roundtrip_fee: float
    fee_pct: float
    one_lot_cost: float
    one_lot_risk: float
    one_lot_risk_pct: float
    limit_up_next: float
    notes: list[str] = field(default_factory=list)


@dataclass
class Reject:
    """被拒绝的信号（§4.5、§4.8）：``reason`` 为原因；``scan`` 中附带 code / name / rs_pct。"""

    reason: str
    code: int = 0
    name: str = ""
    rs_pct: float = float("nan")


def _cents(x: float) -> int:
    """价格（元）→ 整数分（N4：价格换算到分后在整数域比较）。"""
    return int(round(float(x) * 100.0))


def _stop_loss(buy_limit: float, stop: float, shares: int, date: int, bp: BacktestParams) -> float:
    """``shares`` 股的止损亏损（含往返费用，§4.5 的 loss(n)）；``shares ≤ 0`` 时为 0。"""
    qty = int(shares)
    if qty <= 0:
        return 0.0
    return qty * (float(buy_limit) - float(stop)) + roundtrip_cost(buy_limit, stop, qty, date, bp)


def position_size(
    buy_limit: float,
    stop: float,
    equity: float,
    cash: float,
    mult: float,
    rp: RiskParams,
    bp: BacktestParams,
    date: int,
) -> int:
    """参考股数（§4.5；实盘与回测共用），返回 100 的整数倍，可能为 0。

    - 风险预算 = ``equity × RISK_PCT × mult``，按止损亏损（含往返费用）向下取整到 100 股；
    - 不足 1 手但 1 手止损亏损 ≤ ``equity × ONE_LOT_RISK_CAP × mult`` 时给 1 手（上限同步乘闸门系数）；
    - 单只仓位不超过 ``MAX_POSITION_PCT``；现金按实际买入费用（含最低佣金）检查。
    """
    limit = float(buy_limit)
    stop_p = float(stop)
    per_share = limit - stop_p
    if per_share <= 0.0 or float(equity) <= 0.0 or float(mult) <= 0.0:
        return 0
    budget = float(equity) * float(rp.RISK_PCT) * float(mult)
    shares = int(math.floor(budget / per_share / 100.0)) * 100
    while shares > 0 and _stop_loss(limit, stop_p, shares, date, bp) > budget:
        shares -= 100
    cap = float(equity) * float(rp.ONE_LOT_RISK_CAP) * float(mult)
    if shares == 0 and _stop_loss(limit, stop_p, 100, date, bp) <= cap:
        shares = 100
    max_by_pct = int(math.floor(float(equity) * float(rp.MAX_POSITION_PCT) / limit / 100.0)) * 100
    shares = min(shares, max_by_pct)
    while shares > 0 and shares * limit + trade_cost(shares * limit, "buy", date, bp) > float(cash):
        shares -= 100
    return max(shares, 0)



def build_order(
    pat,
    close_raw_cents: int,
    atr20_q: float,
    scale: float,
    rp: RiskParams,
    bp: BacktestParams,
    date: int,
    capital: float,
    regime_mult: float,
) -> OrderPlan | Reject:
    """§4.5 条件单参数：返回 ``OrderPlan`` 或 ``Reject``。

    ``scale = 1 / G_t`` 把后复权价换算成 t 日实际价格；``atr20_q`` 是同一尺度下的 20 日 ATR（元）。
    所有价格为整数分（N4），输出满足 ``stop < trigger ≤ buy_limit ≤ limit_up_next`` 且 ``stop > down_next``。
    """
    if pat is None:
        raise ValueError("build_order 需要 VcpPattern")
    if not (float(scale) > 0.0):
        raise ValueError(f"scale 必须 > 0：{scale}")
    anchor = float(scale)  # scale = 1 / G_t：P^h → t 日实际价格
    pct = int(rp.LIMIT_PCT)
    tick = float(rp.TRIGGER_TICK)  # 最小价位 0.01 元
    up_next_c = limit_up_cents(int(close_raw_cents), pct)
    down_next_c = limit_down_cents(int(close_raw_cents), pct)
    up_next = up_next_c / 100.0
    down_next = down_next_c / 100.0
    pivot_q = float(pat.pivot) * anchor
    low_q = float(pat.last_low) * anchor
    trigger = floor_tick(pivot_q) + tick
    if _cents(trigger) >= up_next_c:
        return Reject("突破需涨停")
    buy_limit = min(floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
    stop = max(
        floor_tick(low_q) - tick,
        floor_tick(trigger - float(rp.ATR_STOP_MULT) * float(atr20_q)),
    )
    stop = min(stop, floor_tick(buy_limit * (1.0 - float(rp.MIN_STOP_PCT))))
    stop = max(stop, ceil_tick(buy_limit * (1.0 - float(rp.MAX_STOP_PCT))))
    trigger, buy_limit, stop = round(trigger, 2), round(buy_limit, 2), round(stop, 2)  # 去掉浮点噪声
    trigger_c, buy_c, stop_c = _cents(trigger), _cents(buy_limit), _cents(stop)
    if not (stop_c < trigger_c <= buy_c <= up_next_c) or stop_c <= down_next_c:
        raise AssertionError(
            f"条件单价格不满足约束：stop={stop_c} trigger={trigger_c} buy={buy_c} "
            f"limit_up={up_next_c} limit_down={down_next_c}"
        )
    if rp.EXCLUDE_UNAFFORDABLE and 100.0 * buy_limit > float(capital):
        return Reject("1 手金额超过本金")
    shares = position_size(
        buy_limit, stop, equity=capital, cash=capital, mult=regime_mult, rp=rp, bp=bp, date=int(date)
    )
    lot_qty = 100 if shares <= 0 else int(shares)
    fee = roundtrip_cost(buy_limit, buy_limit, lot_qty, date, bp)
    fee_base = buy_limit * lot_qty
    one_lot_risk = _stop_loss(buy_limit, stop, 100, date, bp)
    return OrderPlan(
        trigger=trigger,
        buy_limit=buy_limit,
        stop=stop,
        stop_pct=(buy_limit - stop) / buy_limit,
        ref_shares=int(shares),
        ref_loss=_stop_loss(buy_limit, stop, shares, date, bp),
        est_roundtrip_fee=fee,
        fee_pct=(fee / fee_base) if fee_base > 0 else 0.0,
        one_lot_cost=100.0 * buy_limit,
        one_lot_risk=one_lot_risk,
        one_lot_risk_pct=(one_lot_risk / float(capital)) if float(capital) > 0 else 0.0,
        limit_up_next=up_next,
        notes=[],
    )



# ---------------------------------------------------------------------------
# §4.7 / §4.8 候选排序与实盘扫描入口（T11）
# ---------------------------------------------------------------------------

_MA50_SLOPE_BARS = 10  # §4.2：MA50 斜率 = MA50_t / MA50_{t−10} − 1（只用于展示）


@dataclass
class RegimeState:
    """市场风险闸门状态（§4.9 / §8）。T11 只产出固定“正常”状态（mult=1），T13 接入 ``market_regime``。"""

    date: int
    mult: float
    level: str
    reasons: list[str]
    metrics: dict


@dataclass
class Candidate:
    """候选股（§4.7、§4.8）：``metrics`` 供推送卡片展示（atr_ratio / vol_ratio / 均线斜率 / pivot_dist）。"""

    code: int
    name: str
    score: float
    rs_pct: float
    pattern: VcpPattern
    plan: OrderPlan
    metrics: dict


@dataclass
class ScanResult:
    """实盘扫描结果（§4.8）。

    ``next_date`` 由调用方（main.py / ``annotate_next_day_ex``）填写：``vcp_engine`` 不做 I/O，
    ``scan`` 不读交易日历，这里固定为 0。
    """

    date: int
    next_date: int
    regime: RegimeState
    funnel: dict
    candidates: list[Candidate]
    compact_list: list
    rejects: list


def _breadth_row(f: Features, t: int) -> float:
    """市场宽度 B_t = #(C > MA50) / #E_t（§4.9，T11 只用于展示；完整闸门在 T13）。"""
    eligible = f.eligible[t]
    n = int(np.count_nonzero(eligible))
    if n == 0:
        return float("nan")
    return int(np.count_nonzero(eligible & (f.close[t] > f.ma50[t]))) / n


def _normal_regime(date: int, breadth: float) -> RegimeState:
    """T11 的固定“正常”闸门（mult=1）；T13 完成后由 ``market_regime`` 取代。"""
    return RegimeState(date=int(date), mult=1.0, level="正常", reasons=[], metrics={"breadth": breadth})


def _score(rs_pct: float, d_last: float, vol_ratio: float, sp: StrategyParams) -> float:
    """§4.7 评分：0.5·RS/100 + 0.25·(1 − d_last/DLAST_MAX) + 0.25·(1 − 量比/VOL_RATIO_MAX)。"""
    return (
        0.5 * float(rs_pct) / 100.0
        + 0.25 * (1.0 - float(d_last) / float(sp.DLAST_MAX))
        + 0.25 * (1.0 - float(vol_ratio) / float(sp.VOL_RATIO_MAX))
    )


def _slope(series: np.ndarray, t: int, j: int, back: int) -> float:
    """``series[t, j] / series[t − back, j] − 1``；数据不足或非法时为 NaN。"""
    if t < back:
        return float("nan")
    now, before = float(series[t, j]), float(series[t - back, j])
    if not (np.isfinite(now) and np.isfinite(before)) or before == 0.0:
        return float("nan")
    return now / before - 1.0


def _candidate_metrics(f: Features, t: int, j: int, pat: VcpPattern, sp: StrategyParams) -> dict:
    """候选股展示用指标（键名与 notifier 的卡片约定一致）。"""
    cur = float(f.close[t, j])
    pivot = float(pat.pivot)
    return {
        "atr_ratio": float(f.atr_ratio[t, j]),
        "vol_ratio": float(f.vol_ratio[t, j]),
        "ma200_slope": _slope(f.ma200, t, j, int(sp.MA_SLOW_RISING_BARS)),
        "ma50_slope": _slope(f.ma50, t, j, _MA50_SLOPE_BARS),
        "pivot_dist": (cur - pivot) / pivot,
    }



def _scan_stock(
    feats: Features,
    panel,
    t: int,
    j: int,
    code: int,
    name: str,
    date: int,
    bp: BacktestParams,
    rp: RiskParams,
    capital: float,
    regime_mult: float,
    sp: StrategyParams,
) -> tuple[Candidate | None, str, bool]:
    """对一只预筛通过的股票做 VCP 判定与条件单：返回 (candidate, 拒绝原因, 是否通过 VCP)。"""
    window = int(sp.VCP_WINDOW)
    start = t - window + 1
    if start < 0:
        return None, f"窗口不足 {window} 根", False
    rows = slice(start, t + 1)
    pat, reason = detect_vcp_detail(
        np.asarray(panel.high)[rows, j],
        np.asarray(panel.low)[rows, j],
        np.asarray(panel.close)[rows, j],
        np.asarray(panel.volume)[rows, j],
        float(feats.atr50_pct[t, j]),
        sp,
    )
    if pat is None:
        return None, reason, False
    g_t = float(np.asarray(panel.g)[t, j])
    raw_close = int(np.asarray(panel.close_raw)[t, j])
    atr20_q = float(feats.atr20_pct[t, j]) * float(raw_close) / 100.0
    if not (g_t > 0.0 and np.isfinite(g_t)):
        return None, "复权因子无效", True
    plan = build_order(pat, raw_close, atr20_q, 1.0 / g_t, rp, bp, date, capital, regime_mult)
    if isinstance(plan, Reject):
        return None, plan.reason, True
    rs_pct = float(feats.rs_pct[t, j])
    candidate = Candidate(
        code=int(code),
        name=str(name or ""),
        score=_score(rs_pct, pat.depths[-1], float(feats.vol_ratio[t, j]), sp),
        rs_pct=rs_pct,
        pattern=pat,
        plan=plan,
        metrics=_candidate_metrics(feats, t, j, pat, sp),
    )
    return candidate, "", True


def scan(
    panel, t_idx: int, sp: StrategyParams, rp: RiskParams, capital: float, names: dict[int, str]
) -> ScanResult:
    """§4.8 实盘扫描入口（T11：闸门固定为“正常”，T13 接入 ``market_regime``）。

    漏斗：合格 → 趋势 → 预筛 → VCP → 条件单，逐级不增（空仓日据此证明系统正常运行）。
    候选股的计算不受闸门影响，闸门只改变参考股数和推送标签。
    """
    dates = np.asarray(panel.dates)
    t = int(t_idx)
    if not 0 <= t < dates.size:
        raise ValueError(f"t_idx 超出范围：{t}（面板长度 {dates.size}）")
    date = int(dates[t])
    feats = compute_features(panel, sp)
    regime = _normal_regime(date, _breadth_row(feats, t))
    mask_row = prefilter(feats, panel, sp)[t]
    eligible_row = feats.eligible[t]
    trend_row = (
        eligible_row
        & feats.ma_trend[t]
        & feats.range_52w[t]
        & (feats.rs_pct[t] >= np.float32(sp.RS_MIN_PCT))
    )
    funnel = {
        "eligible": int(np.count_nonzero(eligible_row)),
        "trend": int(np.count_nonzero(trend_row)),
        "prefilter": int(np.count_nonzero(mask_row)),
        "vcp": 0,
        "order": 0,
    }
    codes = np.asarray(panel.codes)
    name_map = names or {}
    bp = config.BACKTEST
    candidates: list[Candidate] = []
    rejects: list[Reject] = []
    n_vcp = 0
    for j in np.flatnonzero(mask_row):
        jj = int(j)
        code = int(codes[jj])
        name = str(name_map.get(code, "") or "")
        cand, reason, passed = _scan_stock(
            feats, panel, t, jj, code, name, date, bp, rp, float(capital), float(regime.mult), sp
        )
        if passed:
            n_vcp += 1
        if cand is not None:
            candidates.append(cand)
        else:
            rejects.append(Reject(reason, code=code, name=name, rs_pct=float(feats.rs_pct[t, jj])))
    candidates.sort(key=lambda c: (-c.score, c.code))
    rejects.sort(key=lambda r: (-(r.rs_pct if math.isfinite(r.rs_pct) else -1.0), r.code))
    funnel["vcp"] = n_vcp
    funnel["order"] = len(candidates)
    top_n, compact_n = int(rp.TOP_N), int(rp.COMPACT_N)
    compact_list = [
        (c.code, c.name, c.plan.trigger, c.plan.stop) for c in candidates[top_n : top_n + compact_n]
    ]
    return ScanResult(
        date=date,
        next_date=0,
        regime=regime,
        funnel=funnel,
        candidates=candidates,
        compact_list=compact_list,
        rejects=rejects,
    )

