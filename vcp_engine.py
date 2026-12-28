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

import heapq
import logging
import math
from collections import Counter
import dataclasses
from dataclasses import dataclass, field
from types import SimpleNamespace

import numpy as np
import pandas as pd

import config
from config import BacktestParams, StrategyParams

# 策略插件框架（STRATEGIES §2）：公共工具在 strategies/base.py，VCP 在 strategies/vcp.py。
# 这里把原来的名字再导出，既有测试与调用方的接口保持不变。
from strategies import base as strategy_base
from strategies import get_strategies, get_strategy, is_registered
from strategies.base import (
    ENTRY_BREAK_ABOVE,
    ENTRY_DIP_BELOW,
    ENTRY_TYPES,
    ExitSpec,
    OrderPlan,
    Reject,
    Setup,
    Strategy,
    _cents,
    _check_window,
    _col_chunks,
    _eps_cents,
    _is_main_board_code,
    _stop_loss,
    ceil_tick,
    check_plan,
    clamp_stop,
    default_exit,
    floor_tick,
    limit_down_cents,
    limit_up_cents,
    make_order_plan,
    next_day_limits,
    position_size,
    rolling_max,
    rolling_min,
    rolling_sum,
    roundtrip_cost,
    trade_cost,
)
from strategies.indicators import FeatureStub, clear_shared, get_shared
from strategies.vcp import (
    VcpPattern,
    build_order,
    detect_vcp,
    detect_vcp_detail,
    vcp_candidate_metrics,
    vcp_prefilter,
    vcp_score,
    vcp_trend_mask,
    zigzag,
)

logger = logging.getLogger(__name__)

# 主板代码前缀（§3.1；与 data_manager.MAIN_BOARD_PREFIXES 一致，这里复制是因为
# vcp_engine 是纯函数模块，不反向依赖 data_manager）
_MAIN_BOARD_PREFIXES: tuple[str, ...] = strategy_base.MAIN_BOARD_PREFIXES

# §4.2 的 20 日成交额窗口与 §4.5 的 atr20_q 使用 20 日 ATR；§9 参数表没有单列这两个窗口
_AMOUNT_WINDOW = 20
ATR_STOP_WINDOW = 20


# ---------------------------------------------------------------------------
# §4.2 指标与 §4.3 向量化预筛（T09）
# ---------------------------------------------------------------------------


def _rolling_mean(x: np.ndarray, w: int) -> np.ndarray:
    """SMA：``rolling_sum(x, w) / w``，结果转为 float32。

    2D 输入按列分块：每块用 float64 算滚动和、除以 w 后转 float32（与整表 ``rolling_sum`` 再除再转逐位相同），
    避免同时保留整表 float64 的滚动和（33MB）与 float32 结果（17MB）。
    """
    arr = np.asarray(x)
    if arr.ndim == 1:
        acc = rolling_sum(arr, w)
        np.divide(acc, float(w), out=acc)
        return acc.astype(np.float32)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float32)
    if T < n:
        return out
    cols = arr.shape[1]
    step = max(1, int(_FEATURE_CHUNK_ELEMS // max(T, 1)))
    for c0 in range(0, cols, step):
        c1 = min(cols, c0 + step)
        block = np.asarray(arr[:, c0:c1], dtype=np.float64)
        acc = np.empty((T - n + 1, c1 - c0), dtype=np.float64)
        acc[...] = block[n - 1 :]
        for k in range(1, n):
            acc += block[n - 1 - k : T - k]
        np.divide(acc, float(n), out=acc)
        out[n - 1 :, c0:c1] = acc.astype(np.float32)
    return out


def _is_main_board_code(code: int) -> bool:
    """主板代码判断（§3.1）。"""
    return f"{int(code):06d}"[:3] in _MAIN_BOARD_PREFIXES


def _atr_pct(tr: np.ndarray, w: int, close: np.ndarray) -> np.ndarray:
    """ATR_w / C（float32）：§4.2 的 ATR 用 SMA，不用 Wilder。

    按列分块计算（避免整表 float64 滚动和与 float32 结果并存）；逐元素公式不变，结果逐位一致。
    """
    T, N = tr.shape
    n = int(w)
    out = np.full((T, N), np.nan, dtype=np.float32)
    if T < n:
        return out
    for c0, c1 in _col_chunks(T, N):
        acc = rolling_sum(tr[:, c0:c1], n)
        np.divide(acc, float(n), out=acc)
        block = acc.astype(np.float32)
        np.divide(block, close[:, c0:c1], out=block)
        out[:, c0:c1] = block
        del acc, block
    return out


_FEATURE_CHUNK_ELEMS: int = 250_000  # 特征计算按列分块的元素上限（float64 约 2MB/块）


def _col_chunks(rows: int, cols: int):
    """按列分块（每块元素数 ≤ ``_FEATURE_CHUNK_ELEMS``）；逐元素计算顺序不变，结果与整表计算逐位相同。"""
    step = max(1, int(_FEATURE_CHUNK_ELEMS // max(int(rows), 1)))
    for c0 in range(0, int(cols), step):
        yield c0, min(int(cols), c0 + step)


def _atr_ratio(tr: np.ndarray, short: int, long: int) -> np.ndarray:
    """ATR_short / ATR_long（float32）。

    按列分块计算：避免两份 float64 的滚动和（各 33MB）与结果同时占满整表；逐元素公式不变，结果逐位一致。
    """
    T, N = tr.shape
    out = np.full((T, N), np.nan, dtype=np.float32)
    if T < int(long):
        return out
    for c0, c1 in _col_chunks(T, N):
        block = tr[:, c0:c1]
        acc_short = rolling_sum(block, short)
        np.divide(acc_short, float(short), out=acc_short)
        acc_long = rolling_sum(block, long)
        np.divide(acc_long, float(long), out=acc_long)
        np.divide(acc_short, acc_long, out=acc_short)
        out[:, c0:c1] = acc_short.astype(np.float32)
        del acc_short, acc_long
    return out


def _rs_raw(close: np.ndarray, weights: dict[int, float]) -> np.ndarray:
    """RS_raw(t) = Σ w_k · (C_t / C_{t−k} − 1)，float64；任一窗口缺失则为 NaN。

    按列分块计算（``part`` 只在块内分配）；逐元素公式不变，结果逐位一致。
    """
    T, N = close.shape
    total = np.zeros((T, N), dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        for k, weight in sorted(weights.items()):
            step = int(k)
            if step <= 0:
                raise ValueError(f"RS_WEIGHTS 的窗口必须为正数：{k}")
            if step >= T:
                return np.full((T, N), np.nan, dtype=np.float64)
            for c0, c1 in _col_chunks(T, N):
                block = close[:, c0:c1]
                part = np.full((T, c1 - c0), np.nan, dtype=np.float32)
                np.divide(block[step:], block[:-step], out=part[step:])
                part[step:] -= 1.0
                total[:, c0:c1] += float(weight) * part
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
    # 共用指标缓存（STRATEGIES §4）：键是策略的 min_listed，由 strategies.indicators.get_shared 填充
    shared_cache: dict = field(default_factory=dict, repr=False)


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
    np.minimum(low, prev, out=prev)  # 就地取 min，省掉一份整表临时数组
    tr -= prev
    del prev
    return tr


def _vol_ratio(volume: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """量比 = mean(V[t−VOL_SHORT+1 .. t]) / mean(V[t−VOL_LONG+1 .. t])（float32）。

    按列分块计算（避免两份 float64 的滚动和同时占满整表）；逐元素公式不变，结果逐位一致。
    """
    T, N = volume.shape
    short_w, long_w = int(sp.VOL_SHORT), int(sp.VOL_LONG)
    out = np.full((T, N), np.nan, dtype=np.float32)
    if T < long_w:
        return out
    for c0, c1 in _col_chunks(T, N):
        block = volume[:, c0:c1]
        acc_short = rolling_sum(block, short_w)
        np.divide(acc_short, float(short_w), out=acc_short)
        acc_long = rolling_sum(block, long_w)
        np.divide(acc_long, float(long_w), out=acc_long)
        np.divide(acc_short, acc_long, out=acc_short)
        out[:, c0:c1] = acc_short.astype(np.float32)
        del acc_short, acc_long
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
    """近 w 个交易日每天都有成交（窗口内数据不足为 False）。按列分块，避免整表 float64 临时数组。"""
    T, N = traded.shape
    out = np.zeros((T, N), dtype=bool)
    if T < int(w):
        return out
    for c0, c1 in _col_chunks(T, N):
        lowest = rolling_min(traded[:, c0:c1], w)  # 直接传 bool：滚动函数按 0/1 累加
        out[:, c0:c1] = lowest >= 1.0
        del lowest
    return out


def _yizi_clean(lim: np.ndarray, w: int) -> np.ndarray:
    """近 w 个交易日没有一字涨停或一字跌停（lim bit0 = 一字涨停，bit1 = 一字跌停）。按列分块计算。"""
    T, N = lim.shape
    out = np.zeros((T, N), dtype=bool)
    if T < int(w):
        return out
    for c0, c1 in _col_chunks(T, N):
        hit = rolling_max((lim[:, c0:c1] & np.uint8(3)) != 0, w)
        out[:, c0:c1] = hit <= 0.0
        del hit
    return out


def _range_52w(close: np.ndarray, high: np.ndarray, low: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """``C ≥ LOW_52W_MULT·L240`` 且 ``C ≥ HIGH_52W_MULT·H240``。按列分块计算。"""
    T, N = close.shape
    window = int(sp.LOOKBACK_52W)
    out = np.zeros((T, N), dtype=bool)
    if T < window:
        return out
    for c0, c1 in _col_chunks(T, N):
        close_b = close[:, c0:c1]
        top = rolling_max(high[:, c0:c1], window).astype(np.float32)
        part = close_b >= np.float32(sp.HIGH_52W_MULT) * top
        del top
        bottom = rolling_min(low[:, c0:c1], window).astype(np.float32)
        part &= close_b >= np.float32(sp.LOW_52W_MULT) * bottom
        del bottom
        out[:, c0:c1] = part
    return out


def _liquidity(amount: np.ndarray, close_raw: np.ndarray, sp: StrategyParams) -> np.ndarray:
    """流动性：20 日最小成交额、20 日平均成交额达标，且不复权收盘价 ≥ MIN_PRICE（元）。按列分块计算。"""
    T, N = amount.shape
    window = _AMOUNT_WINDOW
    out = np.zeros((T, N), dtype=bool)
    for c0, c1 in _col_chunks(T, N):
        block = amount[:, c0:c1]
        min_day = rolling_min(block, window)
        part = min_day >= float(sp.MIN_DAY_AMOUNT_20)
        del min_day
        avg = rolling_sum(block, window)
        np.divide(avg, float(window), out=avg)
        part &= avg >= float(sp.MIN_AVG_AMOUNT_20)
        del avg
        part &= close_raw[:, c0:c1] >= int(round(float(sp.MIN_PRICE) * 100.0))
        out[:, c0:c1] = part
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
        # 先算临时占内存大的（滚动 max/min 的整表 float64 结果），再算持久特征，压低峰值
        eligible = _eligible(codes, traded, is_st, listed, sp)
        traded_60 = _traded_all(traded, int(sp.SUSPEND_LOOKBACK))
        clean = _yizi_clean(np.asarray(panel.lim, dtype=np.uint8), int(sp.YIZI_LOOKBACK))
        range_52w = _range_52w(close, high, low, sp)
        liquid = _liquidity(amount, np.asarray(panel.close_raw), sp)
        rs = _rs_raw(close, sp.RS_WEIGHTS)
        rs_pct = _rs_percentile(rs, eligible)
        del rs
        tr = _true_range(high, low, close)
        atr50_pct = _atr_pct(tr, sp.ATR_LONG, close)
        atr_ratio = _atr_ratio(tr, sp.ATR_SHORT, sp.ATR_LONG)
        atr20_pct = _atr_pct(tr, ATR_STOP_WINDOW, close)
        del tr
        ma50 = _rolling_mean(close, sp.MA_FAST)
        ma200 = _rolling_mean(close, sp.MA_SLOW)
        ma_trend = _ma_trend(close, ma50, ma200, sp)
        vol_ratio = _vol_ratio(volume, sp)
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

    薄封装：实际逻辑在 ``strategies/vcp.py`` 的 ``vcp_prefilter``（X1 的迁移）。
    """
    del panel  # 预筛所需信息都已在 Features 里
    return vcp_prefilter(f, sp)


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
class ScanSection:
    """一个已启用策略的扫描分节（STRATEGIES §2.6）：策略名、验证状态、闸门系数、候选股。

    ``status`` 取自 ``reports/strategies/STATUS.json``（由调用方通过 ``statuses`` 传入；
    空字符串表示还没有验证记录）。``entry_type`` 是入场类型（决定推送里的条件单写法）。
    """

    name: str
    label: str
    status: str
    regime: RegimeState
    funnel: dict
    candidates: list[Candidate]
    compact_list: list
    rejects: list
    entry_type: str = ENTRY_BREAK_ABOVE
    versions_tested: int = 0  # §6.3：推送 / 报告中显示已测试的版本数（0 表示还没有验证记录）


@dataclass
class ScanResult:
    """实盘扫描结果（§4.8）。

    ``next_date`` 由调用方（main.py / ``annotate_next_day_ex``）填写：``vcp_engine`` 不做 I/O，
    ``scan`` 不读交易日历，这里固定为 0。``sections`` 是每个已启用策略的分节（§2.6）；
    只启用 VCP 时顶层字段与分节完全相同（保持既有推送格式）。
    ``holdings`` 是 T19 的持仓提醒（由 main.py 用 ``evaluate_holdings`` 计算后填入，空列表表示没有持仓）。
    """

    date: int
    next_date: int
    regime: RegimeState
    funnel: dict
    candidates: list[Candidate]
    compact_list: list
    rejects: list
    sections: list[ScanSection] = field(default_factory=list)
    holdings: list = field(default_factory=list)
    rotation: object | None = None  # 短线轮动的当日结果（rotation.RotationResult），未启用时为 None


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
    """§4.7 评分（薄封装 → ``strategies.vcp.vcp_score``）。"""
    return vcp_score(rs_pct, d_last, vol_ratio, sp)


def _slope(series: np.ndarray, t: int, j: int, back: int) -> float:
    """``series[t, j] / series[t − back, j] − 1``；数据不足或非法时为 NaN。"""
    from strategies.vcp import slope

    return slope(series, t, j, back)


def _candidate_metrics(f: Features, t: int, j: int, pat: VcpPattern, sp: StrategyParams) -> dict:
    """候选股展示用指标（薄封装 → ``strategies.vcp.vcp_candidate_metrics``）。"""
    return vcp_candidate_metrics(f, t, j, pat, sp)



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


def _pick_strategies(strategies, sp: StrategyParams) -> list:
    """把 ``strategies`` 参数（None / 名称列表 / 策略对象列表）解析成策略对象列表。"""
    if strategies is None:
        names: list[str] = list(config.ACTIVE_STRATEGIES)
        objects: list = []
    else:
        items = list(strategies)
        objects = [item for item in items if not isinstance(item, str)]
        names = [str(item) for item in items if isinstance(item, str)]
        if objects and names:
            raise ValueError("strategies 不能同时包含策略名和策略对象")
    for name in names:
        if name == "vcp":
            objects.append(get_strategy("vcp", params=sp))  # 保留调用方传入的 VCP 参数（测试会替换）
        else:
            objects.append(get_strategy(name))
    if not objects:
        raise ValueError("至少需要一个策略")
    return objects


def _features_for(panel, strategies: list, sp: StrategyParams):
    """按策略列表准备特征：有 VCP 时计算完整 Features，否则用轻量替身（只需共用指标）。"""
    if any(strategy.name == "vcp" for strategy in strategies):
        return compute_features(panel, sp)
    return FeatureStub(panel)


def _rs_of(feats, strategy, t: int, j: int) -> float:
    """候选 / 未通过股的 RS 百分位（VCP 用 Features；其他策略用共用指标）。"""
    if strategy.name == "vcp" and hasattr(feats, "rs_pct"):
        return float(feats.rs_pct[t, j])
    for item in (getattr(feats, "shared_cache", None) or {}).values():
        return float(item.rs_pct[t, j])
    return float("nan")


def _scan_strategy(
    panel,
    feats,
    strategy,
    t: int,
    date: int,
    bp: BacktestParams,
    rp: RiskParams,
    capital: float,
    regime_mult: float,
    sp: StrategyParams,
    codes: np.ndarray,
    name_map: dict,
) -> tuple[dict, list[Candidate], list[Reject]]:
    """扫描一个策略在 t 日的候选股（§4.8 / §2.6）：返回 (漏斗, 候选股, 未通过判定)。"""
    del date, sp
    steps = strategy.funnel_steps(feats, panel)
    mask_row = np.asarray(strategy.prefilter(feats, panel))[t]
    funnel: dict = {str(key): int(np.count_nonzero(np.asarray(mask)[t])) for key, mask in steps}
    funnel["signal"] = 0
    funnel["order"] = 0
    candidates: list[Candidate] = []
    rejects: list[Reject] = []
    has_detail = hasattr(strategy, "detect_detail")
    for j in np.flatnonzero(mask_row):
        jj = int(j)
        code = int(codes[jj])
        name = str(name_map.get(code, "") or "")
        if has_detail:
            setup, reason = strategy.detect_detail(panel, feats, jj, t)
        else:
            setup = strategy.detect(panel, feats, jj, t)
            reason = "" if setup is not None else "未通过形态判定"
        if setup is None:
            rejects.append(Reject(reason or "未通过形态判定", code=code, name=name, rs_pct=_rs_of(feats, strategy, t, jj)))
            continue
        funnel["signal"] += 1
        plan = strategy.plan(setup, panel, feats, jj, t, rp, bp, float(capital), float(regime_mult))
        if isinstance(plan, Reject):
            rejects.append(Reject(plan.reason, code=code, name=name, rs_pct=_rs_of(feats, strategy, t, jj)))
            continue
        candidates.append(
            Candidate(
                code=code,
                name=name,
                score=float(strategy.score(setup, feats, jj, t)),
                rs_pct=_rs_of(feats, strategy, t, jj),
                pattern=setup.pattern,
                plan=plan,
                metrics=dict(setup.metrics),
            )
        )
    candidates.sort(key=lambda c: (-c.score, c.code))
    rejects.sort(key=lambda r: (-(r.rs_pct if math.isfinite(r.rs_pct) else -1.0), r.code))
    funnel["order"] = len(candidates)
    return funnel, candidates, rejects





def scan(
    panel,
    t_idx: int,
    sp: StrategyParams,
    rp: RiskParams,
    capital: float,
    names: dict[int, str],
    strategies=None,
    statuses: dict[str, str] | None = None,
    bp: BacktestParams | None = None,
    versions: dict[str, int] | None = None,
) -> ScanResult:
    """§4.8 实盘扫描入口（§2.6：逐个运行已启用的策略，每个策略一个分节）。

    漏斗：合格 → 趋势 → 预筛 → 形态 → 条件单，逐级不增（空仓日据此证明系统正常运行）。
    候选股的计算不受闸门影响，闸门只改变参考股数和推送标签。
    """
    dates = np.asarray(panel.dates)
    t = int(t_idx)
    if not 0 <= t < dates.size:
        raise ValueError(f"t_idx 超出范围：{t}（面板长度 {dates.size}）")
    date = int(dates[t])
    bp = config.BACKTEST if bp is None else bp
    picked = _pick_strategies(strategies, sp)
    feats = _features_for(panel, picked, sp)
    codes = np.asarray(panel.codes)
    name_map = names or {}
    top_n, compact_n = int(rp.TOP_N), int(rp.COMPACT_N)
    sections: list[ScanSection] = []
    for strategy in picked:
        regime = _regime_for(panel, feats, sp, rp, bp, t, t, strategy)[0]
        funnel, candidates, rejects = _scan_strategy(
            panel, feats, strategy, t, date, bp, rp, float(capital), float(regime.mult), sp, codes, name_map
        )
        compact_list = [
            (c.code, c.name, c.plan.trigger, c.plan.stop) for c in candidates[top_n : top_n + compact_n]
        ]
        sections.append(
            ScanSection(
                name=str(strategy.name),
                label=str(strategy.label),
                status=str((statuses or {}).get(strategy.name, "")),
                regime=regime,
                funnel=funnel,
                candidates=candidates,
                compact_list=compact_list,
                rejects=rejects,
                entry_type=str(getattr(strategy, "entry_type", ENTRY_BREAK_ABOVE)),
                versions_tested=int((versions or {}).get(str(strategy.name), 0) or 0),
            )
        )
    if len(sections) == 1 and sections[0].name == "vcp":
        sec = sections[0]
        legacy_funnel = dict(sec.funnel)
        legacy_funnel["vcp"] = legacy_funnel.pop("signal")
        return ScanResult(
            date=date,
            next_date=0,
            regime=sec.regime,
            funnel=legacy_funnel,
            candidates=sec.candidates,
            compact_list=sec.compact_list,
            rejects=sec.rejects,
            sections=sections,
        )
    merged_candidates = [cand for sec in sections for cand in sec.candidates]
    merged_rejects = [rej for sec in sections for rej in sec.rejects]
    return ScanResult(
        date=date,
        next_date=0,
        regime=sections[0].regime,
        funnel=sections[0].funnel,
        candidates=merged_candidates,
        compact_list=[],
        rejects=merged_rejects,
        sections=sections,
    )


# ---------------------------------------------------------------------------
# §4.10 离场模拟（T12：组合回测与影子交易共用）
# ---------------------------------------------------------------------------

_LIM_YIZI_UP = 0b00001
_LIM_YIZI_DOWN = 0b00010
_LIM_TOUCH_UP = 0b10000

_LIM_CLOSE_UP = 0b00100

REASON_STOP = "止损"  # 初始或保本止损（开盘低于止损价 / 盘中止损）
REASON_CLOSE_BREAK = "收盘破位"  # 当天卖不出且收盘低于止损价 → 下一个可交易日开盘卖出
REASON_MA20 = "跌破MA20"
REASON_MA10 = "跌破MA10"
REASON_ST = "被ST"
REASON_FORCE = "强制平仓"
REASON_TAKE_PROFIT = "止盈"
REASON_TIME_STOP = "时间止损"
REASON_DONCHIAN = "跌破新低"
_STOP_REASONS: tuple[str, ...] = (REASON_STOP, REASON_CLOSE_BREAK)  # 计为止损的离场原因
EXIT_REASONS: tuple[str, ...] = (
    REASON_STOP,
    REASON_CLOSE_BREAK,
    REASON_MA20,
    REASON_MA10,
    "跌破MA5",
    REASON_ST,
    REASON_FORCE,
    REASON_TAKE_PROFIT,
    REASON_TIME_STOP,
    REASON_DONCHIAN,
)


def ma_exit_reason(n: int) -> str:
    """均线离场的原因文字（VCP 的 20 / 10 与旧常量逐字相同）。"""
    return f"跌破MA{int(n)}"


@dataclass
class ExitResult:
    """一笔交易的离场结果（§4.10 / §8）；组合回测与影子交易共用 ``simulate_exit``。"""

    entry_idx: int
    entry_price: float
    exit_idx: int
    exit_price: float
    reason: str
    r_multiple: float
    fees: float
    stopped_within_5: bool


@dataclass
class _PlanView:
    """``simulate_exit`` 的最小输入：触发价 / 限价 / 止损价、股数与（可选的）离场规格。"""

    trigger: float
    buy_limit: float
    stop: float
    shares: int = 0
    exit: ExitSpec | None = None
    take_profit: float = 0.0
    entry_type: str = ENTRY_BREAK_ABOVE
    strategy: str = "vcp"


@dataclass
class _Position:
    """一笔持仓的状态（离场规则的逐日推进状态）。"""

    j: int
    code: int
    t_signal: int
    entry_idx: int
    entry_date: int
    signal_date: int
    entry_price: float
    shares: int
    stop0: float
    stop: float
    scale: float  # 1 / G_t：P^h → 信号日实际价格
    tightened: bool = False
    pending: str = ""
    regime_mult: float = 1.0
    buy_limit: float = 0.0
    spec: ExitSpec | None = None
    take_profit: float = 0.0
    time_stop_due: int = -1
    strategy: str = "vcp"
    trail_ma: int = 0
    tight_ma: int = 0


def _col_ma(close_col: np.ndarray, w: int) -> np.ndarray:
    """单只股票的 MA_w（float64，N1 逐偏移累加）；前 w−1 根为 NaN。"""
    return rolling_sum(np.asarray(close_col, dtype=np.float64), int(w)) / float(w)


def _plan_shares(plan) -> int:
    """``plan_or_signal`` 中的股数：优先显式 ``shares``，其次 ``ref_shares``，都没有时按 1 手。"""
    for name in ("shares", "ref_shares"):
        value = int(getattr(plan, name, 0) or 0)
        if value > 0:
            return value
    return 100


def _plan_exit(plan, bp: BacktestParams) -> ExitSpec:
    """``plan_or_signal`` 的离场规格；没有给出时用 VCP 的默认规格（``BacktestParams``）。"""
    spec = getattr(plan, "exit", None)
    return default_exit(bp) if spec is None else spec


def _signal_exit(sig, bp: BacktestParams) -> ExitSpec:
    """信号（字典 / 对象）的离场规格；缺失或不是 ``ExitSpec`` 时用 VCP 默认规格。"""
    spec = sig.get("exit") if isinstance(sig, dict) else getattr(sig, "exit", None)
    return spec if isinstance(spec, ExitSpec) else default_exit(bp)


def _entry_fill(panel, j: int, t_signal: int, plan, bp: BacktestParams) -> tuple[float, int] | None:
    """§4.10 / §2.3 入场成交模型：返回 ``(成交价（信号日尺度）, 入场日下标)``，未成交返回 None。"""
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    d = int(t_signal) + 1
    if d >= T or not bool(np.asarray(panel.traded)[d, j]):
        return None  # d 日停牌
    lim = int(np.asarray(panel.lim)[d, j])
    if lim & _LIM_YIZI_UP:
        return None  # 一字涨停 → 不成交
    g_t = float(np.asarray(panel.g)[t_signal, j])
    if not (g_t > 0.0 and math.isfinite(g_t)):
        return None
    g_d = float(np.asarray(panel.g)[d, j])
    factor = g_d / g_t if g_d > 0.0 else 1.0
    open_q = float(panel.open[d, j]) / g_t
    high_q = float(panel.high[d, j]) / g_t
    low_q = float(panel.low[d, j]) / g_t
    trig, buy_limit = float(plan.trigger), float(plan.buy_limit)
    if str(getattr(plan, "entry_type", ENTRY_BREAK_ABOVE)) == ENTRY_DIP_BELOW:
        # 回调低吸：开盘价 ≤ 触发价 → 按开盘价成交；否则最低价 ≤ 触发价 → 按触发价加滑点成交。
        # 与突破买入一致，成交价不得超过当天最高价（最高价恰好等于触发价时只能按最高价成交）。
        if open_q <= trig:
            return open_q, d
        if low_q <= trig:
            return min(trig * (1.0 + float(bp.FILL_SLIPPAGE)), buy_limit, high_q), d
        return None  # 未触发，信号作废
    if high_q < trig:
        return None  # 最高价 < 触发价：未触发，信号作废
    if open_q >= trig:
        if open_q <= buy_limit:
            price = open_q
        elif low_q <= buy_limit:
            price = buy_limit
        else:
            return None  # 开盘跳空高于限价且最低价未回落
    else:
        # 加滑点后的价格不得超过当天最高价（最高价恰好等于触发价时只能按最高价成交）
        price = min(trig * (1.0 + float(bp.FILL_SLIPPAGE)), buy_limit, high_q)
    if lim & _LIM_TOUCH_UP:  # 涨停排队：最高价触及涨停且成交价 ≥ 涨停价 × LIMIT_QUEUE_PCT
        up_q = limit_up_cents(int(np.asarray(panel.preclose_raw)[d, j])) * factor / 100.0
        if price >= up_q * float(bp.LIMIT_QUEUE_PCT):
            return None
    return price, d

def _step_position(panel, pos: _Position, x: int, bp: BacktestParams) -> tuple[float, str] | None:
    """第 ``x`` 个交易日（x > 入场日）的离场判断；返回 (成交价, 原因) 或 None（继续持有）。

    同日处理顺序（§2.4）：1) 前一交易日收盘决定的动作按开盘价卖出；2) 开盘价 ≤ 止损价或
    ≥ 止盈价按开盘价卖出；3) 盘中同时触及止损与止盈按止损处理，只触及止盈按
    ``max(最低价, floor_tick(止盈价 × (1 − FILL_SLIPPAGE)))`` 卖出。
    """
    j = pos.j
    if not bool(np.asarray(panel.traded)[x, j]):
        return None  # 停牌：持有到复牌后第一个交易日
    if int(np.asarray(panel.lim)[x, j]) & _LIM_YIZI_DOWN:
        return None  # 一字跌停：卖不出，顺延到下一个交易日
    open_q = float(panel.open[x, j]) * pos.scale
    low_q = float(panel.low[x, j]) * pos.scale
    if pos.pending:
        return open_q, pos.pending  # 收盘决定的动作：开盘卖出，不论开盘价高低
    if open_q <= pos.stop:
        return open_q, REASON_STOP
    take_profit = float(pos.take_profit)
    if take_profit > 0.0 and open_q >= take_profit:
        return open_q, REASON_TAKE_PROFIT
    if low_q <= pos.stop:
        # 同一天也触及止盈时按止损处理（日线无法知道先后，取较差的结果）
        return max(low_q, floor_tick(pos.stop * (1.0 - float(bp.FILL_SLIPPAGE)))), REASON_STOP
    if take_profit > 0.0:
        high_q = float(panel.high[x, j]) * pos.scale
        if high_q >= take_profit:
            return max(low_q, floor_tick(take_profit * (1.0 - float(bp.FILL_SLIPPAGE)))), REASON_TAKE_PROFIT
    return None


def _update_position(
    panel,
    pos: _Position,
    x: int,
    bp: BacktestParams,
    ma_trail: np.ndarray,
    ma_tight: np.ndarray,
    spec: ExitSpec | None = None,
) -> None:
    """收盘后更新保本上移、移动止盈、时间止损、唐奇安离场与次日开盘卖出标记（R8：最早次日执行）。"""
    j = pos.j
    if not bool(np.asarray(panel.traded)[x, j]):
        return
    exit_spec = pos.spec if spec is None else spec
    if exit_spec is None:
        exit_spec = default_exit(bp)
    close_q = float(panel.close[x, j]) * pos.scale
    risk = pos.entry_price - pos.stop0
    if exit_spec.breakeven_r is not None and risk > 0.0:
        if close_q >= pos.entry_price + float(exit_spec.breakeven_r) * risk:
            fee_total = roundtrip_cost(pos.entry_price, pos.entry_price, pos.shares, pos.entry_date, bp)
            breakeven = ceil_tick(pos.entry_price + fee_total / max(pos.shares, 1))
            pos.stop = max(pos.stop, breakeven)  # 从下一个交易日起生效
    if exit_spec.tighten_gain is not None and exit_spec.tight_ma is not None:
        if close_q >= pos.entry_price * (1.0 + float(exit_spec.tighten_gain)):
            pos.tightened = True
    if close_q < pos.stop:
        pos.pending = REASON_CLOSE_BREAK  # 当天卖不出且收盘跌破止损价 → 下一个可交易日开盘卖出
        return
    if pos.pending:
        return
    tightened = bool(pos.tightened and exit_spec.tight_ma is not None and exit_spec.tighten_gain is not None)
    ma_window = int(exit_spec.tight_ma) if tightened else exit_spec.trail_ma
    if ma_window is not None:
        ma_val = float(ma_tight[x]) if tightened else float(ma_trail[x])
        if math.isfinite(ma_val) and close_q < ma_val * pos.scale:
            pos.pending = ma_exit_reason(int(ma_window))
    if exit_spec.donchian_exit is not None and not pos.pending:
        n = int(exit_spec.donchian_exit)
        if x >= n:
            window = np.asarray(panel.low)[x - n : x, j]
            if np.isfinite(window).all() and close_q < float(window.min()) * pos.scale:
                pos.pending = REASON_DONCHIAN
    if exit_spec.time_stop_days is not None and int(pos.time_stop_due) >= 0 and not pos.pending:
        if x >= int(pos.time_stop_due):
            limit_up = bool(int(np.asarray(panel.lim)[x, j]) & _LIM_CLOSE_UP)
            if bool(exit_spec.hold_while_limit_up) and limit_up:
                pos.time_stop_due = int(x) + 1  # 到期当天收盘涨停 → 顺延 1 天
            else:
                pos.pending = REASON_TIME_STOP
    if bool(np.asarray(panel.is_st)[x, j]):
        pos.pending = REASON_ST


def _exit_result(pos: _Position, exit_idx: int, exit_price: float, reason: str, plan, dates, bp, sp) -> ExitResult:
    """汇总一笔交易的费用与 R（§4.10：R = 扣费后盈亏 / 计划止损亏损（含费））。"""
    shares = int(pos.shares)
    buy_amount = pos.entry_price * shares
    sell_amount = float(exit_price) * shares
    fees = trade_cost(buy_amount, "buy", int(pos.entry_date), bp) + trade_cost(
        sell_amount, "sell", int(dates[exit_idx]), bp
    )
    planned = _stop_loss(float(plan.buy_limit), float(plan.stop), shares, int(pos.entry_date), bp)
    pnl = sell_amount - buy_amount - fees
    stopped = reason in _STOP_REASONS and int(exit_idx) <= int(pos.entry_idx) + int(sp.FAIL_DAYS)
    return ExitResult(
        entry_idx=int(pos.entry_idx),
        entry_price=float(pos.entry_price),
        exit_idx=int(exit_idx),
        exit_price=float(exit_price),
        reason=str(reason),
        r_multiple=float(pnl / planned) if planned > 0 else 0.0,
        fees=float(fees),
        stopped_within_5=bool(stopped),
    )



def _ma_arrays(close_col: np.ndarray, spec: ExitSpec) -> tuple[np.ndarray, np.ndarray]:
    """按离场规格准备两条均线（未使用的用 NaN 数组占位）。"""
    T = int(np.asarray(close_col).size)
    nan = np.full(T, np.nan)
    ma_trail = _col_ma(close_col, int(spec.trail_ma)) if spec.trail_ma else nan
    ma_tight = _col_ma(close_col, int(spec.tight_ma)) if spec.tight_ma else nan
    return ma_trail, ma_tight


def _initial_take_profit(spec: ExitSpec, plan, entry_price: float) -> float:
    """止盈价：策略直接给出的优先，否则按 ``take_profit_pct`` 从入场价计算（取整到最小价位）。"""
    given = float(getattr(plan, "take_profit", 0.0) or 0.0)
    if given > 0.0:
        return given
    if spec.take_profit_pct is not None:
        return floor_tick(float(entry_price) * (1.0 + float(spec.take_profit_pct)))
    return 0.0


def simulate_exit(panel, j: int, t_signal: int, plan_or_signal, bp: BacktestParams, sp: StrategyParams) -> ExitResult | None:
    """§4.10 入场成交模型 + 离场规则（§2.4 的 ``ExitSpec``）：独立模拟一笔交易。

    信号日为 ``t_signal``，入场日是 ``t_signal + 1``；成交价与持仓期间的价格都换算到信号日尺度
    ``P^h_x / G_t``（d 日除权等价于条件单已按 §4.6 换算）。未成交（停牌 / 一字涨停 / 未触发 /
    跳空高于限价 / 涨停排队）返回 None。数据结束时按最后一个收盘价强制平仓。
    """
    fill = _entry_fill(panel, j, int(t_signal), plan_or_signal, bp)
    if fill is None:
        return None
    entry_price, d = fill
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    close_col = np.asarray(panel.close)[:, j]
    spec = _plan_exit(plan_or_signal, bp)
    ma_trail, ma_tight = _ma_arrays(close_col, spec)
    time_stop_due = d + int(spec.time_stop_days) if spec.time_stop_days is not None else -1
    pos = _Position(
        j=int(j),
        code=int(np.asarray(panel.codes)[j]),
        t_signal=int(t_signal),
        entry_idx=d,
        entry_date=int(dates[d]),
        signal_date=int(dates[int(t_signal)]),
        entry_price=float(entry_price),
        shares=_plan_shares(plan_or_signal),
        stop0=float(plan_or_signal.stop),
        stop=float(plan_or_signal.stop),
        scale=1.0 / float(np.asarray(panel.g)[int(t_signal), j]),
        buy_limit=float(getattr(plan_or_signal, "buy_limit", 0.0)),
        spec=spec,
        take_profit=_initial_take_profit(spec, plan_or_signal, float(entry_price)),
        time_stop_due=time_stop_due,
        strategy=str(getattr(plan_or_signal, "strategy", "vcp")),
    )
    _update_position(panel, pos, d, bp, ma_trail, ma_tight, spec)
    exit_idx: int | None = None
    exit_price = 0.0
    reason = REASON_FORCE
    for x in range(d + 1, T):
        hit = _step_position(panel, pos, x, bp)
        if hit is not None:
            exit_price, reason = hit
            exit_idx = x
            break
        _update_position(panel, pos, x, bp, ma_trail, ma_tight, spec)
    if exit_idx is None:
        exit_idx = T - 1
        exit_price = float(np.asarray(panel.close)[T - 1, j]) * pos.scale
        reason = REASON_FORCE
    return _exit_result(pos, exit_idx, exit_price, reason, plan_or_signal, dates, bp, sp)



# ---------------------------------------------------------------------------
# §4.9 市场风险闸门（T13）
# ---------------------------------------------------------------------------

_EW_MA_WINDOW = 50  # §4.9：ew_below_ma50 的窗口 [t−49, t]
_LIM_CLOSE_DOWN = 0b01000  # lim bit3 = 收盘跌停


def _regime_metrics(panel, f: Features, sp: StrategyParams, eligible=None, ma50=None, close=None) -> dict[str, np.ndarray]:
    """§4.9 市场指标（在 E_t 上计算，计数用整数、求和用 ``math.fsum``）。返回各指标的长度 T 数组。

    ``eligible / ma50 / close`` 缺省取 VCP 的 Features；其他策略传入自己 ``min_listed`` 下的
    ``E_t`` 与 MA50（STRATEGIES §3.3）。
    """
    # 不做整表向上转型（float32→float64 / int32→int64 各 33.5MB）：比较在原生 dtype 上进行（数值不变）；
    # ew_ret 逐只用 Python float（等价于原来的 float64 除法）。
    close = np.asarray(f.close) if close is None else np.asarray(close)
    eligible = np.asarray(f.eligible if eligible is None else eligible, dtype=bool)
    ma50 = np.asarray(f.ma50 if ma50 is None else ma50)
    traded = np.asarray(panel.traded, dtype=bool)
    close_raw = np.asarray(panel.close_raw)
    pre_raw = np.asarray(panel.preclose_raw)
    lim = np.asarray(panel.lim, dtype=np.uint8)
    T = close.shape[0]
    breadth = np.full(T, np.nan)
    ew_ret = np.full(T, np.nan)
    down_share = np.full(T, np.nan)
    limdown = np.full(T, np.nan)
    for t in range(T):
        idx = np.flatnonzero(eligible[t])
        n = int(idx.size)
        if n == 0:
            continue
        breadth[t] = int(np.count_nonzero(close[t, idx] > ma50[t, idx])) / n
        down_share[t] = int(np.count_nonzero(close_raw[t, idx] < pre_raw[t, idx])) / n
        limdown[t] = int(np.count_nonzero(lim[t, idx] & _LIM_CLOSE_DOWN)) / n
        if t >= 1:
            ok = idx[traded[t - 1, idx] & (close[t - 1, idx] > 0)]
            if ok.size:
                ew_ret[t] = math.fsum(float(close[t, j]) / float(close[t - 1, j]) - 1.0 for j in ok) / n
    ew_below = np.zeros(T, dtype=bool)
    vol20 = np.full(T, np.nan)
    vol_pctl = np.full(T, np.nan)
    win = int(sp.VOL_WIN)
    span = int(sp.VOL_PCTL_WIN)
    for t in range(T):
        if t >= _EW_MA_WINDOW:
            seg = ew_ret[t - _EW_MA_WINDOW + 1 : t + 1]
            if np.isfinite(seg).all():
                level = np.multiply.accumulate(1.0 + seg)
                ew_below[t] = bool(level[-1] < math.fsum(level.tolist()) / _EW_MA_WINDOW)
        if t >= win:
            seg = ew_ret[t - win + 1 : t + 1]
            if np.isfinite(seg).all():
                mean = math.fsum(seg.tolist()) / win
                var = math.fsum((x - mean) ** 2 for x in seg.tolist()) / win
                vol20[t] = math.sqrt(var)
        if t >= win + span - 2:
            seg = vol20[t - span + 1 : t + 1]
            if np.isfinite(seg).all():
                v = vol20[t]
                less = int(np.count_nonzero(seg < v))
                equal = int(np.count_nonzero(seg == v))
                vol_pctl[t] = 100.0 * (less + 0.5 * equal) / span
    return {
        "breadth": breadth,
        "ew_ret": ew_ret,
        "down_share": down_share,
        "limdown": limdown,
        "ew_below_ma50": ew_below,
        "vol20": vol20,
        "vol_pctl": vol_pctl,
    }


def _shadow_trades(
    panel,
    f: Features,
    sp: StrategyParams,
    rp: RiskParams,
    bp: BacktestParams,
    s_from: int,
    s_to: int,
    strategy=None,
    capacity: int | None = None,
) -> list[dict]:
    """§4.9 影子交易：第一阶段全部信号（不经闸门、不受资金约束），s+1 日按 §4.10 成交模型触发。

    ``strategy`` 缺省为 VCP（用 ``sp`` 作参数）；其他策略的影子交易用它自己的 ``prefilter`` /
    ``detect`` / ``plan``，闸门的健康度规则因此按策略分别计算（STRATEGIES §3.3）。

    **同时持仓名额上限**（2026-12-26）：影子交易同时占用的名额不超过 ``capacity``（默认
    ``rp.MAX_POSITIONS``），同一信号日按评分取前列，名额的占用规则与组合回测一致
    （入场日 ``d`` 到离场日 ``exit_idx`` 都占用名额）。资金约束仍然不设。
    这样「影子回撤 ≥ 7R ≈ 1.5% 风险下账户回撤 10%」的对应关系才对高信号策略成立
    （否则一天几十上百笔独立影子交易会把 R 累计放大到上千 R，闸门永远「暂停」）。
    ``capacity <= 0`` 表示不限制（旧行为，供对照）。
    """
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    strat = get_strategy("vcp", params=sp) if strategy is None else strategy
    mask = np.asarray(strat.prefilter(f, panel))
    capital = float(bp.SHADOW_CAPITAL)
    cap = int(rp.MAX_POSITIONS if capacity is None else capacity)
    candidates: list[tuple[int, float, int, dict]] = []  # (entry_idx, -score, code, trade)
    for s in range(max(int(s_from), 0), min(int(s_to), T - 1) + 1):
        rows = np.flatnonzero(mask[s])
        if rows.size == 0:
            continue
        picked: list[tuple[int, object]] = []
        for j in rows:
            jj = int(j)
            setup = strat.detect(panel, f, jj, s)
            if setup is None:
                continue
            picked.append((jj, setup))
        if not picked:
            continue
        scores = _day_scores(strat, picked, f, s)
        for (jj, setup), score in zip(picked, scores):
            plan = strat.plan(setup, panel, f, jj, s, rp, bp, capital, 1.0)
            if isinstance(plan, Reject):
                continue
            shares = position_size(plan.buy_limit, plan.stop, capital, capital, 1.0, rp, bp, int(dates[s]))
            if shares <= 0:
                shares = 100  # 参考股数为 0 时按 1 手（§4.9）
            view = _PlanView(
                plan.trigger, plan.buy_limit, plan.stop, int(shares), plan.exit, plan.take_profit,
                plan.entry_type, plan.strategy,
            )
            res = simulate_exit(panel, jj, s, view, bp, sp)
            if res is None:
                continue
            trade = {
                "code": int(np.asarray(panel.codes)[jj]),
                "signal_idx": s,
                "entry_idx": int(res.entry_idx),
                "exit_idx": int(res.exit_idx),
                "known5_idx": int(min(res.exit_idx, res.entry_idx + int(sp.FAIL_DAYS))),
                "r": float(res.r_multiple),
                "reason": res.reason,
                "stopped5": bool(res.stopped_within_5),
                "shares": int(shares),
            }
            candidates.append((int(res.entry_idx), -float(score), int(trade["code"]), trade))
    if cap <= 0:
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in candidates]
    # 名额占用：入场日 d 到离场日 exit_idx 都占用一个名额（与组合回测的 slots 口径一致）
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    out: list[dict] = []
    exits: list[int] = []  # 已选中交易中仍占用名额的离场日（最小堆）
    for entry_idx, _neg_score, _code, trade in candidates:
        while exits and exits[0] < entry_idx:
            heapq.heappop(exits)
        if len(exits) >= cap:
            continue
        heapq.heappush(exits, int(trade["exit_idx"]))
        out.append(trade)
    out.sort(key=lambda item: (int(item["entry_idx"]), int(item["code"])))
    return out


def _shadow_stats_at(t: int, trades: list[dict], sp: StrategyParams) -> dict:
    """t 日可见的影子交易统计：突破失败率、连续止损、累计 R 回撤（只用 t 日已知的结果）。"""
    lookback = int(sp.SHADOW_LOOKBACK)
    window = [x for x in trades if t - lookback + 1 <= x["entry_idx"] <= t]
    known = sorted((x for x in window if x["known5_idx"] <= t), key=lambda x: (x["entry_idx"], x["code"]))
    closed = sorted(
        (x for x in window if x["exit_idx"] <= t), key=lambda x: (x["exit_idx"], x["entry_idx"], x["code"])
    )
    recent = known[-int(sp.FAIL_N) :]
    fail_rate = float("nan")
    if len(recent) >= int(sp.FAIL_MIN):
        fail_rate = sum(1 for x in recent if x["stopped5"]) / len(recent)
    consec = 0
    for x in reversed(closed):
        if x["reason"] in _STOP_REASONS:
            consec += 1
        else:
            break
    peak = cum = dd = 0.0
    for x in closed:
        cum += x["r"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return {
        "fail_rate": fail_rate,
        "known": len(recent),
        "consec_stops": consec,
        "drawdown_r": dd,
        "closed": len(closed),
    }


def _mmdd(day: int) -> str:
    """20250707 → '07-07'。"""
    text = f"{int(day):08d}"
    return f"{text[4:6]}-{text[6:]}"


def _pre_holiday(t: int, dates: np.ndarray, sp: StrategyParams) -> bool:
    """t 是否间隔 ≥ ``HOLIDAY_GAP_DAYS`` 个自然日的休市之前的最后 ``HOLIDAY_PRE_BARS`` 个交易日之一。"""
    T = int(dates.size)
    gap = int(sp.HOLIDAY_GAP_DAYS)
    pre = int(sp.HOLIDAY_PRE_BARS)
    for k in range(1, pre + 1):
        if t + k < T and int(dates[t + k]) - int(dates[t + k - 1]) >= gap:
            return True
    return False


def _regime_state(
    t: int, dates: np.ndarray, m: dict, stats_at, sp: StrategyParams, exempt: frozenset = frozenset()
) -> RegimeState:
    """单个交易日的闸门状态（§4.9 规则表）：区间内任一天成立即生效，mult = min(生效规则的系数)。

    ``exempt`` 是策略豁免的市场类规则名（STRATEGIES §3.3）；健康度规则（影子交易）不可豁免。
    """
    if not bool(sp.REGIME_ENABLED):
        return RegimeState(
            date=int(dates[t]), mult=1.0, level="正常", reasons=[], metrics={"breadth": float(m["breadth"][t])}
        )
    rec = max(int(sp.RECOVER_DAYS), 1)
    reasons: list[str] = []
    actions: list[float] = []

    def hit(flag, span: int) -> int | None:
        for s in range(t, max(t - int(span) + 1, 0) - 1, -1):
            if flag(s):
                return s
        return None

    def _b(s: int) -> float:
        return float(m["breadth"][s])

    s = hit(lambda k: math.isfinite(_b(k)) and _b(k) < float(sp.BREADTH_HALF), rec)
    if s is not None and "宽度偏弱" not in exempt:
        actions.append(0.5)
        reasons.append(f"宽度偏弱：宽度 {_b(s) * 100:.0f}%（{_mmdd(dates[s])}）")
    s = hit(lambda k: math.isfinite(_b(k)) and _b(k) < float(sp.BREADTH_STOP), rec)
    if s is not None and "宽度极弱" not in exempt:
        actions.append(0.0)
        reasons.append(f"宽度极弱：宽度 {_b(s) * 100:.0f}%（{_mmdd(dates[s])}）")

    def _panic(k: int) -> bool:
        ld = float(m["limdown"][k])
        if math.isfinite(ld) and ld >= float(sp.PANIC_LIMDOWN):
            return True
        ds, er = float(m["down_share"][k]), float(m["ew_ret"][k])
        return (
            math.isfinite(ds)
            and math.isfinite(er)
            and ds >= float(sp.PANIC_DOWN_SHARE)
            and er <= float(sp.PANIC_EW_RET)
        )

    s = hit(_panic, int(sp.PANIC_HOLD))
    if s is not None and "恐慌" not in exempt:
        ld = float(m["limdown"][s])
        if math.isfinite(ld) and ld >= float(sp.PANIC_LIMDOWN):
            detail = f"跌停占比 {ld * 100:.1f}%"
        else:
            detail = f"下跌占比 {float(m['down_share'][s]) * 100:.0f}%、等权 {float(m['ew_ret'][s]) * 100:.1f}%"
        actions.append(0.0)
        reasons.append(f"恐慌：{detail}（{_mmdd(dates[s])}）")
    s = hit(
        lambda k: bool(m["ew_below_ma50"][k]) and math.isfinite(_b(k)) and _b(k) < float(sp.TREND_BREAK_BREADTH),
        rec,
    )
    if s is not None and "趋势破坏" not in exempt:
        actions.append(0.0)
        reasons.append(f"趋势破坏：等权指数跌破 MA50，宽度 {_b(s) * 100:.0f}%（{_mmdd(dates[s])}）")
    s = hit(lambda k: math.isfinite(float(m["vol_pctl"][k])) and float(m["vol_pctl"][k]) >= float(sp.VOL_PCTL_HALF), rec)
    if s is not None and "波动放大" not in exempt:
        actions.append(0.5)
        reasons.append(f"波动放大：20 日波动率百分位 {float(m['vol_pctl'][s]):.0f}（{_mmdd(dates[s])}）")

    def _fail(k: int) -> bool:
        stats = stats_at(k)
        rate = float(stats["fail_rate"])
        return int(stats["known"]) >= int(sp.FAIL_MIN) and math.isfinite(rate) and rate >= float(sp.FAIL_RATE)

    s = hit(_fail, rec)
    if s is not None:
        st = stats_at(s)
        actions.append(0.5)
        reasons.append(f"突破失败率 {float(st['fail_rate']) * 100:.0f}%（最近 {int(st['known'])} 笔 5 日内止损）（{_mmdd(dates[s])}）")
    s = hit(lambda k: int(stats_at(k)["consec_stops"]) >= int(sp.CONSEC_STOPS), rec)
    if s is not None:
        actions.append(0.5)
        reasons.append(f"连续止损 {int(stats_at(s)['consec_stops'])} 笔（{_mmdd(dates[s])}）")
    s = hit(lambda k: float(stats_at(k)["drawdown_r"]) >= float(sp.SHADOW_DD_R), int(sp.SHADOW_DD_HOLD))
    if s is not None:
        actions.append(0.0)
        reasons.append(f"影子回撤 {float(stats_at(s)['drawdown_r']):.1f}R（{_mmdd(dates[s])}）")
    if bool(sp.HOLIDAY_RULE) and "长假前" not in exempt and _pre_holiday(t, dates, sp):
        actions.append(0.0)
        reasons.append("长假前")
    mult = min(actions) if actions else 1.0
    level = "暂停" if mult <= 0.0 else ("减半" if mult < 1.0 else "正常")
    stats_t = stats_at(t)
    metrics = {
        "breadth": float(m["breadth"][t]),
        "ew_ret": float(m["ew_ret"][t]),
        "down_share": float(m["down_share"][t]),
        "limdown": float(m["limdown"][t]),
        "ew_below_ma50": bool(m["ew_below_ma50"][t]),
        "vol20": float(m["vol20"][t]),
        "vol_pctl": float(m["vol_pctl"][t]),
        "fail_rate": float(stats_t["fail_rate"]),
        "consec_stops": int(stats_t["consec_stops"]),
        "drawdown_r": float(stats_t["drawdown_r"]),
    }
    return RegimeState(date=int(dates[t]), mult=float(mult), level=level, reasons=reasons, metrics=metrics)


def market_regime(
    panel,
    f: Features,
    sp: StrategyParams,
    rp: RiskParams,
    bp: BacktestParams,
    t_from: int,
    t_to: int,
    strategy=None,
) -> list[RegimeState]:
    """§4.9 市场风险闸门：返回 ``[t_from, t_to]`` 内每个交易日的 ``RegimeState``（只用当天已知的信息）。

    - 市场指标见 ``_regime_metrics``；影子交易由第一阶段信号按 §4.10 独立模拟（股数用 ``SHADOW_CAPITAL``，
      为 0 时 1 手），只在结果已知的那天起计入；
    - ``REGIME_ENABLED=False`` 时固定「正常」（mult = 1），仍计算市场指标用于推送展示；
    - 全部指标都是固定长度窗口的纯函数（R2 / R6 / R9）：加载长度不同时逐位相等；
    - ``strategy`` 缺省为 VCP；其他策略按自己的 ``min_listed`` 计算 ``E_t``、按自己的影子交易
      计算健康度规则，并豁免 ``strategy.regime_exempt`` 中的市场类规则（STRATEGIES §3.3）。
    """
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    lo, hi = max(int(t_from), 0), min(int(t_to), T - 1)
    if hi < lo:
        return []
    strat = get_strategy("vcp", params=sp) if strategy is None else strategy
    exempt = frozenset(getattr(strat, "regime_exempt", ()) or ())
    if strat.name == "vcp":
        m = _regime_metrics(panel, f, sp)
    else:
        shared = get_shared(f, panel, int(strat.min_listed), sp)
        m = _regime_metrics(panel, f, sp, eligible=shared.eligible, ma50=shared.ma(50), close=shared.close)
    enabled = bool(sp.REGIME_ENABLED)
    trades: list[dict] = []
    if enabled:
        trades = _shadow_trades(
            panel, f, sp, rp, bp, max(lo - int(sp.SHADOW_LOOKBACK), 0), hi, strategy=strat
        )
    cache: dict[int, dict] = {}

    def stats_at(s: int) -> dict:
        if s not in cache:
            cache[s] = _shadow_stats_at(s, trades, sp)
        return cache[s]

    out: list[RegimeState] = []
    for t in range(lo, hi + 1):
        if not enabled:
            out.append(
                RegimeState(
                    date=int(dates[t]),
                    mult=1.0,
                    level="正常",
                    reasons=[],
                    metrics={"breadth": float(m["breadth"][t])},
                )
            )
        else:
            out.append(_regime_state(t, dates, m, stats_at, sp, exempt))
    return out


def _regime_for(panel, f, sp, rp, bp, t_from: int, t_to: int, strategy=None) -> list[RegimeState]:
    """按策略取闸门状态（``scan`` / 回测的统一入口）。"""
    return market_regime(panel, f, sp, rp, bp, t_from, t_to, strategy=strategy)


# ---------------------------------------------------------------------------
# §4.10 回测（T12）
# ---------------------------------------------------------------------------

_SIGNAL_COLUMNS: tuple[str, ...] = (
    "date", "t_idx", "code", "j", "score", "rs_pct", "trigger", "buy_limit", "stop", "stop_pct",
    "ref_shares", "one_lot_risk",
    "strategy", "entry_type", "take_profit", "exit", "strategy_order",
)
_SHADOW_COLUMNS: tuple[str, ...] = (
    "date", "code", "t_idx", "filled", "shares", "entry_date", "exit_date", "entry_price", "exit_price",
    "reason", "r_multiple", "fees", "stopped_within_5",
)
_TRADE_COLUMNS: tuple[str, ...] = (
    "code", "signal_date", "entry_date", "exit_date", "entry_price", "exit_price", "shares", "stop",
    "buy_limit", "planned_loss", "fees", "pnl", "r_multiple", "reason", "hold_days", "regime_mult", "return_pct",
    "strategy",
)


@dataclass
class BacktestResult:
    """§4.10 / §8 回测结果：``audit`` 由 ``audit_trades`` 填写，``robustness`` 由 ``robustness`` 填写。"""

    summary: dict
    trades: pd.DataFrame
    equity: pd.DataFrame
    signals: pd.DataFrame
    shadow: pd.DataFrame
    regime: pd.DataFrame
    audit: dict = field(default_factory=dict)
    robustness: dict | None = None


class AuditError(Exception):
    """逐笔自动审计不通过（§4.11）。"""


def _resolve_range(panel, start: int, end: int) -> tuple[int, int]:
    """把日期区间 ``[start, end)`` 换算成面板下标 ``[i0, i1)``。"""
    dates = np.asarray(panel.dates)
    i0 = int(np.searchsorted(dates, int(start), side="left"))
    i1 = int(np.searchsorted(dates, int(end), side="left"))
    return max(min(i0, int(dates.size)), 0), max(min(i1, int(dates.size)), 0)


def _signal_row(panel, feats: Features, t: int, j: int, sp, rp, bp, capital: float):
    """对 (t, j) 做 VCP 判定与条件单（不含闸门）：返回信号字典或 None。"""
    window = int(sp.VCP_WINDOW)
    if t + 1 - window < 0:
        return None
    sl = slice(t - window + 1, t + 1)
    pat = detect_vcp(
        np.asarray(panel.high)[sl, j],
        np.asarray(panel.low)[sl, j],
        np.asarray(panel.close)[sl, j],
        np.asarray(panel.volume)[sl, j],
        float(feats.atr50_pct[t, j]),
        sp,
    )
    if pat is None:
        return None
    g_t = float(np.asarray(panel.g)[t, j])
    if not (g_t > 0.0 and math.isfinite(g_t)):
        return None
    raw = int(np.asarray(panel.close_raw)[t, j])
    date = int(np.asarray(panel.dates)[t])
    atr20_q = float(feats.atr20_pct[t, j]) * float(raw) / 100.0
    plan = build_order(pat, raw, atr20_q, 1.0 / g_t, rp, bp, date, float(capital), 1.0)
    if isinstance(plan, Reject):
        return None
    rs_pct = float(feats.rs_pct[t, j])
    return {
        "date": date,
        "t_idx": int(t),
        "code": int(np.asarray(panel.codes)[j]),
        "j": int(j),
        "score": _score(rs_pct, pat.depths[-1], float(feats.vol_ratio[t, j]), sp),
        "rs_pct": rs_pct,
        "trigger": plan.trigger,
        "buy_limit": plan.buy_limit,
        "stop": plan.stop,
        "stop_pct": plan.stop_pct,
        "ref_shares": int(plan.ref_shares),
        "one_lot_risk": plan.one_lot_risk,
    }


def _day_scores(strategy, items, feats, t: int) -> list[float]:
    """当日信号股的评分：策略提供 ``score_batch`` 时按横截面评分（N2），否则逐只调用 ``score``。"""
    batch = getattr(strategy, "score_batch", None)
    if batch is not None:
        return [float(value) for value in batch(items, feats, t)]
    return [float(strategy.score(setup, feats, j, t)) for j, setup in items]


def _make_signals(
    panel, feats: Features, sp, rp, bp, i0: int, i1: int, capital: float, strategy=None, order: int = 0
) -> pd.DataFrame:
    """阶段 1：对 ``[i0, i1)`` 内每天通过预筛的股票做形态判定与条件单，得到全部信号（不含闸门）。

    ``strategy`` 缺省为 VCP（用 ``sp`` 作参数）；``order`` 是该策略在 ``ACTIVE_STRATEGIES`` 中的序号。
    """
    strat = get_strategy("vcp", params=sp) if strategy is None else strategy
    mask = np.asarray(strat.prefilter(feats, panel))
    dates = np.asarray(panel.dates)
    codes = np.asarray(panel.codes)
    rows: list[dict] = []
    for t in range(int(i0), int(i1)):
        pending: list[tuple[int, object, object]] = []
        for j in np.flatnonzero(mask[t]):
            jj = int(j)
            setup = strat.detect(panel, feats, jj, t)
            if setup is None:
                continue
            plan = strat.plan(setup, panel, feats, jj, t, rp, bp, float(capital), 1.0)
            if isinstance(plan, Reject):
                continue
            pending.append((jj, setup, plan))
        if not pending:
            continue
        scores = _day_scores(strat, [(jj, setup) for jj, setup, _ in pending], feats, t)
        for (jj, setup, plan), score in zip(pending, scores):
            rows.append(
                {
                    "date": int(dates[t]),
                    "t_idx": int(t),
                    "code": int(codes[jj]),
                    "j": int(jj),
                    "score": float(score),
                    "rs_pct": _rs_of(feats, strat, t, jj),
                    "trigger": plan.trigger,
                    "buy_limit": plan.buy_limit,
                    "stop": plan.stop,
                    "stop_pct": plan.stop_pct,
                    "ref_shares": int(plan.ref_shares),
                    "one_lot_risk": plan.one_lot_risk,
                    "strategy": str(strat.name),
                    "entry_type": str(plan.entry_type),
                    "take_profit": float(plan.take_profit),
                    "exit": plan.exit,
                    "strategy_order": int(order),
                }
            )
    if not rows:
        return pd.DataFrame({name: pd.Series(dtype="float64") for name in _SIGNAL_COLUMNS})
    frame = pd.DataFrame(rows, columns=list(_SIGNAL_COLUMNS))
    frame["t_idx"] = frame["t_idx"].astype(int)
    frame["code"] = frame["code"].astype(int)
    frame["j"] = frame["j"].astype(int)
    return frame.sort_values(
        ["date", "strategy_order", "score", "code"], ascending=[True, True, False, True], kind="stable"
    ).reset_index(drop=True)


def _concat_signals(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """合并多个策略的信号（按 date、策略顺序、评分降序、代码排序）。"""
    non_empty = [frame for frame in frames if len(frame)]
    if not non_empty:
        return pd.DataFrame({name: pd.Series(dtype="float64") for name in _SIGNAL_COLUMNS})
    out = pd.concat(non_empty, ignore_index=True)
    for column in ("t_idx", "code", "j", "strategy_order"):
        out[column] = out[column].astype(int)
    return out.sort_values(
        ["date", "strategy_order", "score", "code"], ascending=[True, True, False, True], kind="stable"
    ).reset_index(drop=True)


def _shadow_frame(panel, signals: pd.DataFrame, sp, rp, bp) -> pd.DataFrame:
    """阶段 1b：全部信号按 §4.10 独立模拟一遍（影子交易，不经过闸门、不受资金约束）。"""
    capital = float(bp.SHADOW_CAPITAL)
    dates = np.asarray(panel.dates)
    rows: list[dict] = []
    for sig in signals.to_dict("records"):
        shares = position_size(
            float(sig["buy_limit"]), float(sig["stop"]), capital, capital, 1.0, rp, bp, int(sig["date"])
        )
        shares = 100 if shares <= 0 else int(shares)
        view = _PlanView(
            float(sig["trigger"]), float(sig["buy_limit"]), float(sig["stop"]), shares,
            _signal_exit(sig, bp), float(sig.get("take_profit", 0.0) or 0.0),
            str(sig.get("entry_type", ENTRY_BREAK_ABOVE) or ENTRY_BREAK_ABOVE),
            str(sig.get("strategy", "vcp") or "vcp"),
        )
        res = simulate_exit(panel, int(sig["j"]), int(sig["t_idx"]), view, bp, sp)
        row = {
            "date": int(sig["date"]),
            "code": int(sig["code"]),
            "t_idx": int(sig["t_idx"]),
            "filled": res is not None,
            "shares": shares,
            "entry_date": 0,
            "exit_date": 0,
            "entry_price": float("nan"),
            "exit_price": float("nan"),
            "reason": "",
            "r_multiple": float("nan"),
            "fees": float("nan"),
            "stopped_within_5": False,
        }
        if res is not None:
            row.update(
                {
                    "entry_date": int(dates[res.entry_idx]),
                    "exit_date": int(dates[res.exit_idx]),
                    "entry_price": float(res.entry_price),
                    "exit_price": float(res.exit_price),
                    "reason": res.reason,
                    "r_multiple": float(res.r_multiple),
                    "fees": float(res.fees),
                    "stopped_within_5": bool(res.stopped_within_5),
                }
            )
        rows.append(row)
    if not rows:
        return pd.DataFrame({name: pd.Series(dtype="float64") for name in _SHADOW_COLUMNS})
    return pd.DataFrame(rows, columns=list(_SHADOW_COLUMNS))


def _r_stats(r_values: list[float]) -> dict:
    """一组 R 的统计：笔数、胜率、期望 R、Profit Factor。"""
    values = [float(v) for v in r_values if v is not None and math.isfinite(float(v))]
    if not values:
        return {"n": 0, "win_rate": 0.0, "expectancy_r": 0.0, "profit_factor": 0.0}
    wins = [v for v in values if v > 0.0]
    won = math.fsum(wins)
    lost = abs(math.fsum(v for v in values if v <= 0.0))
    if lost > 0:
        pf = won / lost
    else:
        pf = float("inf") if won > 0 else 0.0
    return {
        "n": len(values),
        "win_rate": len(wins) / len(values),
        "expectancy_r": math.fsum(values) / len(values),
        "profit_factor": pf,
    }


def _run_portfolio(
    panel,
    signals: pd.DataFrame,
    regime_states,
    i0: int,
    i1: int,
    sp,
    rp,
    bp,
    capital: float,
    mult_by_strategy: dict[str, dict[int, float]] | None = None,
):
    """阶段 2：组合模拟（T+1、费用、仓位与现金约束；当天卖出所得当天不可用于买入）。

    ``mult_by_strategy`` 给出每个策略各自的闸门系数（键是信号日下标）；缺省时所有信号都用
    ``regime_states``（单策略 / 既有测试的用法）。
    """
    dates = np.asarray(panel.dates)
    close = np.asarray(panel.close)
    g = np.asarray(panel.g)
    max_positions = int(rp.MAX_POSITIONS)
    regime_by_idx = {int(i0) + k: s for k, s in enumerate(regime_states)}  # 信号日下标 → 闸门状态
    by_signal_idx: dict[int, list[dict]] = {}
    for row in signals.to_dict("records"):
        by_signal_idx.setdefault(int(row["t_idx"]), []).append(row)
    for rows in by_signal_idx.values():
        # 多策略时先按 ACTIVE_STRATEGIES 的顺序、再按各自的评分（STRATEGIES §2.6）
        rows.sort(key=lambda r: (int(r.get("strategy_order", 0) or 0), -float(r["score"]), int(r["code"])))
    ma_cache: dict[tuple[int, int], np.ndarray] = {}

    def _ma(jj: int, w: int) -> np.ndarray:
        weight = int(w)
        if weight <= 0:
            return np.full(int(close.shape[0]), np.nan)
        key = (jj, weight)
        if key not in ma_cache:
            ma_cache[key] = _col_ma(close[:, jj], weight)
        return ma_cache[key]

    cash = float(capital)
    equity_prev = float(capital)
    positions: list[_Position] = []
    trades: list[dict] = []
    equity_rows: list[dict] = []
    skipped: Counter = Counter()
    zero_share: list[dict] = []

    def _close(pos: _Position, exit_idx: int, exit_price: float, reason: str) -> None:
        nonlocal cash
        plan_view = _PlanView(0.0, pos.buy_limit, pos.stop0, pos.shares)
        res = _exit_result(pos, exit_idx, exit_price, reason, plan_view, dates, bp, sp)
        planned = _stop_loss(pos.buy_limit, pos.stop0, pos.shares, pos.entry_date, bp)
        pnl = (float(exit_price) - pos.entry_price) * pos.shares - res.fees
        sell_amount = float(exit_price) * pos.shares
        cash += sell_amount - trade_cost(sell_amount, "sell", int(dates[exit_idx]), bp)
        trades.append(
            {
                "code": int(pos.code),
                "signal_date": int(pos.signal_date),
                "entry_date": int(pos.entry_date),
                "exit_date": int(dates[exit_idx]),
                "entry_price": float(pos.entry_price),
                "exit_price": float(exit_price),
                "shares": int(pos.shares),
                "stop": float(pos.stop0),
                "buy_limit": float(pos.buy_limit),
                "planned_loss": float(planned),
                "fees": float(res.fees),
                "pnl": float(pnl),
                "r_multiple": float(res.r_multiple),
                "reason": str(reason),
                "hold_days": int(exit_idx - pos.entry_idx),
                "regime_mult": float(pos.regime_mult),
                "return_pct": pnl / (pos.entry_price * pos.shares) if pos.entry_price > 0 else 0.0,
                "strategy": str(pos.strategy),
            }
        )

    for x in range(int(i0), int(i1)):
        slots = max_positions - len(positions)  # 可开仓数按开盘前持仓数计算
        available_cash = cash  # 可用资金 = 当天开盘前的现金
        still: list[_Position] = []
        for pos in positions:  # 1) 持仓离场
            hit = _step_position(panel, pos, x, bp) if x > pos.entry_idx else None
            if hit is None:
                if x > pos.entry_idx:
                    _update_position(panel, pos, x, bp, _ma(pos.j, pos.trail_ma), _ma(pos.j, pos.tight_ma), pos.spec)
                still.append(pos)
            else:
                _close(pos, x, hit[0], hit[1])
        positions = still
        regime = regime_by_idx.get(x - 1)
        default_mult = float(regime.mult) if regime is not None else 1.0
        for sig in by_signal_idx.get(x - 1, []):  # 2) 处理 x−1 日的信号（按策略顺序、再按 score 降序）
            mult = default_mult
            if mult_by_strategy is not None:
                table = mult_by_strategy.get(str(sig.get("strategy", "vcp") or "vcp"))
                if table is not None:
                    mult = float(table.get(x - 1, default_mult))
            if x >= int(i1) - 1:
                break  # 区间最后一天不入场（无法满足 T+1）
            if any(p.code == int(sig["code"]) for p in positions):
                continue  # 已持有该股票
            if mult <= 0.0:
                skipped["闸门暂停"] += 1
                continue
            if slots <= 0:
                skipped["持仓已满"] += 1
                continue
            spec = _signal_exit(sig, bp)
            take_profit_sig = float(sig.get("take_profit", 0.0) or 0.0)
            entry_type_sig = str(sig.get("entry_type", ENTRY_BREAK_ABOVE) or ENTRY_BREAK_ABOVE)
            strategy_sig = str(sig.get("strategy", "vcp") or "vcp")
            plan_view = _PlanView(
                float(sig["trigger"]), float(sig["buy_limit"]), float(sig["stop"]), 0,
                spec, take_profit_sig, entry_type_sig, strategy_sig,
            )
            fill = _entry_fill(panel, int(sig["j"]), x - 1, plan_view, bp)
            if fill is None:
                continue  # 未触发 / 未成交：不计入跳过原因
            entry_price, d = fill
            shares = position_size(
                float(sig["buy_limit"]), float(sig["stop"]), equity_prev, available_cash, mult, rp, bp, int(dates[d])
            )
            if shares <= 0:
                lot = 100.0 * float(sig["buy_limit"])
                lot_cost = lot + trade_cost(lot, "buy", int(dates[d]), bp)
                reason = "现金不足" if lot_cost > available_cash else "参考股数为0"
                skipped[reason] += 1
                if reason == "参考股数为0":
                    zero_share.append(dict(sig))
                continue
            cost = shares * entry_price + trade_cost(shares * entry_price, "buy", int(dates[d]), bp)
            available_cash -= cost
            cash -= cost
            pos = _Position(
                j=int(sig["j"]),
                code=int(sig["code"]),
                t_signal=x - 1,
                entry_idx=d,
                entry_date=int(dates[d]),
                signal_date=int(sig["date"]),
                entry_price=float(entry_price),
                shares=int(shares),
                stop0=float(sig["stop"]),
                stop=float(sig["stop"]),
                scale=1.0 / float(g[x - 1, int(sig["j"])]),
                regime_mult=mult,
                buy_limit=float(sig["buy_limit"]),
                spec=spec,
                take_profit=_initial_take_profit(spec, plan_view, float(entry_price)),
                time_stop_due=(d + int(spec.time_stop_days)) if spec.time_stop_days is not None else -1,
                strategy=strategy_sig,
                trail_ma=int(spec.trail_ma) if spec.trail_ma else 0,
                tight_ma=int(spec.tight_ma) if spec.tight_ma else 0,
            )
            _update_position(panel, pos, d, bp, _ma(pos.j, pos.trail_ma), _ma(pos.j, pos.tight_ma), spec)
            positions.append(pos)
            slots -= 1
        value = math.fsum(pos.shares * float(close[x, pos.j]) * pos.scale for pos in positions)
        equity = cash + value
        equity_rows.append(
            {"date": int(dates[x]), "equity": float(equity), "cash": float(cash), "n_positions": len(positions)}
        )
        equity_prev = equity
    for pos in positions:  # 3) 数据结束：按最后一个收盘价强制平仓
        exit_idx = int(i1) - 1
        _close(pos, exit_idx, float(close[exit_idx, pos.j]) * pos.scale, REASON_FORCE)
    if equity_rows:
        equity_rows[-1]["cash"] = float(cash)
        equity_rows[-1]["equity"] = float(cash)
        equity_rows[-1]["n_positions"] = 0
    trades_df = pd.DataFrame(trades, columns=list(_TRADE_COLUMNS))
    equity_df = pd.DataFrame(equity_rows, columns=["date", "equity", "cash", "n_positions"])
    return trades_df, equity_df, skipped, zero_share


_KNOWN_BIASES: tuple[str, ...] = (
    "同一天多个信号触发时，回测按 score 顺序成交，实盘是先触发先成交。",
    "日线无法模拟盘中的价格路径（R8 已把影响降到最低）。",
    "分红税没有计入，影响很小。",
    "各券商条件单在开盘时的触发方式不同。",
    "假设全部成交，不模拟部分成交。成交额下限为 5,000 万，单笔订单金额很小，影响可以忽略。",
    "开盘卖出按开盘价成交，不计滑点（开盘集合竞价按单一价格成交）。",
    "闸门阈值是事先设定的，可用于检验的大幅下跌样本只有几次。",
    "回测区间最后一天不入场（无法满足 T+1）。",
)
_SKIP_KEYS: tuple[str, ...] = ("参考股数为0", "现金不足", "持仓已满", "闸门暂停")


def _price_dist(values) -> dict:
    """股价分布：数量、最小、25 分位、中位数、75 分位、最大。"""
    arr = np.asarray([float(v) for v in values if v is not None and math.isfinite(float(v))], dtype=np.float64)
    if arr.size == 0:
        nan = float("nan")
        return {"n": 0, "min": nan, "p25": nan, "median": nan, "p75": nan, "max": nan}
    return {
        "n": int(arr.size),
        "min": float(arr.min()),
        "p25": float(np.percentile(arr, 25)),
        "median": float(np.median(arr)),
        "p75": float(np.percentile(arr, 75)),
        "max": float(arr.max()),
    }


def _period_stats(trades: pd.DataFrame) -> dict:
    """交易统计（扣费后）：笔数、胜率、盈亏比、Profit Factor、期望 R、最大连续亏损、平均持有天数、总费用。"""
    if len(trades) == 0:
        return {
            "n_trades": 0, "win_rate": 0.0, "avg_win_pct": 0.0, "avg_loss_pct": 0.0, "payoff_ratio": 0.0,
            "profit_factor": 0.0, "expectancy_r": 0.0, "max_consec_losses": 0, "avg_hold_days": 0.0,
            "total_fees": 0.0, "total_pnl": 0.0, "exit_reasons": {},
        }
    pnl = trades["pnl"].to_numpy(dtype=np.float64)
    ret = trades["return_pct"].to_numpy(dtype=np.float64)
    r_mult = trades["r_multiple"].to_numpy(dtype=np.float64)
    wins, losses = pnl > 0.0, pnl <= 0.0
    avg_win = float(ret[wins].mean()) if bool(wins.any()) else 0.0
    avg_loss = float(ret[losses].mean()) if bool(losses.any()) else 0.0
    payoff = avg_win / abs(avg_loss) if avg_loss < 0 else 0.0
    won = float(pnl[wins].sum())
    lost = abs(float(pnl[losses].sum()))
    pf = won / lost if lost > 0 else (float("inf") if won > 0 else 0.0)
    consec = worst = 0
    for value in pnl.tolist():
        consec = consec + 1 if value <= 0 else 0
        worst = max(worst, consec)
    return {
        "n_trades": int(len(trades)),
        "win_rate": float(wins.mean()),
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "payoff_ratio": float(payoff),
        "profit_factor": float(pf),
        "expectancy_r": float(math.fsum(r_mult.tolist()) / len(r_mult)),
        "max_consec_losses": int(worst),
        "avg_hold_days": float(trades["hold_days"].mean()),
        "total_fees": float(trades["fees"].sum()),
        "total_pnl": float(pnl.sum()),
        "exit_reasons": {str(k): int(v) for k, v in trades["reason"].value_counts().items()},
    }


def _max_drawdown(values: np.ndarray, initial: float) -> float:
    """最大回撤 ``max_t (1 − E_t / max_{s≤t} E_s)``（序列以初始资金开头）。"""
    series = np.concatenate([[float(initial)], np.asarray(values, dtype=np.float64)])
    peak = np.maximum.accumulate(series)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(peak > 0, 1.0 - series / peak, 0.0)
    return float(np.nanmax(dd)) if dd.size else 0.0


def _regime_counts(regime_states) -> dict:
    """闸门状态分布（天数）与触发过的规则（按天计）。"""
    levels = Counter(str(s.level) for s in regime_states)
    rules: Counter = Counter()
    for state in regime_states:
        for text in state.reasons:
            rules[str(text).split("：")[0]] += 1
    return {
        "days": {name: int(levels.get(name, 0)) for name in ("正常", "减半", "暂停")},
        "rules": {str(k): int(v) for k, v in sorted(rules.items())},
    }


def _build_summary(
    trades: pd.DataFrame,
    equity: pd.DataFrame,
    shadow: pd.DataFrame,
    skipped: Counter,
    zero_share: list[dict],
    capital: float,
    regime_states,
    i0: int,
    i1: int,
) -> dict:
    """汇总统计（§4.10）：组合指标、信号级统计、跳过原因、0 股信号分析与闸门分布。"""
    n_days = max(int(i1) - int(i0), 1)
    values = equity["equity"].to_numpy(dtype=np.float64) if len(equity) else np.asarray([float(capital)])
    final = float(values[-1])
    stats = _period_stats(trades)
    filled = shadow[shadow["filled"].astype(bool)] if len(shadow) else shadow
    keys = {(int(r["t_idx"]), int(r["code"])) for r in zero_share}
    if len(shadow):
        is_zero = np.asarray([(int(t), int(c)) in keys for t, c in zip(shadow["t_idx"], shadow["code"])], dtype=bool)
        zero_rows, other_rows = shadow[is_zero], shadow[~is_zero]
    else:
        zero_rows = other_rows = shadow
    zero_filled = zero_rows[zero_rows["filled"].astype(bool)] if len(zero_rows) else zero_rows
    other_filled = other_rows[other_rows["filled"].astype(bool)] if len(other_rows) else other_rows
    total_pnl = float(stats["total_pnl"])
    fee_ratio = float(stats["total_fees"]) / abs(total_pnl) if total_pnl != 0.0 else float("nan")
    annual = (final / float(capital)) ** (252.0 / n_days) - 1.0 if (final > 0.0 and capital > 0.0) else float("nan")
    exposure = float((equity["n_positions"] > 0).mean()) if len(equity) else 0.0
    n_signals = int(len(shadow))
    summary = {
        "start": int(equity["date"].iloc[0]) if len(equity) else 0,
        "end": int(equity["date"].iloc[-1]) if len(equity) else 0,
        "n_days": int(n_days),
        "initial_capital": float(capital),
        "final_equity": final,
        "total_return": (final / float(capital) - 1.0) if capital > 0 else 0.0,
        "annual_return": float(annual),
        "max_drawdown": _max_drawdown(values, capital),
        "exposure": exposure,
        "n_signals": n_signals,
        "n_signals_filled": int(len(filled)),
        "fee_to_pnl_ratio": float(fee_ratio),
        "skipped": {key: int(skipped.get(key, 0)) for key in _SKIP_KEYS},
        "skipped_total": int(sum(int(v) for v in skipped.values())),
        "signal_stats": _r_stats(filled["r_multiple"].tolist() if len(filled) else []),
        "zero_share": {
            "n_signals": int(len(zero_share)),
            "ratio_of_signals": (len(zero_share) / n_signals) if n_signals else 0.0,
            "price_distribution": _price_dist([r["buy_limit"] for r in zero_share]),
            "shadow_stats": _r_stats(zero_filled["r_multiple"].tolist() if len(zero_filled) else []),
            "other_shadow_stats": _r_stats(other_filled["r_multiple"].tolist() if len(other_filled) else []),
        },
        "regime": _regime_counts(regime_states),
        "biases": list(_KNOWN_BIASES),
    }
    summary.update(stats)
    return summary


_REGIME_COLUMNS: tuple[str, ...] = ("date", "mult", "level", "reasons", "breadth", "ew_ret", "vol_pctl", "shadow_dd_r")


def _regime_frame(regime_states) -> pd.DataFrame:
    """``list[RegimeState]`` → 逐日的 DataFrame（写入 ``regime.csv``）。"""
    rows = [
        {
            "date": int(s.date),
            "mult": float(s.mult),
            "level": str(s.level),
            "reasons": "；".join(str(x) for x in s.reasons),
            "breadth": float(s.metrics.get("breadth", float("nan"))),
            "ew_ret": float(s.metrics.get("ew_ret", float("nan"))),
            "vol_pctl": float(s.metrics.get("vol_pctl", float("nan"))),
            "shadow_dd_r": float(s.metrics.get("drawdown_r", float("nan"))),
        }
        for s in regime_states
    ]
    return pd.DataFrame(rows, columns=list(_REGIME_COLUMNS))


def _plain_regime(dates, feats, i0: int, i1: int, strategy=None) -> list[RegimeState]:
    """闸门固定「正常」（``regime_on=False`` 或 ``REGIME_ENABLED=False``），仍带市场宽度用于展示。"""
    out: list[RegimeState] = []
    for t in range(int(i0), int(i1)):
        if strategy is None or getattr(strategy, "name", "vcp") == "vcp":
            breadth = _breadth_row(feats, t)
        else:
            breadth = float("nan")
        out.append(RegimeState(date=int(dates[t]), mult=1.0, level="正常", reasons=[], metrics={"breadth": breadth}))
    return out


def _backtest_core(
    panel,
    feats: Features,
    i0: int,
    i1: int,
    sp,
    rp,
    bp,
    capital: float,
    regime_on: bool = True,
    regime_states=None,
    strategies=None,
) -> BacktestResult:
    """回测内核：可复用已计算的 ``feats`` 与闸门状态（稳健性检验用，特征只计算一次）。

    多策略（STRATEGIES §2.6）：每个策略分别生成信号、分别取自己的闸门状态；组合模拟时信号
    合并（先按 ``strategies`` 的顺序、再按各自的评分），共用 3 个持仓名额和同一份资金。
    """
    dates = np.asarray(panel.dates)
    picked = _pick_strategies(strategies, sp)
    single = len(picked) == 1
    if regime_states is None:
        states_by_name: dict[str, list[RegimeState]] = {}
        for strat in picked:
            if regime_on and bool(sp.REGIME_ENABLED):
                states_by_name[strat.name] = market_regime(panel, feats, sp, rp, bp, i0, i1 - 1, strategy=strat)
            else:
                states_by_name[strat.name] = _plain_regime(dates, feats, i0, i1, strat)
        regime_states = states_by_name[picked[0].name]
    else:
        states_by_name = {picked[0].name: regime_states}
    mult_by_strategy = {
        name: {int(i0) + k: float(state.mult) for k, state in enumerate(states)}
        for name, states in states_by_name.items()
    }
    frames: list[pd.DataFrame] = []
    for order, strat in enumerate(picked):
        frames.append(_make_signals(panel, feats, sp, rp, bp, i0, i1, capital, strategy=strat, order=order))
        if not single:
            clear_shared(feats)  # 多策略：每个策略的共用指标算完就释放（内存预算 480MB）
    signals = frames[0] if single else _concat_signals(frames)
    del feats  # 组合模拟与影子交易不再需要特征，先释放（回测内存预算 480MB）
    _trim_memory()
    shadow = _shadow_frame(panel, signals, sp, rp, bp)
    trades, equity, skipped, zero_share = _run_portfolio(
        panel, signals, regime_states, i0, i1, sp, rp, bp, float(capital), mult_by_strategy=mult_by_strategy
    )
    summary = _build_summary(
        trades, equity, shadow, skipped, zero_share, float(capital), regime_states, i0, i1
    )
    if not single:
        summary["by_strategy"] = {
            strat.name: {
                **{
                    key: value
                    for key, value in _period_stats(
                        trades[trades["strategy"] == strat.name] if len(trades) else trades
                    ).items()
                },
                "n_signals": int((signals["strategy"] == strat.name).sum()) if len(signals) else 0,
            }
            for strat in picked
        }
    return BacktestResult(
        summary=summary,
        trades=trades,
        equity=equity,
        signals=signals,
        shadow=shadow,
        regime=_regime_frame(regime_states),
    )


def _trim_memory() -> None:
    """回收循环引用并让 glibc 把空闲堆页还给操作系统（Linux ``malloc_trim``；其他平台无操作）。"""
    try:
        import gc

        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 - 非 Linux 平台没有 malloc_trim
        pass


def backtest(
    panel,
    start: int,
    end: int,
    sp: StrategyParams,
    rp: RiskParams,
    bp: BacktestParams,
    capital: float,
    regime_on: bool = True,
    strategies=None,
) -> BacktestResult:
    """§4.10 回测：信号 → 影子交易 / 闸门 → 组合模拟（T+1、费用、仓位与现金约束）。

    ``start`` / ``end`` 是日期（yyyymmdd），区间为 ``[start, end)``。``regime_on=False`` 时闸门固定「正常」。
    ``strategies`` 是策略名或策略对象的列表（STRATEGIES §2.6），缺省为 VCP（用 ``sp`` 作参数）。
    内存与区间校验由调用方（main.py）负责；审计用独立的 ``audit_trades``。
    """
    i0, i1 = _resolve_range(panel, start, end)
    if i1 - i0 < 2:
        raise ValueError(f"回测区间太短：{start}–{end}（{max(i1 - i0, 0)} 个交易日）")
    _trim_memory()  # 先把读取阶段释放的堆页还给系统，再算特征（T12-1 / T14-1 的 480MB 预算）
    picked = _pick_strategies(strategies, sp)
    feats = _features_for(panel, picked, sp)
    result = _backtest_core(
        panel, feats, i0, i1, sp, rp, bp, float(capital), bool(regime_on), strategies=picked
    )
    _trim_memory()  # 把回测阶段释放的堆页还给系统，留给审计阶段
    return result


# ---------------------------------------------------------------------------
# §4.11 逐笔自动审计（T12）
# ---------------------------------------------------------------------------

_AUDIT_R6_SAMPLES = 50
_AUDIT_R6_DATES = 5
_PANEL_FIELDS: tuple[str, ...] = (
    "open", "high", "low", "close", "volume", "amount", "g", "close_raw", "preclose_raw", "lim", "traded",
    "is_st", "listed_days",
)


def _panel_prefix(panel, t: int):
    """截断到前 ``t + 1`` 行的面板视图（R6 复核用；只读字段，T21 的 turn / industry 一并保留）。"""
    from types import SimpleNamespace

    fields = {name: np.asarray(getattr(panel, name))[: t + 1] for name in _PANEL_FIELDS}
    turn = getattr(panel, "turn", None)
    industry = getattr(panel, "industry", None)
    return SimpleNamespace(
        dates=np.asarray(panel.dates)[: t + 1],
        codes=np.asarray(panel.codes),
        turn=None if turn is None else np.asarray(turn)[: t + 1],
        industry=None if industry is None else np.asarray(industry),
        **fields,
    )


def _ma_naive(column: np.ndarray, w: int) -> list[float]:
    """朴素循环算均线（审计专用，不复用 N1 滚动函数）。"""
    values = [float(v) for v in column]
    out = [float("nan")] * len(values)
    for i in range(w - 1, len(values)):
        total = 0.0
        for k in range(i - w + 1, i + 1):
            total += values[k]
        out[i] = total / w
    return out


def _independent_exit(
    panel,
    j: int,
    t_signal: int,
    stop0: float,
    shares: int,
    entry_price: float,
    entry_idx: int,
    bp,
    spec: ExitSpec | None = None,
    take_profit: float = 0.0,
) -> tuple[int, float, str]:
    """审计用的独立实现：朴素循环重算一笔交易的离场日、离场价与原因（§4.11 第 3 条）。

    支持 ``ExitSpec`` 的全部规则（止盈、时间止损、唐奇安离场、均线离场）与 §2.4 的同日顺序。
    """
    dates = np.asarray(panel.dates)
    close64 = np.asarray(panel.close)[:, j].astype(np.float64)
    T = int(close64.size)
    scale = 1.0 / float(np.asarray(panel.g)[t_signal, j])
    exit_spec = default_exit(bp) if spec is None else spec
    if exit_spec.trail_ma:
        ma_trail = _ma_naive(close64, int(exit_spec.trail_ma))
    else:
        ma_trail = [float("nan")] * T
    if exit_spec.tight_ma:
        ma_tight = _ma_naive(close64, int(exit_spec.tight_ma))
    else:
        ma_tight = [float("nan")] * T
    stop = float(stop0)
    tightened = False
    pending = ""
    tp = float(take_profit)
    due = (int(entry_idx) + int(exit_spec.time_stop_days)) if exit_spec.time_stop_days is not None else -1
    for x in range(int(entry_idx), T):
        if not bool(np.asarray(panel.traded)[x, j]):
            continue
        if x > entry_idx:
            if int(np.asarray(panel.lim)[x, j]) & _LIM_YIZI_DOWN:
                pass  # 一字跌停：卖不出
            else:
                open_q = float(np.asarray(panel.open)[x, j]) * scale
                low_q = float(np.asarray(panel.low)[x, j]) * scale
                high_q = float(np.asarray(panel.high)[x, j]) * scale
                if pending:
                    return x, open_q, pending
                if open_q <= stop:
                    return x, open_q, REASON_STOP
                if tp > 0.0 and open_q >= tp:
                    return x, open_q, REASON_TAKE_PROFIT
                if low_q <= stop:
                    floor_price = math.floor(stop * (1.0 - float(bp.FILL_SLIPPAGE)) * 100.0 + _eps_cents()) / 100.0
                    return x, max(low_q, floor_price), REASON_STOP
                if tp > 0.0 and high_q >= tp:
                    floor_price = math.floor(tp * (1.0 - float(bp.FILL_SLIPPAGE)) * 100.0 + _eps_cents()) / 100.0
                    return x, max(low_q, floor_price), REASON_TAKE_PROFIT
        close_q = float(close64[x]) * scale
        risk = float(entry_price) - float(stop0)
        if exit_spec.breakeven_r is not None and risk > 0.0:
            if close_q >= float(entry_price) + float(exit_spec.breakeven_r) * risk:
                fee_total = roundtrip_cost(entry_price, entry_price, shares, int(dates[entry_idx]), bp)
                breakeven = math.ceil((float(entry_price) + fee_total / max(shares, 1)) * 100.0 - _eps_cents()) / 100.0
                stop = max(stop, breakeven)
        if exit_spec.tighten_gain is not None and exit_spec.tight_ma is not None:
            if close_q >= float(entry_price) * (1.0 + float(exit_spec.tighten_gain)):
                tightened = True
        if close_q < stop:
            pending = REASON_CLOSE_BREAK
            continue
        if pending:
            continue
        use_tight = bool(tightened and exit_spec.tight_ma is not None and exit_spec.tighten_gain is not None)
        ma_window = exit_spec.tight_ma if use_tight else exit_spec.trail_ma
        if ma_window is not None:
            ma_val = ma_tight[x] if use_tight else ma_trail[x]
            if ma_val == ma_val and close_q < ma_val * scale:
                pending = ma_exit_reason(int(ma_window))
        if not pending and exit_spec.donchian_exit is not None:
            n = int(exit_spec.donchian_exit)
            if x >= n:
                window = [float(v) for v in np.asarray(panel.low)[x - n : x, j]]
                if all(v == v for v in window) and close_q < min(window) * scale:
                    pending = REASON_DONCHIAN
        if not pending and exit_spec.time_stop_days is not None and due >= 0 and x >= due:
            limit_up = bool(int(np.asarray(panel.lim)[x, j]) & _LIM_CLOSE_UP)
            if bool(exit_spec.hold_while_limit_up) and limit_up:
                due = x + 1
            else:
                pending = REASON_TIME_STOP
        if bool(np.asarray(panel.is_st)[x, j]):
            pending = REASON_ST
    return T - 1, float(close64[T - 1]) * scale, REASON_FORCE


def _audit_trade(row, panel, dates, signals: pd.DataFrame, code_to_j: dict[int, int], bp) -> None:
    """核对单笔交易：入场日 / T+1 / 价格区间 / 成交模型 / 离场重算（§4.11 第 1–3 条）。"""
    code = int(row.code)
    if code not in code_to_j:
        raise AuditError(f"交易记录的股票 {code} 不在面板中")
    j = int(code_to_j[code])
    T = int(dates.size)
    sig_idx = int(np.searchsorted(dates, int(row.signal_date)))
    entry_idx = int(np.searchsorted(dates, int(row.entry_date)))
    exit_idx = int(np.searchsorted(dates, int(row.exit_date)))
    for idx, day, label in (
        (sig_idx, int(row.signal_date), "信号日"),
        (entry_idx, int(row.entry_date), "入场日"),
        (exit_idx, int(row.exit_date), "离场日"),
    ):
        if idx >= T or int(dates[idx]) != day:
            raise AuditError(f"{code} 的{label} {day} 不在面板的交易日中")
    if entry_idx != sig_idx + 1:
        raise AuditError(f"{code} 的入场日不是信号日的下一个交易日")
    if exit_idx <= entry_idx:
        raise AuditError(f"{code} 违反 T+1：入场日 {row.entry_date}、离场日 {row.exit_date}")
    shares = int(row.shares)
    if shares <= 0 or shares % 100 != 0:
        raise AuditError(f"{code} 的股数不是 100 的整数倍：{shares}")
    g_t = float(np.asarray(panel.g)[sig_idx, j])
    if not (g_t > 0.0):
        raise AuditError(f"{code} 的信号日复权因子非法")
    matched = signals[(signals["code"] == code) & (signals["date"] == int(row.signal_date))]
    if "strategy" in signals.columns and hasattr(row, "strategy") and len(matched) > 1:
        subset = matched[matched["strategy"] == str(row.strategy)]
        if len(subset) > 0:
            matched = subset
    if len(matched) == 0:
        raise AuditError(f"{code} 在 {row.signal_date} 的交易找不到对应信号")
    trigger = float(matched["trigger"].iloc[0])
    buy_limit = float(matched["buy_limit"].iloc[0])
    stop0 = float(matched["stop"].iloc[0])
    if abs(buy_limit - float(row.buy_limit)) > 0.005 + 1e-9 or abs(stop0 - float(row.stop)) > 0.005 + 1e-9:
        raise AuditError(f"{code} 的限价 / 止损与信号不一致")
    entry_type = str(matched["entry_type"].iloc[0]) if "entry_type" in signals.columns else ENTRY_BREAK_ABOVE
    take_profit_sig = float(matched["take_profit"].iloc[0]) if "take_profit" in signals.columns else 0.0
    spec = matched["exit"].iloc[0] if "exit" in signals.columns else None
    if not isinstance(spec, ExitSpec):
        spec = default_exit(bp)
    if not bool(np.asarray(panel.traded)[entry_idx, j]):
        raise AuditError(f"{code} 在停牌日 {row.entry_date} 入场")
    lim_in = int(np.asarray(panel.lim)[entry_idx, j])
    if lim_in & _LIM_YIZI_UP:
        raise AuditError(f"{code} 在入场日 {row.entry_date} 一字涨停却成交")
    open_in = float(np.asarray(panel.open)[entry_idx, j]) / g_t
    high_in = float(np.asarray(panel.high)[entry_idx, j]) / g_t
    low_in = float(np.asarray(panel.low)[entry_idx, j]) / g_t
    entry_price = float(row.entry_price)
    if entry_price > buy_limit + 0.005 + 1e-9:
        raise AuditError(f"{code} 的成交价高于限价")
    if entry_price < low_in - 0.005 - 1e-9 or entry_price > high_in + 0.005 + 1e-9:
        raise AuditError(f"{code} 的入场成交价 {entry_price} 超出当天最高价 / 最低价")
    if entry_type == ENTRY_DIP_BELOW:
        # §2.3 回调低吸：开盘价 ≤ 触发价 → 按开盘价成交；否则最低价 ≤ 触发价 → 触发价加滑点
        # （成交价不得超过当天最高价，与突破买入的成交模型一致）
        if low_in > trigger + 0.005 + 1e-9:
            raise AuditError(f"{code} 的入场日最低价未达到触发价（回调低吸）")
        if open_in <= trigger:
            expected_entry = open_in
        else:
            expected_entry = min(trigger * (1.0 + float(bp.FILL_SLIPPAGE)), buy_limit, high_in)
    else:
        if high_in < trigger - 0.005 - 1e-9:
            raise AuditError(f"{code} 的入场日最高价未达到触发价")
        if open_in >= trigger:
            expected_entry = open_in if open_in <= buy_limit else buy_limit
        else:
            expected_entry = min(trigger * (1.0 + float(bp.FILL_SLIPPAGE)), buy_limit, high_in)
    if abs(expected_entry - entry_price) > 0.005 + 1e-9:
        raise AuditError(f"{code} 的入场成交价 {entry_price} 与成交模型计算的 {expected_entry} 不一致")
    if lim_in & _LIM_TOUCH_UP:
        factor = float(np.asarray(panel.g)[entry_idx, j]) / g_t
        up_q = limit_up_cents(int(np.asarray(panel.preclose_raw)[entry_idx, j])) * factor / 100.0
        if entry_price >= up_q * float(bp.LIMIT_QUEUE_PCT) - 1e-9:
            raise AuditError(f"{code} 在涨停排队时成交")
    if int(np.asarray(panel.lim)[exit_idx, j]) & _LIM_YIZI_DOWN:
        raise AuditError(f"{code} 在离场日 {row.exit_date} 一字跌停却成交")
    exit_price = float(row.exit_price)
    low_out = float(np.asarray(panel.low)[exit_idx, j]) / g_t
    high_out = float(np.asarray(panel.high)[exit_idx, j]) / g_t
    if exit_price < low_out - 0.005 - 1e-9 or exit_price > high_out + 0.005 + 1e-9:
        raise AuditError(f"{code} 的离场成交价 {exit_price} 超出当天最高价 / 最低价")
    plan_view = _PlanView(trigger, buy_limit, stop0, shares, spec, take_profit_sig, entry_type, str(getattr(row, "strategy", "vcp")))
    take_profit = _initial_take_profit(spec, plan_view, entry_price)
    exp_idx, exp_price, exp_reason = _independent_exit(
        panel, j, sig_idx, stop0, shares, entry_price, entry_idx, bp, spec=spec, take_profit=take_profit
    )
    if exp_idx != exit_idx or exp_reason != str(row.reason):
        hint = "（收盘破位后下一个可交易日仍未卖出）" if exp_reason == REASON_CLOSE_BREAK else ""
        raise AuditError(
            f"{code} 的离场与独立重算不一致：记录 {row.exit_date}/{row.reason}，应为 {int(dates[exp_idx])}/{exp_reason}{hint}"
        )
    if abs(exp_price - exit_price) > 0.005 + 1e-9:
        raise AuditError(f"{code} 的离场成交价 {exit_price} 与规则计算的 {exp_price:.4f} 不一致")


def _audit_cash(trades: pd.DataFrame, equity: pd.DataFrame, capital: float, rp, bp) -> None:
    """核对现金与持仓约束（§4.11 第 4 条）：现金不为负、持仓数不超限、买入金额 ≤ 当天开盘前现金。"""
    if len(equity):
        if bool((equity["cash"].to_numpy(dtype=np.float64) < -0.01).any()):
            raise AuditError("现金为负")
        if bool((equity["n_positions"].to_numpy(dtype=np.int64) > int(rp.MAX_POSITIONS)).any()):
            raise AuditError(f"持仓数超过 MAX_POSITIONS={int(rp.MAX_POSITIONS)}")
    if len(trades) == 0 or len(equity) == 0:
        return
    days = [int(d) for d in equity["date"]]
    cash_by_day = [float(c) for c in equity["cash"]]
    before_cash: dict[int, float] = {}
    for pos, day in enumerate(days):
        before_cash[day] = float(capital) if pos == 0 else cash_by_day[pos - 1]
    spent: dict[int, float] = {}
    for row in trades.itertuples(index=False):
        amount = float(row.entry_price) * int(row.shares)
        amount += trade_cost(amount, "buy", int(row.entry_date), bp)
        spent[int(row.entry_date)] = spent.get(int(row.entry_date), 0.0) + amount
    for day, amount in spent.items():
        allowed = before_cash.get(day)
        if allowed is None:
            raise AuditError(f"入场日 {day} 不在权益序列中")
        if amount > allowed + 0.01:
            raise AuditError(f"{day} 的买入金额 {amount:.2f} 超过当天开盘前的现金 {allowed:.2f}")


def _audit_fees(trades: pd.DataFrame, bp) -> None:
    """核对费用（§4.11 第 5 条）：按实际股数、成交日期与最低 5 元佣金重算，误差 ≤ 0.01 元。"""
    for row in trades.itertuples(index=False):
        shares = int(row.shares)
        expected = trade_cost(float(row.entry_price) * shares, "buy", int(row.entry_date), bp)
        expected += trade_cost(float(row.exit_price) * shares, "sell", int(row.exit_date), bp)
        if abs(expected - float(row.fees)) > 0.01:
            raise AuditError(f"{int(row.code)} 的费用 {float(row.fees):.4f} 与重算的 {expected:.4f} 不一致")


def _audit_equity(trades: pd.DataFrame, equity: pd.DataFrame, capital: float) -> None:
    """核对资金守恒（§4.11 第 6 条）：期末权益 = 初始资金 + Σ 每笔盈亏（盈亏为扣费后净额）。"""
    final = float(equity["equity"].iloc[-1]) if len(equity) else float(capital)
    pnl = float(trades["pnl"].sum()) if len(trades) else 0.0
    if abs(float(capital) + pnl - final) > 0.01:
        raise AuditError(f"期末权益不守恒：{capital} + {pnl:.2f} != {final:.2f}")


def _audit_r6(res: BacktestResult, panel, sp, rp, bp, capital: float) -> dict:
    """R6 在回测结果上的复核（§4.11 第 7 条）：抽样信号在截断面板上重算后完全相等。"""
    signals = res.signals
    if len(signals) == 0:
        return {"sampled": 0, "dates": 0}
    picked = signals if len(signals) <= _AUDIT_R6_SAMPLES else signals.sample(n=_AUDIT_R6_SAMPLES, random_state=0)
    days = sorted({int(d) for d in picked["date"].tolist()})
    if len(days) > _AUDIT_R6_DATES:
        step = max(len(days) // _AUDIT_R6_DATES, 1)
        days = days[::step][:_AUDIT_R6_DATES]
    panel_dates = np.asarray(panel.dates)
    codes = np.asarray(panel.codes)
    checked = 0
    has_strategy = "strategy" in signals.columns
    for day in days:
        t = int(np.searchsorted(panel_dates, day))
        truncated = _panel_prefix(panel, t)
        rows = picked[picked["date"] == day]
        names = {str(getattr(row, "strategy", "vcp") or "vcp") for row in rows.itertuples(index=False)}
        feats = compute_features(truncated, sp) if "vcp" in names else None
        mask = prefilter(feats, truncated, sp) if feats is not None else None
        stub = None
        for row in rows.itertuples(index=False):
            j = int(np.flatnonzero(codes == int(row.code))[0])
            name = str(getattr(row, "strategy", "vcp") or "vcp") if has_strategy else "vcp"
            if name == "vcp":
                if not bool(mask[t, j]):
                    raise AuditError(f"截断面板上 {day} 的 {int(row.code)} 未通过预筛（R6）")
                if abs(float(feats.rs_pct[t, j]) - float(row.rs_pct)) > 1e-4:
                    raise AuditError(f"截断面板上 {day} 的 {int(row.code)} RS 百分位不一致（R6）")
                fresh = _signal_row(truncated, feats, t, j, sp, rp, bp, capital)
                if fresh is not None:
                    for key in ("trigger", "buy_limit", "stop"):
                        if abs(float(fresh[key]) - float(getattr(row, key))) > 1e-6:
                            raise AuditError(f"截断面板上 {day} 的 {int(row.code)} {key} 不一致（R6）")
            else:
                strat = get_strategy(name)
                if stub is None:
                    stub = FeatureStub(truncated)
                setup = strat.detect(truncated, stub, j, t)
                if setup is None:
                    raise AuditError(f"截断面板上 {day} 的 {int(row.code)} 未通过 {name} 判定（R6）")
                plan = strat.plan(setup, truncated, stub, j, t, rp, bp, capital, 1.0)
                if isinstance(plan, Reject):
                    raise AuditError(f"截断面板上 {day} 的 {int(row.code)} 被拒绝：{plan.reason}（R6）")
                for key, value in (("trigger", plan.trigger), ("buy_limit", plan.buy_limit), ("stop", plan.stop)):
                    if abs(float(value) - float(getattr(row, key))) > 1e-6:
                        raise AuditError(f"截断面板上 {day} 的 {int(row.code)} {key} 不一致（R6）")
                del stub
                stub = None
            checked += 1
        del feats, mask  # 先释放上一次的特征，避免下一轮 compute_features 时两份特征同时在内存里
        del truncated
    return {"sampled": checked, "dates": len(days)}


def audit_trades(res: BacktestResult, panel, sp: StrategyParams, rp: RiskParams, bp: BacktestParams) -> dict:
    """§4.11 逐笔自动审计：用独立实现的朴素循环核对全部交易与资金；任何一条不通过都抛出 ``AuditError``。"""
    dates = np.asarray(panel.dates)
    codes = np.asarray(panel.codes)
    code_to_j = {int(c): i for i, c in enumerate(codes)}
    trades, equity = res.trades, res.equity
    capital = float(res.summary.get("initial_capital", 0.0))
    for row in trades.itertuples(index=False):
        _audit_trade(row, panel, dates, res.signals, code_to_j, bp)
    _audit_cash(trades, equity, capital, rp, bp)
    _audit_fees(trades, bp)
    _audit_equity(trades, equity, capital)
    r6 = _audit_r6(res, panel, sp, rp, bp, capital)
    return {
        "ok": True,
        "checked_trades": int(len(trades)),
        "checked_equity_days": int(len(equity)),
        "r6_sampled": int(r6["sampled"]),
        "r6_dates": int(r6["dates"]),
    }


# ---------------------------------------------------------------------------
# §4.6 次日除权调整（T16）
# ---------------------------------------------------------------------------

EX_NOTE_ADJUSTED = "⚠ 明日除权除息，参数已换算"
EX_NOTE_UNKNOWN = "⚠ 未能确认明日是否除权，请在 App 中核对"


def _plan_output(
    trigger: float,
    buy_limit: float,
    stop: float,
    up_next: float,
    down_c: int,
    rp: RiskParams,
    bp: BacktestParams,
    date: int,
    capital: float,
    regime_mult: float,
    notes: list[str],
    source: OrderPlan | None = None,
    take_profit: float = 0.0,
) -> OrderPlan:
    """由三个价格生成 ``OrderPlan``（重算参考股数、往返费用与 1 手风险，并校验价格约束）。

    ``source`` 给出原条件单时，沿用它的 ``strategy`` / ``entry_type`` / ``exit``（除权换算不改变策略规则）。
    """
    trigger, buy_limit, stop = round(float(trigger), 2), round(float(buy_limit), 2), round(float(stop), 2)
    entry_type = str(getattr(source, "entry_type", ENTRY_BREAK_ABOVE) or ENTRY_BREAK_ABOVE)
    up_next_r, down_next_r = round(float(up_next), 2), round(int(down_c) / 100.0, 2)
    try:
        check_plan(stop, trigger, buy_limit, up_next_r, down_next_r, entry_type)
    except AssertionError as exc:
        raise ValueError(f"除权换算后的价格不满足约束：stop={stop} trigger={trigger} buy={buy_limit} up={up_next}") from exc
    shares = position_size(buy_limit, stop, capital, capital, regime_mult, rp, bp, int(date))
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
        limit_up_next=round(float(up_next), 2),
        notes=list(notes),
        strategy=str(getattr(source, "strategy", "vcp") or "vcp"),
        entry_type=entry_type,
        take_profit=round(float(take_profit), 2),
        exit=getattr(source, "exit", None),
    )


def apply_ex_adjust(
    plan: OrderPlan,
    close_raw_cents: int,
    cash_ps: float,
    share_ratio: float,
    rp: RiskParams,
    bp: BacktestParams,
    date: int,
    capital: float,
    regime_mult: float,
) -> OrderPlan:
    """§4.6 次日除权调整：按除权参考价换算触发价 / 限价 / 止损，并重算涨停价与参考股数。

    ``ref = (close_t − cash_ps) / (1 + share_ratio)``、``k = ref / close_t``；三个价格乘以 k 后取整到最小
    价位，``limit_up_next`` 按 ``ref`` 重新计算，止损重新夹在 4%–8% 内。``cash_ps`` 是每股现金红利（元），
    ``share_ratio`` 是每股送转股比例（10 转 10 → 1.0）。
    """
    close_t = float(close_raw_cents) / 100.0
    if close_t <= 0.0:
        raise ValueError(f"close_raw_cents 必须为正：{close_raw_cents}")
    if float(cash_ps) < 0.0 or float(share_ratio) < 0.0:
        raise ValueError("现金红利与送转比例不能为负")
    ref = (close_t - float(cash_ps)) / (1.0 + float(share_ratio))
    if not (ref > 0.0):
        raise ValueError(f"除权参考价必须为正：{ref}")
    k = ref / close_t
    tick = float(rp.TRIGGER_TICK)
    up_c = limit_up_cents(_cents(ref), int(rp.LIMIT_PCT))
    down_c = limit_down_cents(_cents(ref), int(rp.LIMIT_PCT))
    up_next = up_c / 100.0
    trigger = floor_tick(float(plan.trigger) * k)
    if _cents(trigger) >= up_c:
        trigger = floor_tick(up_next - tick)  # 换算后触发价不得达到涨停价
    buy_limit = min(floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
    stop = floor_tick(float(plan.stop) * k)
    stop = min(stop, floor_tick(buy_limit * (1.0 - float(rp.MIN_STOP_PCT))))
    stop = max(stop, ceil_tick(buy_limit * (1.0 - float(rp.MAX_STOP_PCT))))
    if _cents(stop) <= down_c:
        stop = ceil_tick(down_c / 100.0 + tick)
    take_profit = floor_tick(float(plan.take_profit) * k) if float(getattr(plan, "take_profit", 0.0) or 0.0) > 0.0 else 0.0
    return _plan_output(
        trigger, buy_limit, stop, up_next, down_c, rp, bp, date, capital, regime_mult,
        list(plan.notes) + [EX_NOTE_ADJUSTED], source=plan, take_profit=take_profit,
    )


# ---------------------------------------------------------------------------
# §4.12 回测稳健性检验（T14）
# ---------------------------------------------------------------------------

_BOOTSTRAP_SEED = 20250101
_SENS_PARAMS: tuple[tuple[str, str], ...] = (
    ("D1_MAX", "sp"),
    ("DLAST_MAX", "sp"),
    ("DECAY_MAX", "sp"),
    ("ATR_RATIO_MAX", "sp"),
    ("VOL_RATIO_MAX", "sp"),
    ("RS_MIN_PCT", "sp"),
    ("ATR_STOP_MULT", "rp"),
    ("TRAIL_MA", "bp"),
)


def _bt_brief(res: BacktestResult) -> dict:
    """一次回测的摘要数字（稳健性检验各组的对比项）。"""
    s = res.summary
    return {
        "n_trades": int(s["n_trades"]),
        "n_signals": int(s["n_signals"]),
        "win_rate": float(s["win_rate"]),
        "expectancy_r": float(s["expectancy_r"]),
        "profit_factor": float(s["profit_factor"]),
        "max_drawdown": float(s["max_drawdown"]),
        "total_return": float(s["total_return"]),
        "total_fees": float(s["total_fees"]),
        "fee_to_pnl_ratio": float(s["fee_to_pnl_ratio"]),
        "skipped_total": int(s["skipped_total"]),
    }


def _bootstrap_group(r_values: list[float], n_boot: int) -> dict:
    """Bootstrap：对交易 R 重抽样 ``n_boot`` 次，给出胜率、期望 R、Profit Factor 的 90% 置信区间。"""
    values = np.asarray([float(v) for v in r_values if v is not None and math.isfinite(float(v))], dtype=np.float64)
    n = int(values.size)
    flag = "样本不足" if n < 30 else ""
    if n == 0:
        return {"n": 0, "win_rate": None, "expectancy_r": None, "profit_factor": None, "flag": flag}
    rng = np.random.default_rng(_BOOTSTRAP_SEED)
    i = rng.integers(0, n, size=(int(n_boot), n))
    samples = values[i]
    wins = samples > 0.0
    won = np.where(wins, samples, 0.0).sum(axis=1)
    lost = np.abs(np.where(wins, 0.0, samples).sum(axis=1))
    with np.errstate(divide="ignore", invalid="ignore"):
        pf = np.where(lost > 0, won / lost, np.inf)

    def _ci(arr: np.ndarray) -> list[float]:
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            return [float("nan"), float("nan")]
        return [float(np.percentile(finite, 5)), float(np.percentile(finite, 95))]

    return {
        "n": n,
        "n_boot": int(n_boot),
        "win_rate": _ci(wins.mean(axis=1)),
        "expectancy_r": _ci(samples.mean(axis=1)),
        "profit_factor": _ci(pf),
        "flag": flag,
    }


def _simulate_open_entry(
    panel, j: int, t_signal: int, stop_pct: float, bp, sp, ma_cache: dict, spec: ExitSpec | None = None
) -> float | None:
    """随机入场对照（§4.12 / §6.2）：次日开盘买入、止损幅度 = ``stop_pct``、离场规则相同；返回 R 或 None。

    ``spec`` 给出时按策略自己的离场规格（含止盈 / 时间止损 / 唐奇安 / 均线）；缺省为 VCP 默认规格。
    """
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    d = int(t_signal) + 1
    if d >= T or not bool(np.asarray(panel.traded)[d, j]):
        return None
    if int(np.asarray(panel.lim)[d, j]) & _LIM_YIZI_UP:
        return None
    g_d = float(np.asarray(panel.g)[d, j])
    if not (g_d > 0.0 and math.isfinite(g_d)):
        return None
    entry_price = float(np.asarray(panel.open)[d, j]) / g_d
    if entry_price <= 0.0:
        return None
    exit_spec = default_exit(bp) if spec is None else spec
    stop = floor_tick(entry_price * (1.0 - float(stop_pct)))
    shares = 300
    pos = _Position(
        j=int(j), code=int(np.asarray(panel.codes)[j]), t_signal=d, entry_idx=d, entry_date=int(dates[d]),
        signal_date=int(dates[d]), entry_price=float(entry_price), shares=shares, stop0=float(stop),
        stop=float(stop), scale=1.0 / g_d, buy_limit=float(entry_price), spec=exit_spec,
        take_profit=(
            floor_tick(entry_price * (1.0 + float(exit_spec.take_profit_pct)))
            if exit_spec.take_profit_pct is not None
            else 0.0
        ),
        time_stop_due=(d + int(exit_spec.time_stop_days)) if exit_spec.time_stop_days is not None else -1,
    )
    for w in (int(exit_spec.trail_ma or 0), int(exit_spec.tight_ma or 0)):
        if w > 0 and (int(j), w) not in ma_cache:
            ma_cache[(int(j), w)] = _col_ma(np.asarray(panel.close)[:, j], w)
    ma_trail = ma_cache.get((int(j), int(exit_spec.trail_ma or 0)), np.full(T, np.nan))
    ma_tight = ma_cache.get((int(j), int(exit_spec.tight_ma or 0)), np.full(T, np.nan))
    _update_position(panel, pos, d, bp, ma_trail, ma_tight, exit_spec)
    exit_idx: int | None = None
    exit_price, reason = 0.0, REASON_FORCE
    for x in range(d + 1, T):
        hit = _step_position(panel, pos, x, bp)
        if hit is not None:
            exit_price, reason = hit
            exit_idx = x
            break
        _update_position(panel, pos, x, bp, ma_trail, ma_tight, exit_spec)
    if exit_idx is None:
        exit_idx = T - 1
        exit_price = float(np.asarray(panel.close)[T - 1, j]) * pos.scale
    res = _exit_result(pos, exit_idx, exit_price, reason, _PlanView(0.0, entry_price, stop, shares), dates, bp, sp)
    return float(res.r_multiple)


def _random_entry_group(panel, feats: Features, sp, rp, bp, signals: pd.DataFrame, seeds: int) -> dict:
    """随机入场对照（§4.12）：每个随机种子抽与 VCP 信号同数量的股票，次日开盘买入，离场规则相同。"""
    if len(signals) == 0 or int(seeds) <= 0:
        return {"seeds": 0, "per_seed": [], "mean_r": float("nan")}
    pool = np.logical_and(feats.eligible, feats.ma_trend)
    pool &= feats.range_52w
    pool &= feats.liquid
    pool &= feats.clean
    codes = np.asarray(panel.codes)
    by_day = {int(day): grp for day, grp in signals.groupby("date")}
    ma_cache: dict[tuple[int, int], np.ndarray] = {}
    per_seed: list[float] = []
    for seed in range(int(seeds)):
        rng = np.random.default_rng(1000 + seed)
        values: list[float] = []
        for day, grp in by_day.items():
            t = int(grp["t_idx"].iloc[0])
            stops = sorted(float(x) for x in grp["stop_pct"].tolist())
            held = {int(c) for c in grp["code"]}
            candidates = [int(j) for j in np.flatnonzero(pool[t]) if int(codes[j]) not in held]
            if not candidates:
                continue
            take = min(len(stops), len(candidates))
            picked = rng.choice(np.asarray(candidates), size=take, replace=False)
            for k, jj in enumerate(picked.tolist()):
                r = _simulate_open_entry(panel, int(jj), t, stops[k % len(stops)], bp, sp, ma_cache)
                if r is not None:
                    values.append(r)
        per_seed.append(float(math.fsum(values) / len(values)) if values else float("nan"))
    finite = [v for v in per_seed if math.isfinite(v)]
    return {
        "seeds": int(seeds),
        "per_seed": [round(v, 4) if math.isfinite(v) else None for v in per_seed],
        "mean_r": float(math.fsum(finite) / len(finite)) if finite else float("nan"),
    }


def _benchmark_group(panel, feats: Features, sp, i0: int, i1: int) -> dict:
    """基准（§4.12）：主板等权指数在区间内的收益与最大回撤（由本地数据计算）。"""
    m = _regime_metrics(panel, feats, sp)
    rets = np.asarray(m["ew_ret"][int(i0) : int(i1)], dtype=np.float64)
    rets = np.where(np.isfinite(rets), rets, 0.0)
    if rets.size == 0:
        return {"total_return": 0.0, "max_drawdown": 0.0, "n_days": 0}
    level = np.cumprod(1.0 + rets)
    return {
        "total_return": float(level[-1] - 1.0),
        "max_drawdown": _max_drawdown(level, 1.0),
        "n_days": int(rets.size),
    }


def _sens_value(value, pct: float, up: bool):
    """参数敏感性：参数上下调整 ``pct``（整数参数取整到 1 以上）。"""
    factor = 1.0 + float(pct) if up else 1.0 - float(pct)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return max(int(round(value * factor)), 1)
    return float(value * factor)


def _sensitivity_group(panel, feats, i0, i1, sp, rp, bp, capital, base_expectancy: float) -> dict:
    """参数敏感性（§4.12）：8 个参数逐个上下调整 ``SENS_PCT``，标记「可能过拟合」。"""
    rows: list[dict] = []
    flagged = False
    for name, owner in _SENS_PARAMS:
        source = {"sp": sp, "rp": rp, "bp": bp}[owner]
        current = getattr(source, name)
        for up in (False, True):
            new_value = _sens_value(current, float(bp.SENS_PCT), up)
            changed = dataclasses.replace(source, **{name: new_value})
            run_sp = changed if owner == "sp" else sp
            run_rp = changed if owner == "rp" else rp
            run_bp = changed if owner == "bp" else bp
            brief = _bt_brief(_backtest_core(panel, feats, i0, i1, run_sp, run_rp, run_bp, capital, True))
            exp = float(brief["expectancy_r"])
            traded = int(brief["n_trades"]) > 0
            flip = traded and (exp > 0.0) != (base_expectancy > 0.0)
            big = traded and abs(base_expectancy) > 0 and abs(exp - base_expectancy) / abs(base_expectancy) > 0.5
            flag = "可能过拟合" if (flip or big) else ""
            flagged = flagged or bool(flag)
            rows.append(
                {"param": name, "direction": "up" if up else "down", "value": new_value, **brief, "flag": flag}
            )
    return {"rows": rows, "flag": "可能过拟合" if flagged else ""}


def robustness(
    panel, start: int, end: int, sp: StrategyParams, rp: RiskParams, bp: BacktestParams, capital: float
) -> dict:
    """§4.12 回测稳健性检验：全部检验组共用同一份特征（``compute_features`` 只调用一次）。"""
    i0, i1 = _resolve_range(panel, start, end)
    if i1 - i0 < 3:
        raise ValueError(f"回测区间太短：{start}–{end}")
    feats = compute_features(panel, sp)  # 特征只计算一次，各组复用
    _trim_memory()  # 释放特征计算的临时堆页（T14-1 的 480MB 预算）
    base = _backtest_core(panel, feats, i0, i1, sp, rp, bp, capital, True)
    _trim_memory()
    base_brief = _bt_brief(base)
    dates = np.asarray(panel.dates)
    result: dict = {
        "start": int(dates[i0]),
        "end": int(dates[i1 - 1]),
        "n_days": int(i1 - i0),
        "capital": float(capital),
        "base": base_brief,
    }
    fee_tiers = (
        ("实际费率", bp),
        ("免五", dataclasses.replace(bp, MIN_COMMISSION=0.0)),
        ("实际费率×2", dataclasses.replace(bp, COMMISSION=bp.COMMISSION * 2.0, MIN_COMMISSION=bp.MIN_COMMISSION * 2.0)),
    )
    result["cost_slippage"] = [
        {
            "fee": fee_name,
            "slippage": float(slip),
            **_bt_brief(_backtest_core(panel, feats, i0, i1, sp, rp, dataclasses.replace(bt, FILL_SLIPPAGE=slip), capital, True)),
        }
        for fee_name, bt in fee_tiers
        for slip in (0.002, 0.005, 0.01)
    ]
    result["stop_floor"] = [
        {
            "MIN_STOP_PCT": float(floor),
            **_bt_brief(_backtest_core(panel, feats, i0, i1, sp, dataclasses.replace(rp, MIN_STOP_PCT=floor), bp, capital, True)),
        }
        for floor in (0.03, 0.04, 0.05)
    ]
    result["one_lot_cap"] = [
        {
            "ONE_LOT_RISK_CAP": float(cap),
            **_bt_brief(_backtest_core(panel, feats, i0, i1, sp, dataclasses.replace(rp, ONE_LOT_RISK_CAP=cap), bp, capital, True)),
        }
        for cap in (0.025, 0.03)
    ]
    result["sensitivity"] = _sensitivity_group(panel, feats, i0, i1, sp, rp, bp, capital, float(base_brief["expectancy_r"]))
    mid = i0 + max(int(round((i1 - i0) * float(bp.IS_RATIO))), 1)
    result["sample_split"] = {
        "in_sample": {"start": int(dates[i0]), "end": int(dates[mid - 1]), **_bt_brief(_backtest_core(panel, feats, i0, mid, sp, rp, bp, capital, True))},
        "out_sample": {"start": int(dates[mid]), "end": int(dates[i1 - 1]), **_bt_brief(_backtest_core(panel, feats, mid, i1, sp, rp, bp, capital, True))},
    }
    result["bootstrap"] = _bootstrap_group(base.trades["r_multiple"].tolist() if len(base.trades) else [], int(bp.BOOTSTRAP_N))
    random_group = _random_entry_group(panel, feats, sp, rp, bp, base.signals, int(bp.RANDOM_SEEDS))
    seeds = [v for v in random_group["per_seed"] if v is not None]
    base_exp = float(base_brief["expectancy_r"])
    random_group["pct_of_vcp"] = (
        100.0 * sum(1 for v in seeds if v <= base_exp) / len(seeds) if seeds else float("nan")
    )
    result["random_entry"] = random_group
    result["benchmark"] = _benchmark_group(panel, feats, sp, i0, i1)
    result["regime_off"] = _bt_brief(_backtest_core(panel, feats, i0, i1, sp, rp, bp, capital, False))
    result["holiday_on"] = _bt_brief(
        _backtest_core(panel, feats, i0, i1, dataclasses.replace(sp, HOLIDAY_RULE=True), rp, bp, capital, True)
    )
    result["conclusions"] = _robustness_conclusions(result)
    return result


def _safe(value, digits: int = 2, scale: float = 1.0) -> str:
    """把数值格式化成字符串（NaN / inf / None 显示为 '-'）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(number):
        return "-"
    return f"{number * scale:.{digits}f}"


def _robustness_conclusions(result: dict) -> list[str]:
    """由各检验组的结果自动生成结论文字（§4.12 末尾的「结论」段）。"""
    base = result["base"]
    lines = [
        f"基线：{base['n_trades']} 笔交易，胜率 {_safe(base['win_rate'], 1, 100)}%，期望 R "
        f"{_safe(base['expectancy_r'])}，最大回撤 {_safe(base['max_drawdown'], 1, 100)}%，"
        f"总费用占盈亏比例 {_safe(base['fee_to_pnl_ratio'], 1, 100)}%。"
    ]
    worst = [g for g in result["cost_slippage"] if g["fee"] == "实际费率×2" and abs(g["slippage"] - 0.005) < 1e-9]
    if worst:
        exp = float(worst[0]["expectancy_r"])
        lines.append(
            f"成本与滑点：实际费率 ×2、滑点 0.5% 时期望 R {_safe(exp)}"
            f"（{'仍 > 0' if exp > 0 else '≤ 0，对成本敏感'}）。"
        )
    boot = result["bootstrap"]
    if boot.get("n"):
        lines.append(
            f"Bootstrap（{boot['n']} 笔，重抽 {boot['n_boot']} 次）：期望 R 的 90% 置信区间 "
            f"[{_safe(boot['expectancy_r'][0])}, {_safe(boot['expectancy_r'][1])}]，胜率 "
            f"[{_safe(boot['win_rate'][0], 1, 100)}%, {_safe(boot['win_rate'][1], 1, 100)}%]。"
            + (f" {boot['flag']}。" if boot.get("flag") else "")
        )
    sens = result["sensitivity"]
    flagged = [f"{r['param']}{'↑' if r['direction'] == 'up' else '↓'}" for r in sens["rows"] if r["flag"]]
    lines.append(
        "参数敏感性："
        + (
            "、".join(flagged) + " 会改变期望 R 的符号或使其变化超过 50%（可能过拟合）。"
            if flagged
            else "8 个参数分别上下 20%，期望 R 的符号与量级都保持稳定。"
        )
    )
    rnd = result["random_entry"]
    lines.append(
        f"随机入场对照（{rnd['seeds']} 个种子）：随机入场平均期望 R {_safe(rnd['mean_r'])}，"
        f"VCP 信号期望 R 位于随机结果的第 {_safe(rnd.get('pct_of_vcp'), 0)} 百分位。"
    )
    bench = result["benchmark"]
    lines.append(
        f"基准：主板等权指数收益 {_safe(bench['total_return'], 1, 100)}%、最大回撤 "
        f"{_safe(bench['max_drawdown'], 1, 100)}%；策略收益 {_safe(base['total_return'], 1, 100)}%、"
        f"最大回撤 {_safe(base['max_drawdown'], 1, 100)}%。"
    )
    off = result["regime_off"]
    lines.append(
        f"闸门对比：闸门开 期望 R {_safe(base['expectancy_r'])} / 最大回撤 {_safe(base['max_drawdown'], 1, 100)}%；"
        f"闸门关 期望 R {_safe(off['expectancy_r'])} / 最大回撤 {_safe(off['max_drawdown'], 1, 100)}%。"
    )
    return lines


def robustness_md(result: dict) -> str:
    """§4.12 的 ``robustness.md``（纯函数：返回 markdown 字符串，由 main.py 写文件）。"""
    lines: list[str] = [
        "# 回测稳健性检验",
        "",
        f"- 区间：{result['start']} – {result['end']}（{result['n_days']} 个交易日），本金 {result['capital']:.0f} 元",
        "",
        "## 1. 成本与滑点（3 档费率 × 3 档滑点）",
        "",
        "| 费率 | 滑点 | 笔数 | 胜率 | 期望 R | Profit Factor | 最大回撤 | 总费用占盈亏 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for g in result["cost_slippage"]:
        lines.append(
            f"| {g['fee']} | {g['slippage'] * 100:.1f}% | {g['n_trades']} | {_safe(g['win_rate'], 1, 100)}% | "
            f"{_safe(g['expectancy_r'])} | {_safe(g['profit_factor'])} | {_safe(g['max_drawdown'], 1, 100)}% | "
            f"{_safe(g['fee_to_pnl_ratio'], 1, 100)}% |"
        )
    lines += ["", "## 2. 止损下限", "", "| MIN_STOP_PCT | 笔数 | 胜率 | 期望 R | 最大回撤 |", "| --- | --- | --- | --- | --- |"]
    for g in result["stop_floor"]:
        lines.append(
            f"| {g['MIN_STOP_PCT'] * 100:.0f}% | {g['n_trades']} | {_safe(g['win_rate'], 1, 100)}% | "
            f"{_safe(g['expectancy_r'])} | {_safe(g['max_drawdown'], 1, 100)}% |"
        )
    lines += ["", "## 3. 1 手风险上限", "", "| ONE_LOT_RISK_CAP | 笔数 | 跳过 | 期望 R | 最大回撤 |", "| --- | --- | --- | --- | --- |"]
    for g in result["one_lot_cap"]:
        lines.append(
            f"| {g['ONE_LOT_RISK_CAP'] * 100:.1f}% | {g['n_trades']} | {g['skipped_total']} | "
            f"{_safe(g['expectancy_r'])} | {_safe(g['max_drawdown'], 1, 100)}% |"
        )
    lines += [
        "",
        "## 4. 参数敏感性（逐个上下 20%）",
        "",
        f"标记：{result['sensitivity']['flag'] or '无'}",
        "",
        "| 参数 | 方向 | 取值 | 笔数 | 期望 R | 最大回撤 | 标记 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for g in result["sensitivity"]["rows"]:
        lines.append(
            f"| {g['param']} | {'↑' if g['direction'] == 'up' else '↓'} | {g['value']} | {g['n_trades']} | "
            f"{_safe(g['expectancy_r'])} | {_safe(g['max_drawdown'], 1, 100)}% | {g['flag'] or '-'} |"
        )
    split = result["sample_split"]
    lines += [
        "",
        "## 5. 样本内外",
        "",
        "| 区间 | 起止 | 笔数 | 胜率 | 期望 R | Profit Factor | 最大回撤 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, label in (("in_sample", "样本内（前 60%）"), ("out_sample", "样本外（后 40%）")):
        g = split[name]
        lines.append(
            f"| {label} | {g['start']}–{g['end']} | {g['n_trades']} | {_safe(g['win_rate'], 1, 100)}% | "
            f"{_safe(g['expectancy_r'])} | {_safe(g['profit_factor'])} | {_safe(g['max_drawdown'], 1, 100)}% |"
        )
    boot = result["bootstrap"]
    lines += ["", "## 6. Bootstrap", ""]
    if boot.get("n"):
        lines.append(
            f"- {boot['n']} 笔交易，重抽 {boot['n_boot']} 次，90% 置信区间：胜率 "
            f"[{_safe(boot['win_rate'][0], 1, 100)}%, {_safe(boot['win_rate'][1], 1, 100)}%]、期望 R "
            f"[{_safe(boot['expectancy_r'][0])}, {_safe(boot['expectancy_r'][1])}]、Profit Factor "
            f"[{_safe(boot['profit_factor'][0])}, {_safe(boot['profit_factor'][1])}]"
        )
    else:
        lines.append("- 没有已平仓交易")
    if boot.get("flag"):
        lines.append(f"- 标记：**{boot['flag']}**（交易少于 30 笔）")
    rnd = result["random_entry"]
    bench = result["benchmark"]
    lines += [
        "",
        "## 7. 随机入场对照",
        "",
        f"- {rnd['seeds']} 个随机种子：平均期望 R {_safe(rnd['mean_r'])}，VCP 期望 R 位于第 "
        f"{_safe(rnd.get('pct_of_vcp'), 0)} 百分位",
        "",
        "## 8. 基准（主板等权指数）",
        "",
        f"- 区间收益 {_safe(bench['total_return'], 1, 100)}%，最大回撤 {_safe(bench['max_drawdown'], 1, 100)}%",
        "",
        "## 9. 闸门对比",
        "",
        "| 配置 | 笔数 | 期望 R | 最大回撤 | 总收益 |",
        "| --- | --- | --- | --- | --- |",
        f"| 闸门开 | {result['base']['n_trades']} | {_safe(result['base']['expectancy_r'])} | "
        f"{_safe(result['base']['max_drawdown'], 1, 100)}% | {_safe(result['base']['total_return'], 1, 100)}% |",
        f"| 闸门关 | {result['regime_off']['n_trades']} | {_safe(result['regime_off']['expectancy_r'])} | "
        f"{_safe(result['regime_off']['max_drawdown'], 1, 100)}% | {_safe(result['regime_off']['total_return'], 1, 100)}% |",
        f"| 长假规则开 | {result['holiday_on']['n_trades']} | {_safe(result['holiday_on']['expectancy_r'])} | "
        f"{_safe(result['holiday_on']['max_drawdown'], 1, 100)}% | {_safe(result['holiday_on']['total_return'], 1, 100)}% |",
        "",
        "## 结论",
        "",
    ]
    lines += [f"- {text}" for text in result["conclusions"]]
    lines += ["", "## 已知偏差", ""]
    lines += [f"{i + 1}. {text}" for i, text in enumerate(_KNOWN_BIASES)]
    return "\n".join(lines) + "\n"

# ---------------------------------------------------------------------------
# T19 持仓跟踪与离场提醒（与 simulate_exit 共用 _step_position / _update_position）
# ---------------------------------------------------------------------------


def _holding_exit_spec(strategy: str | None, bp: BacktestParams) -> tuple[ExitSpec, str]:
    """持仓对应的离场规格：已注册策略用它自己的 ``exit_spec``，否则用 VCP 默认规格并给出提示。"""
    name = str(strategy or "vcp")
    if is_registered(name):
        return get_strategy(name).exit_spec(bp), ""
    return default_exit(bp), f"未知策略 {name}，按 VCP 的离场规格计算"


def _actual_price_view(panel, j: int):
    """第 ``j`` 只股票的**实际（不复权）价**单股票视图：``P^h / G``，字段名与 ``Panel`` 相同。

    这样 ``_step_position`` / ``_update_position`` 可以直接复用，比较的都是使用者挂单时看到的价格。
    """
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    g = np.asarray(panel.g)[:, j].astype(np.float64)
    g = np.where(g > 0.0, g, 1.0)

    def price(name: str) -> np.ndarray:
        arr = np.asarray(getattr(panel, name))[:, j].astype(np.float64) / g
        return np.ascontiguousarray(arr[:, None].astype(np.float32))

    def raw(name: str, dtype) -> np.ndarray:
        return np.ascontiguousarray(np.asarray(getattr(panel, name))[:, j].astype(dtype)[:, None])

    return SimpleNamespace(
        dates=dates,
        codes=np.asarray([int(np.asarray(panel.codes)[j])]),
        open=price("open"),
        high=price("high"),
        low=price("low"),
        close=price("close"),
        volume=raw("volume", np.float32),
        amount=raw("amount", np.float32),
        g=np.ones((T, 1), dtype=np.float64),
        close_raw=raw("close_raw", np.int32),
        preclose_raw=raw("preclose_raw", np.int32),
        lim=raw("lim", np.uint8),
        traded=raw("traded", bool),
        is_st=raw("is_st", bool),
    )


def _holding_base(row: dict, names: dict) -> dict:
    """持仓字典的基础字段（返回值里始终带这些键，便于推送渲染）。"""
    code = int(row.get("code", 0) or 0)
    return {
        "code": code,
        "name": str(names.get(code, "") or ""),
        "shares": int(row.get("shares", 0) or 0),
        "entry_price": float(row.get("entry_price", 0.0) or 0.0),
        "entry_date": int(row.get("entry_date", 0) or 0),
        "stop": float(row.get("stop", 0.0) or 0.0),
        "stop0": float(row.get("stop", 0.0) or 0.0),
        "take_profit": float(row.get("take_profit", 0.0) or 0.0),
        "strategy": str(row.get("strategy") or "vcp"),
        "status": "",
        "notes": [],
    }


def evaluate_holdings(
    panel,
    holdings,
    bp: BacktestParams,
    sp: StrategyParams,
    names: dict | None = None,
    today_idx: int | None = None,
) -> list[dict]:
    """T19：持仓的离场提醒（与 ``simulate_exit`` 共用 ``_step_position`` / ``_update_position``）。

    逐行读 ``holdings``（``code / shares / entry_price / entry_date / stop``，可选 ``take_profit`` /
    ``strategy``），把该股票的价格换算成实际（不复权）价，从入场日起按该策略的 ``ExitSpec`` 逐日推进到
    ``today_idx``（默认面板最后一天），返回每行一个字典：当前止损价 ``stop``（含保本上移）、
    ``breakeven_moved``、``tightened``、``take_profit``、最后一天 ``last_date`` / ``last_close``、
    ``below_ma20`` / ``below_ma10``、时间止损到期日 ``time_stop_due``、次日开盘卖出的原因 ``pending``、
    ``should_sell``，以及按规则「应已离场」时的 ``exit_date`` / ``exit_price`` / ``exit_reason``。
    代码不在面板、入场日不在交易日里等情况写进 ``status``，不会抛异常。
    """
    dates = np.asarray(panel.dates)
    codes = np.asarray(panel.codes)
    T = int(dates.size)
    if T == 0:
        return []
    code_to_j = {int(c): idx for idx, c in enumerate(codes)}
    name_map = names or {}
    t_today = T - 1 if today_idx is None else min(int(today_idx), T - 1)
    out: list[dict] = []
    for row in holdings or []:
        rec = _holding_base(row, name_map)
        j = code_to_j.get(rec["code"])
        if j is None:
            rec["status"] = "代码不在面板中"
            out.append(rec)
            continue
        entry_idx = int(np.searchsorted(dates, rec["entry_date"]))
        if entry_idx >= T or int(dates[entry_idx]) != rec["entry_date"]:
            rec["status"] = "入场日不在面板的交易日中"
            out.append(rec)
            continue
        if entry_idx > t_today:
            rec["status"] = "入场日晚于面板最后一天"
            out.append(rec)
            continue
        if rec["entry_price"] <= 0.0 or rec["stop"] <= 0.0:
            rec["status"] = "买入价或止损价缺失"
            out.append(rec)
            continue
        spec, warn = _holding_exit_spec(rec["strategy"], bp)
        if warn:
            rec["notes"].append(warn)
        view = _actual_price_view(panel, j)
        shares = max(int(rec["shares"]), 100)
        trail_ma = int(spec.trail_ma) if spec.trail_ma else 0
        tight_ma = int(spec.tight_ma) if spec.tight_ma else 0
        ma_trail, ma_tight = _ma_arrays(view.close[:, 0], spec)
        plan_view = _PlanView(
            0.0, rec["entry_price"], rec["stop"], shares, spec, rec["take_profit"], ENTRY_BREAK_ABOVE, rec["strategy"]
        )
        pos = _Position(
            j=0,
            code=rec["code"],
            t_signal=entry_idx,
            entry_idx=entry_idx,
            entry_date=rec["entry_date"],
            signal_date=int(dates[entry_idx]),
            entry_price=rec["entry_price"],
            shares=shares,
            stop0=rec["stop"],
            stop=rec["stop"],
            scale=1.0,
            buy_limit=rec["entry_price"],
            spec=spec,
            take_profit=_initial_take_profit(spec, plan_view, rec["entry_price"]),
            time_stop_due=(entry_idx + int(spec.time_stop_days)) if spec.time_stop_days is not None else -1,
            strategy=rec["strategy"],
        )
        _update_position(view, pos, entry_idx, bp, ma_trail, ma_tight, spec)
        hit: tuple[int, float, str] | None = None
        for x in range(entry_idx + 1, t_today + 1):
            step = _step_position(view, pos, x, bp)
            if step is not None:
                hit = (x, float(step[0]), str(step[1]))
                break
            _update_position(view, pos, x, bp, ma_trail, ma_tight, spec)
        last_close = float(view.close[t_today, 0])
        trail_val = float(ma_trail[t_today]) if trail_ma else float("nan")
        tight_val = float(ma_tight[t_today]) if tight_ma else float("nan")
        due_idx = int(pos.time_stop_due)
        rec.update(
            {
                "status": "ok",
                "stop": float(pos.stop),
                "breakeven_moved": bool(float(pos.stop) > float(rec["stop0"]) + 1e-9),
                "tightened": bool(pos.tightened),
                "take_profit": float(pos.take_profit),
                "trail_ma": trail_ma,
                "tight_ma": tight_ma,
                "trail_ma_value": trail_val,
                "tight_ma_value": tight_val,
                "last_date": int(dates[t_today]),
                "last_close": last_close,
                "below_ma20": bool(math.isfinite(trail_val) and last_close < trail_val),
                "below_ma10": bool(math.isfinite(tight_val) and last_close < tight_val),
                "is_st": bool(np.asarray(view.is_st)[t_today, 0]),
                "time_stop_due": int(dates[due_idx]) if due_idx >= 0 else 0,
                "time_stop_days_left": int(due_idx - t_today) if due_idx >= 0 else -1,
                "pending": str(pos.pending),
                "should_sell": bool(hit is not None or pos.pending),
                "exit_date": int(dates[hit[0]]) if hit is not None else 0,
                "exit_price": float(hit[1]) if hit is not None else 0.0,
                "exit_reason": str(hit[2]) if hit is not None else "",
                "ex_note": str(row.get("ex_note") or ""),
            }
        )
        out.append(rec)
    return out

