"""S7 20 日新高突破（趋势跟踪基准）—— STRATEGIES §5 S7。

思路：强势股突破 20 日新高时买入，跌破 10 日新低时卖出。参数最少，用作衡量其他策略的基准。
入场 ``break_above``；离场 ``donchian_exit=10``、``breakeven_r=2.0``。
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
class Breakout20Params:
    """S7 的初始参数（STRATEGIES §5 S7；没有经过回测验证，禁止根据回测结果调参）。"""

    BREAKOUT_DAYS: int = 20
    EXIT_DAYS: int = 10
    RS_MIN_PCT: float = 80.0
    MA_TREND: int = 50
    NEAR_HIGH: float = 0.95
    ATR_MULT: float = 2.0
    AMT_MIN: float = 5e7
    MIN_LISTED: int = 120
    MIN_PRICE: float = 3.0
    ATRP_MIN: float = 0.03
    BREAKEVEN_R: float = 2.0


PARAMS = Breakout20Params()


class Breakout20Strategy:
    """S7 20 日新高突破（趋势跟踪基准）。"""

    name = "breakout20"
    label = "20 日新高突破"
    key_params: tuple[str, ...] = ("BREAKOUT_DAYS", "EXIT_DAYS", "RS_MIN_PCT", "ATR_MULT")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: Breakout20Params | None = None) -> None:
        self.params = PARAMS if params is None else params
        self.window = max(_RS_WINDOW, int(self.params.BREAKOUT_DAYS), int(self.params.MA_TREND)) + 1
        self.warmup = self.window
        self.min_listed = int(self.params.MIN_LISTED)

    # ---- 公用 -------------------------------------------------------------

    @property
    def sp(self) -> config.StrategyParams:
        """共用指标用的规则参数（市场恐慌阈值来自 ``config.STRATEGY``）。"""
        return config.STRATEGY

    def _shared(self, f, panel) -> I.Shared:
        return I.get_shared(f, panel, self.min_listed, self.sp)

    def exit_spec(self, bp) -> ExitSpec:
        del bp
        return ExitSpec(breakeven_r=float(self.params.BREAKEVEN_R), donchian_exit=int(self.params.EXIT_DAYS))

    def _pool(self, s: I.Shared) -> np.ndarray:
        """股票池：主板、非 ST、上市 ≥ 120、股价 ≥ 3 元、elastic(t)、20 日均额 ≥ 5,000 万。"""
        p = self.params
        mask = s.eligible & s.price_ok & s.elastic
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        mask &= s.atrp >= np.float32(p.ATRP_MIN)
        return mask

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + RS 百分位下限（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= s.rs_pct >= np.float32(self.params.RS_MIN_PCT)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    # ---- 形态 -------------------------------------------------------------

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件：RS 百分位 ≥ 80、C > MA50、0.95·H20 ≤ C ≤ H20。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j]):
            return None
        if not bool(s.elastic[t, j]):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT_MIN):
            return None
        rs = float(s.rs_pct[t, j])
        if not (math.isfinite(rs) and rs >= float(p.RS_MIN_PCT)):
            return None
        close = float(s.close[t, j])
        ma50 = float(s.ma(int(p.MA_TREND))[t, j])
        if not (math.isfinite(ma50) and close > ma50):
            return None
        highs = np.asarray(s.high[t - int(p.BREAKOUT_DAYS) + 1 : t + 1, j], dtype=np.float64)
        if highs.size < int(p.BREAKOUT_DAYS) or not np.isfinite(highs).all():
            return None
        h20 = float(highs.max())
        if not (float(p.NEAR_HIGH) * h20 <= close <= h20):
            return None
        metrics = {
            "RS 百分位": f"{rs:.0f}",
            "距20日新高": f"{(close / h20 - 1.0) * 100:+.1f}%",
            "ATRP": f"{float(s.atrp[t, j]) * 100:.1f}%",
        }
        return Setup(kind=self.name, metrics=metrics, pattern=None, values={"h20": h20, "rs_pct": rs})

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：``RS_pct / 100``。"""
        del f, j, t
        return float(setup.values["rs_pct"]) / 100.0

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = floor_tick(H20) + 0.01；止损 = 触发价 − 2·ATR20（夹在 4%–8%）。"""
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        s = self._shared(f, panel)
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(float(setup.values["h20"]) * anchor) + float(rp.TRIGGER_TICK)
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        atr20_q = float(s.atr_pct(20)[t, j]) * (raw_cents / 100.0)
        stop = B.floor_tick(trigger - float(p.ATR_MULT) * atr20_q)
        stop = B.clamp_stop(stop, buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )
