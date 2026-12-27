"""S10 低换手趋势 `low_turn_trend`（2026-12-27 新增，T21 数据：换手率 ``turn``）。

设计依据（"换数据"方向）：
- 库里以前只有成交量 / 成交额，没有"占流通盘的比例"。A 股的经验规律是**高换手 = 过热**、
  **低换手 + 趋势** 更接近"筹码稳定、没有游资炒作"的状态（低换手溢价）；
- S1–S8 的条件几乎都在"高换手 / 放量 / 追强势"那一侧，本策略从另一侧出发：
  长期上升趋势里、换手率明显低于自己近半年均值的股票，在它重新走强（突破前两天高点）时买。

规则：
- 股票池：主板、非 ST、上市 ≥ 250 个交易日、股价 ≥ 3 元、20 日平均成交额 ≥ 1 亿元；
- 趋势：``C_t > MA120_t`` 且 ``MA120_t > MA120_{t−20}``；近 20 日涨幅 ≥ 5%；``C_t ≥ MA20_t``；
- 低换手：``turn_t > 0`` 且 ``turn_t ≤ 0.8 × mean(turn[t−120..t−1])``；
- 位置：距近 60 日最高价回撤 ≤ 10%（不追高位）；今天不涨停、不跌停；
- 入场 t+1：``break_above``，触发价 = ``floor_tick(max(H_t, H_{t−1})) + 0.01``，限价 = 触发价 × 1.01；
- 止损：``floor_tick(min(L[t−4..t])) − 0.01``，再夹在 4%–8%；
- 离场：``breakeven_r = 1.5``、``trail_ma = 20``、``tight_ma = 10``、``tighten_gain = 0.25``；
- 评分：0.5 × 低换手程度 + 0.5 × 20 日涨幅（除以 20% 封顶）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

import config
from strategies import base as B
from strategies import indicators as I
from strategies.base import ENTRY_BREAK_ABOVE, ExitSpec, OrderPlan, Reject, Setup


@dataclass(frozen=True)
class LowTurnTrendParams:
    """S10 的初始参数（一次性设定，未按回测结果调参）。"""

    TURN_WINDOW: int = 120
    TURN_RATIO_MAX: float = 0.8
    TREND_MA: int = 120
    TREND_SLOPE_BARS: int = 20
    MA_FAST: int = 20
    RET20_MIN: float = 0.05
    HIGH_LOOKBACK: int = 60
    DRAW_FROM_HIGH_MAX: float = 0.10
    BREAKEVEN_R: float = 1.5
    TRAIL_MA: int = 20
    TIGHT_MA: int = 10
    TIGHTEN_GAIN: float = 0.25
    AMT_MIN: float = 1e8
    MIN_LISTED: int = 250
    MIN_PRICE: float = 3.0


PARAMS = LowTurnTrendParams()


class LowTurnTrendStrategy:
    """S10 低换手趋势。"""

    name = "low_turn_trend"
    label = "低换手趋势"
    key_params: tuple[str, ...] = ("TURN_WINDOW", "TURN_RATIO_MAX", "TREND_MA", "RET20_MIN")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE
    extras: tuple[str, ...] = ("turn",)  # T21：需要换手率（data/extras.parquet）

    def __init__(self, params: LowTurnTrendParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            int(self.params.TURN_WINDOW) + 1,
            int(self.params.TREND_MA) + int(self.params.TREND_SLOPE_BARS),
            int(self.params.HIGH_LOOKBACK) + 1,
            21,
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
        """股票池：主板、非 ST、上市 ≥ 250、股价 ≥ 3 元、20 日均额 ≥ 1 亿。"""
        p = self.params
        mask = s.eligible & s.price_ok
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        if s.turn is None:
            return np.zeros(mask.shape, dtype=bool)
        return mask

    def _turn_ratio(self, s: I.Shared) -> np.ndarray | None:
        """``turn_t / mean(turn[t−W..t−1])``（float32）；没有换手率数据时 None。"""
        if s.turn is None:
            return None

        def build() -> np.ndarray:
            turn = s.turn
            base = s.turn_mean(int(self.params.TURN_WINDOW), 1)
            out = np.full(turn.shape, np.nan, dtype=np.float32)
            with np.errstate(divide="ignore", invalid="ignore"):
                np.divide(turn, base, out=out)
            return out

        return s._const(f"ltt_turn_ratio{int(self.params.TURN_WINDOW)}", build)

    def _trend_ok(self, s: I.Shared) -> np.ndarray:
        """长期趋势：``C > MA120`` 且 ``MA120_t > MA120_{t−20}``（按策略名缓存）。"""

        def build() -> np.ndarray:
            ma = s.ma(int(self.params.TREND_MA))
            bars = int(self.params.TREND_SLOPE_BARS)
            prev = np.full(ma.shape, np.nan, dtype=np.float32)
            if ma.shape[0] > bars:
                prev[bars:] = ma[:-bars]
            with np.errstate(invalid="ignore"):
                return (s.close > ma) & (ma > prev)

        return s._const(f"ltt_trend_ok{int(self.params.TREND_MA)}_{int(self.params.TREND_SLOPE_BARS)}", build)

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + 低换手 + 长期趋势（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        ratio = self._turn_ratio(s)
        if ratio is None:
            return np.zeros(mask.shape, dtype=bool)
        with np.errstate(invalid="ignore"):
            mask &= (ratio > 0.0) & (ratio <= np.float32(self.params.TURN_RATIO_MAX))
        mask &= self._trend_ok(s)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件：低换手 + 上升趋势 + 中期涨幅 + 不在高位 + 非涨跌停。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(self._pool(s)[t, j]):
            return None
        ratio_arr = self._turn_ratio(s)
        if ratio_arr is None:
            return None
        ratio = float(ratio_arr[t, j])
        if not (math.isfinite(ratio) and 0.0 < ratio <= float(p.TURN_RATIO_MAX)):
            return None
        if not bool(self._trend_ok(s)[t, j]):
            return None
        close = float(s.close[t, j])
        r20 = float(s.r20[t, j])
        if not (math.isfinite(r20) and r20 >= float(p.RET20_MIN)):
            return None
        ma_fast = float(s.ma(int(p.MA_FAST))[t, j])
        if not (math.isfinite(ma_fast) and close >= ma_fast):
            return None
        if bool(s.zt[t, j]) or bool(s.ld[t, j]):
            return None
        look = int(p.HIGH_LOOKBACK)
        highs = np.asarray(s.high[t - look + 1 : t + 1, j], dtype=np.float64)
        if highs.size < look or not np.isfinite(highs).all():
            return None
        top = float(highs.max())
        if not (top > 0.0 and close >= top * (1.0 - float(p.DRAW_FROM_HIGH_MAX))):
            return None
        lows = np.asarray(s.low[t - 4 : t + 1, j], dtype=np.float64)
        if not np.isfinite(lows).all():
            return None
        top2 = float(max(float(s.high[t, j]), float(s.high[t - 1, j])))
        metrics = {
            "换手率比": f"{ratio:.2f}",
            "20日涨幅": f"{r20 * 100:+.0f}%",
            "距60日高": f"{(close / top - 1.0) * 100:+.1f}%",
        }
        values = {"ratio": ratio, "r20": r20, "low": float(lows.min()), "top2": top2}
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.5 × 低换手程度 + 0.5 × 20 日涨幅（除以 20% 封顶）。"""
        del f, j, t
        p = self.params
        v = setup.values
        lower = max(1.0 - float(v["ratio"]) / float(p.TURN_RATIO_MAX), 0.0)
        trend = min(max(float(v["r20"]), 0.0) / 0.20, 1.0)
        return 0.5 * lower + 0.5 * trend

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = floor_tick(max(H_t, H_{t−1})) + 0.01；止损 = min(L[t−4..t]) − 0.01。"""
        del f
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(float(setup.values["top2"]) * anchor) + float(rp.TRIGGER_TICK)
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        low_q = float(setup.values["low"]) * anchor
        stop = B.clamp_stop(B.floor_tick(low_q) - float(rp.TRIGGER_TICK), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

