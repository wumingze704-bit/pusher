"""S5 箱体突破 `box_breakout` —— STRATEGIES §5 S5。

思路：VCP 的简化版。不识别逐级收缩，只要求一个较窄的横盘箱体、量能萎缩、有涨停基因，
突破箱顶时买入。条件少，信号比 VCP 多。入场 ``break_above``。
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
class BoxBreakoutParams:
    """S5 的初始参数（STRATEGIES §5 S5；没有经过回测验证）。"""

    BOX_DAYS: int = 30
    WIDTH_MAX: float = 0.18
    NEAR_TOP: float = 0.97
    VOL_RATIO_MAX: float = 0.8
    ATR_RATIO_MAX: float = 0.85
    ATR_SHORT: int = 10
    ATR_LONG: int = 30
    RS_MIN_PCT: float = 60.0
    MA_TREND: int = 60
    MA_SLOPE_BARS: int = 10
    AMT_MIN: float = 5e7
    MIN_LISTED: int = 120
    MIN_PRICE: float = 3.0
    ATRP_MIN: float = 0.03
    BREAKEVEN_R: float = 1.5
    TRAIL_MA: int = 20
    TIGHT_MA: int = 10
    TIGHTEN_GAIN: float = 0.15


PARAMS = BoxBreakoutParams()


class BoxBreakoutStrategy:
    """S5 箱体突破。"""

    name = "box_breakout"
    label = "箱体突破"
    key_params: tuple[str, ...] = ("BOX_DAYS", "WIDTH_MAX", "VOL_RATIO_MAX", "RS_MIN_PCT")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: BoxBreakoutParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            _RS_WINDOW,
            int(self.params.BOX_DAYS),
            int(self.params.MA_TREND) + int(self.params.MA_SLOPE_BARS),
            int(self.params.ATR_LONG),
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
        """股票池：主板、非 ST、上市 ≥ 120、股价 ≥ 3 元、elastic(t)、20 日均额 ≥ 5,000 万。"""
        p = self.params
        mask = s.eligible & s.price_ok & s.elastic
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        mask &= s.atrp >= np.float32(p.ATRP_MIN)
        return mask

    def prefilter(self, f, panel) -> np.ndarray:
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= s.rs_pct >= np.float32(self.params.RS_MIN_PCT)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件（§5 S5 的 1–4 条）。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j] and s.elastic[t, j]):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT_MIN):
            return None
        rs = float(s.rs_pct[t, j])
        if not (math.isfinite(rs) and rs >= float(p.RS_MIN_PCT)):
            return None
        box = int(p.BOX_DAYS)
        highs = np.asarray(s.high[t - box + 1 : t + 1, j], dtype=np.float64)
        lows = np.asarray(s.low[t - box + 1 : t + 1, j], dtype=np.float64)
        if highs.size < box or not (np.isfinite(highs).all() and np.isfinite(lows).all()):
            return None
        bh, blo = float(highs.max()), float(lows.min())
        if blo <= 0.0:
            return None
        width = bh / blo - 1.0
        if width > float(p.WIDTH_MAX):
            return None
        close = float(s.close[t, j])
        if not (float(p.NEAR_TOP) * bh <= close <= bh):
            return None
        ma60 = float(s.ma(int(p.MA_TREND))[t, j])
        ma60_prev = float(s.ma(int(p.MA_TREND))[t - int(p.MA_SLOPE_BARS), j])
        if not (math.isfinite(ma60) and math.isfinite(ma60_prev) and close > ma60 > ma60_prev):
            return None
        vol_now = float(s.volume_mean(5)[t, j])
        vol_box = float(s.volume_mean(box)[t, j])
        if not (math.isfinite(vol_now) and math.isfinite(vol_box) and vol_box > 0.0):
            return None
        vol_ratio = vol_now / vol_box
        if vol_ratio > float(p.VOL_RATIO_MAX):
            return None
        atr_ratio = float(s.atr_ratio(int(p.ATR_SHORT), int(p.ATR_LONG))[t, j])
        if not (math.isfinite(atr_ratio) and atr_ratio <= float(p.ATR_RATIO_MAX)):
            return None
        metrics = {
            "RS 百分位": f"{rs:.0f}",
            "箱体宽度": f"{width * 100:.1f}%",
            "缩量比": f"{vol_ratio:.2f}",
            "ATR10/30": f"{atr_ratio:.2f}",
        }
        values = {"bh": bh, "blo": blo, "width": width, "vol_ratio": vol_ratio, "rs_pct": rs}
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.5·RS/100 + 0.25·(1 − 箱体宽度/0.18) + 0.25·缩量程度。"""
        del f, j, t
        p = self.params
        v = setup.values
        shrink = 1.0 - float(v["vol_ratio"]) / float(p.VOL_RATIO_MAX)
        return (
            0.5 * float(v["rs_pct"]) / 100.0
            + 0.25 * (1.0 - float(v["width"]) / float(p.WIDTH_MAX))
            + 0.25 * shrink
        )

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = floor_tick(BH) + 0.01；止损 = 箱体中轴 − 0.01（夹在 4%–8%）。"""
        del f
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        v = setup.values
        bh_q = float(v["bh"]) * anchor
        mid_q = (float(v["bh"]) + float(v["blo"])) / 2.0 * anchor
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(bh_q) + float(rp.TRIGGER_TICK)
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        stop = B.clamp_stop(B.floor_tick(mid_q) - float(rp.TRIGGER_TICK), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

