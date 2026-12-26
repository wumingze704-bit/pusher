"""S4 强势回踩转强 `momentum_pullback` —— STRATEGIES §5 S4。

思路：近 20 日涨幅居前的强势股，缩量回踩 10 日均线后重新突破前两天高点时买入，
顺着动量做第二段。入场 ``break_above``。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

import config
from strategies import base as B
from strategies import indicators as I
from strategies.base import ENTRY_BREAK_ABOVE, ExitSpec, OrderPlan, Reject, Setup

_RS_WINDOW = max(int(k) for k in config.STRATEGY.RS_WEIGHTS)


@dataclass(frozen=True)
class MomentumPullbackParams:
    """S4 的初始参数（STRATEGIES §5 S4；没有经过回测验证）。"""

    R20P_MIN: float = 90.0
    PULLBACK_MIN: float = 0.05
    PULLBACK_MAX: float = 0.15
    HIGH_LOOKBACK: int = 10
    HIGH_MIN_AGED_DAYS: int = 3
    MA10_TOL: float = 0.03
    VOL_RATIO_MAX: float = 0.7
    MA_FAST: int = 20
    MA_SLOW: int = 60
    MA_FAST_RISING_BARS: int = 5
    NO_ZT_DAYS: int = 2
    NO_LD_DAYS: int = 10
    ATRP_MIN: float = 0.03
    AMT_MIN: float = 1e8
    MIN_LISTED: int = 120
    MIN_PRICE: float = 3.0
    BREAKEVEN_R: float = 1.0
    TRAIL_MA: int = 10
    TIGHT_MA: int = 5
    TIGHTEN_GAIN: float = 0.15


PARAMS = MomentumPullbackParams()


class MomentumPullbackStrategy:
    """S4 强势回踩转强。"""

    name = "momentum_pullback"
    label = "强势回踩转强"
    key_params: tuple[str, ...] = ("R20P_MIN", "PULLBACK_MAX", "VOL_RATIO_MAX", "TRAIL_MA")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: MomentumPullbackParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            _RS_WINDOW,
            int(self.params.MA_SLOW) + int(self.params.MA_FAST_RISING_BARS),
            int(self.params.HIGH_LOOKBACK),
            int(self.params.NO_LD_DAYS),
        )
        self.window = needed + 1
        self.warmup = self.window
        self.min_listed = int(self.params.MIN_LISTED)

    @property
    def sp(self) -> config.StrategyParams:
        return config.STRATEGY

    def _shared(self, f, panel) -> I.Shared:
        return I.get_shared(f, panel, self.min_listed, self.sp)

    def exit_spec(self, bp) -> ExitSpec:
        del bp
        p = self.params
        return ExitSpec(
            breakeven_r=float(p.BREAKEVEN_R),
            trail_ma=int(p.TRAIL_MA),
            tight_ma=int(p.TIGHT_MA),
            tighten_gain=float(p.TIGHTEN_GAIN),
        )

    def _pool(self, s: I.Shared) -> np.ndarray:
        """股票池：主板、非 ST、上市 ≥ 120、股价 ≥ 3 元、ATRP ≥ 3%、20 日均额 ≥ 1 亿。"""
        p = self.params
        mask = s.eligible & s.price_ok
        mask &= s.atrp >= np.float32(p.ATRP_MIN)
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        return mask

    def prefilter(self, f, panel) -> np.ndarray:
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= s.r20p >= np.float32(self.params.R20P_MIN)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件（§5 S4 的 1–4 条）。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j]):
            return None
        if not float(s.atrp[t, j]) >= float(p.ATRP_MIN):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT_MIN):
            return None
        r20p = float(s.r20p[t, j])
        if not (math.isfinite(r20p) and r20p >= float(p.R20P_MIN)):
            return None
        close = float(s.close[t, j])
        ma_fast = float(s.ma(int(p.MA_FAST))[t, j])
        ma_fast_prev = float(s.ma(int(p.MA_FAST))[t - int(p.MA_FAST_RISING_BARS), j])
        ma_slow = float(s.ma(int(p.MA_SLOW))[t, j])
        if not (math.isfinite(ma_fast) and math.isfinite(ma_slow) and math.isfinite(ma_fast_prev)):
            return None
        if not (close > ma_fast > ma_slow and ma_fast > ma_fast_prev):
            return None
        look = int(p.HIGH_LOOKBACK)
        highs = np.asarray(s.high[t - look + 1 : t + 1, j], dtype=np.float64)
        lows5 = np.asarray(s.low[t - 4 : t + 1, j], dtype=np.float64)  # §5 S4：L[t−4..t]
        if highs.size < look or not np.isfinite(highs).all() or not np.isfinite(lows5).all():
            return None
        top_idx = int(np.argmax(highs))
        if top_idx > look - 1 - int(p.HIGH_MIN_AGED_DAYS):
            return None  # 近 10 日最高价出现在 3 天以内 → 回踩还没走完
        top, bottom = float(highs.max()), float(lows5.min())
        if top <= 0.0:
            return None
        depth = (top - bottom) / top
        if not (float(p.PULLBACK_MIN) <= depth <= float(p.PULLBACK_MAX)):
            return None
        ma10 = float(s.ma(10)[t, j])
        if not (math.isfinite(ma10) and ma10 > 0.0 and abs(close / ma10 - 1.0) <= float(p.MA10_TOL)):
            return None
        vol_short = float(s.volume_mean(3)[t, j])
        vol_long = float(s.volume_mean(20)[t, j])
        if not (math.isfinite(vol_short) and math.isfinite(vol_long) and vol_long > 0.0):
            return None
        vol_ratio = vol_short / vol_long
        if vol_ratio > float(p.VOL_RATIO_MAX):
            return None
        if bool(s.zt[t - int(p.NO_ZT_DAYS) + 1 : t + 1, j].any()):
            return None
        if bool(s.ld[t - int(p.NO_LD_DAYS) + 1 : t + 1, j].any()):
            return None
        metrics = {
            "R20 百分位": f"{r20p:.0f}",
            "回踩深度": f"{depth * 100:.1f}%",
            "缩量比": f"{vol_ratio:.2f}",
            "距MA10": f"{(close / ma10 - 1.0) * 100:+.1f}%",
        }
        values = {
            "top": float(max(highs[-1], highs[-2])),
            "bottom": bottom,
            "r20p": r20p,
            "vol_ratio": vol_ratio,
        }
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.6·R20P/100 + 0.4·缩量程度。"""
        del f, j, t
        p = self.params
        v = setup.values
        shrink = 1.0 - float(v["vol_ratio"]) / float(p.VOL_RATIO_MAX)
        return 0.6 * float(v["r20p"]) / 100.0 + 0.4 * shrink


    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = floor_tick(max(H_t, H_{t−1})) + 0.01；止损 = min(L[t−4..t]) − 0.01。"""
        del f
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        v = setup.values
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(float(v["top"]) * anchor) + float(rp.TRIGGER_TICK)
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        stop = B.clamp_stop(B.floor_tick(float(v["bottom"]) * anchor) - float(rp.TRIGGER_TICK), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

