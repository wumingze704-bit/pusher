"""S1 VCP 形态（从 vcp_engine.py 迁移，行为不变）—— STRATEGIES §5 S1。

内容：
- ``VcpPattern``、``zigzag``、``detect_vcp_detail`` / ``detect_vcp``（§4.4 的 ZigZag 与 VCP 判定）；
- ``build_order``（§4.5 的条件单参数）；
- ``VcpStrategy``：把上面的逻辑包装成 §2.2 的策略插件（``break_above`` 入场，
  离场规格 ``breakeven_r=1.5``、``trail_ma=20``、``tight_ma=10``、``tighten_gain=0.20``）。

所有数值公式与迁移前逐位相同（X1 验收：回测交易记录与权益曲线逐位相同）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

import config
from config import BacktestParams, StrategyParams
from strategies import base as B
from strategies.base import (
    ENTRY_BREAK_ABOVE,
    ExitSpec,
    OrderPlan,
    Reject,
    Setup,
    _cents,
    _check_window,
    _stop_loss,
    ceil_tick,
    floor_tick,
    limit_down_cents,
    limit_up_cents,
    position_size,
    roundtrip_cost,
    trade_cost,
)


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


def build_order(
    pat,
    close_raw_cents: int,
    atr20_q: float,
    scale: float,
    rp,
    bp,
    date: int,
    capital: float,
    regime_mult: float,
) -> OrderPlan | Reject:
    """§4.5 条件单参数：返回 ``OrderPlan`` 或 ``Reject``（VCP 专用价格公式）。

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
    up_next = up_next_c / 100.0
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
    stop = B.clamp_stop(stop, buy_limit, rp)
    trigger, buy_limit, stop = round(trigger, 2), round(buy_limit, 2), round(stop, 2)  # 去掉浮点噪声
    return B.make_order_plan(
        trigger,
        buy_limit,
        stop,
        int(close_raw_cents),
        rp,
        bp,
        int(date),
        float(capital),
        float(regime_mult),
        strategy="vcp",
        entry_type=ENTRY_BREAK_ABOVE,
        exit=B.default_exit(bp),
    )


# ---------------------------------------------------------------------------
# 策略插件包装（§2.2）
# ---------------------------------------------------------------------------

VCP_KEY_PARAMS: tuple[str, ...] = (
    "D1_MAX",
    "DLAST_MAX",
    "DECAY_MAX",
    "ATR_RATIO_MAX",
    "VOL_RATIO_MAX",
    "RS_MIN_PCT",
)
_MA50_SLOPE_BARS = 10  # §4.2：MA50 斜率 = MA50_t / MA50_{t−10} − 1（只用于展示）
VCP_WARMUP = 240  # MA200 + 斜率 20 根、52 周高低点 240 根、RS 240 根


def vcp_prefilter(f, sp: StrategyParams) -> np.ndarray:
    """§4.3 第一阶段向量化预筛 → T×N bool（NaN 参与的比较一律为 False）。"""
    mask = np.logical_and(f.eligible, f.traded_60)
    mask &= f.ma_trend
    mask &= f.range_52w
    mask &= f.liquid
    mask &= f.clean
    mask &= f.rs_pct >= np.float32(sp.RS_MIN_PCT)
    mask &= f.atr_ratio <= np.float32(sp.ATR_RATIO_MAX)
    mask &= f.vol_ratio <= np.float32(sp.VOL_RATIO_MAX)
    return mask


def vcp_score(rs_pct: float, d_last: float, vol_ratio: float, sp: StrategyParams) -> float:
    """§4.7 评分：0.5·RS/100 + 0.25·(1 − d_last/DLAST_MAX) + 0.25·(1 − 量比/VOL_RATIO_MAX)。"""
    return (
        0.5 * float(rs_pct) / 100.0
        + 0.25 * (1.0 - float(d_last) / float(sp.DLAST_MAX))
        + 0.25 * (1.0 - float(vol_ratio) / float(sp.VOL_RATIO_MAX))
    )


def slope(series: np.ndarray, t: int, j: int, back: int) -> float:
    """``series[t, j] / series[t − back, j] − 1``；数据不足或非法时为 NaN。"""
    if t < back:
        return float("nan")
    now, before = float(series[t, j]), float(series[t - back, j])
    if not (np.isfinite(now) and np.isfinite(before)) or before == 0.0:
        return float("nan")
    return now / before - 1.0


def vcp_candidate_metrics(f, t: int, j: int, pat, sp: StrategyParams) -> dict:
    """候选股展示用指标（键名与 notifier 的卡片约定一致）。"""
    cur = float(f.close[t, j])
    pivot = float(pat.pivot)
    return {
        "atr_ratio": float(f.atr_ratio[t, j]),
        "vol_ratio": float(f.vol_ratio[t, j]),
        "ma200_slope": slope(f.ma200, t, j, int(sp.MA_SLOW_RISING_BARS)),
        "ma50_slope": slope(f.ma50, t, j, _MA50_SLOPE_BARS),
        "pivot_dist": (cur - pivot) / pivot,
    }


def vcp_trend_mask(f, sp: StrategyParams) -> np.ndarray:
    """漏斗中的「趋势」级别：``eligible & ma_trend & range_52w & RS ≥ RS_MIN_PCT``。"""
    return (
        f.eligible
        & f.ma_trend
        & f.range_52w
        & (f.rs_pct >= np.float32(sp.RS_MIN_PCT))
    )


class VcpStrategy:
    """S1 VCP 形态（§5 S1）：行为与 DESIGN-SPEC §4.3–§4.5 完全相同。"""

    name = "vcp"
    label = "VCP 形态"
    window = int(config.STRATEGY.VCP_WINDOW)
    warmup = VCP_WARMUP
    min_listed = int(config.STRATEGY.MIN_LISTED_BARS)
    key_params = VCP_KEY_PARAMS
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: StrategyParams | None = None) -> None:
        self.params = config.STRATEGY if params is None else params

    def exit_spec(self, bp) -> ExitSpec:
        """VCP 的离场规格（参数来自 ``BacktestParams``）。"""
        return B.default_exit(bp)

    def prefilter(self, f, panel) -> np.ndarray:
        del panel
        return vcp_prefilter(f, self.params)

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        """漏斗各级掩码：合格 → 趋势 → 预筛（逐级不增）。"""
        del panel
        return [
            ("eligible", f.eligible),
            ("trend", vcp_trend_mask(f, self.params)),
            ("prefilter", vcp_prefilter(f, self.params)),
        ]

    def detect_detail(self, panel, f, j: int, t: int) -> tuple[Setup | None, str]:
        """在固定窗口 ``[t−window+1, t]`` 上做 VCP 判定，返回 (Setup, 拒绝原因)。"""
        window = int(self.params.VCP_WINDOW)
        start = int(t) - window + 1
        if start < 0:
            return None, f"窗口不足 {window} 根"
        rows = slice(start, int(t) + 1)
        pat, reason = detect_vcp_detail(
            np.asarray(panel.high)[rows, j],
            np.asarray(panel.low)[rows, j],
            np.asarray(panel.close)[rows, j],
            np.asarray(panel.volume)[rows, j],
            float(f.atr50_pct[t, j]),
            self.params,
        )
        if pat is None:
            return None, reason
        metrics = vcp_candidate_metrics(f, int(t), j, pat, self.params)
        return Setup(kind=self.name, metrics=metrics, pattern=pat, values={}), ""

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        setup, _ = self.detect_detail(panel, f, j, t)
        return setup

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """VCP 条件单：``build_order``（§4.5）。"""
        g_t = float(np.asarray(panel.g)[t, j])
        raw = int(np.asarray(panel.close_raw)[t, j])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        atr20_q = float(f.atr20_pct[t, j]) * float(raw) / 100.0
        date = int(np.asarray(panel.dates)[t])
        return build_order(setup.pattern, raw, atr20_q, 1.0 / g_t, rp, bp, date, capital, mult)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """§4.7 评分。"""
        return vcp_score(
            float(f.rs_pct[t, j]),
            float(setup.pattern.depths[-1]),
            float(f.vol_ratio[t, j]),
            self.params,
        )

