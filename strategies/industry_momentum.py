"""S9 行业动量 + 个股回踩 `industry_momentum`（2026-12-27 新增，T21 数据：行业分类）。

设计依据（"换数据"方向）：
- 现有 S1–S8 都只看个股自己的量价；A 股的**板块轮动**很强，先选强势行业、再在其中选回踩转强的个股，
  是另一个维度的信息；
- 行业分类来自 BaoStock ``query_stock_industry``（当前快照，84 个证监会行业），已退市股票无行业 →
  回测用它含**幸存者偏差**，结论要打折（见 docs/STRATEGY-RESEARCH.md）。

规则（2026-12-27 研究迭代后的版本，样本内期望仍为负，见 docs/STRATEGY-RESEARCH.md）：
- 股票池：主板、非 ST、上市 ≥ 250 个交易日、股价 ≥ 3 元、20 日平均成交额 ≥ 5,000 万元、行业已知；
- 行业动量：当日 ``eligible`` 股票按行业等权求 20 日涨幅（成分 ≥ 5 只），在该日各行业中的百分位 ≥ 90；
- 个股：RS 百分位 ≥ 85；``C_t > MA60``；从近 10 日高点回踩 ≥ 2%（``C_t ≤ 0.98 × max(H[t−9..t])``）；
  ``C_t ≥ MA20``（没跌破 20 日线）；今天不涨停、不跌停；
- 入场 t+1：``dip_below``（``ENTRY_MODE`` 可切 ``break_above``），触发价 = ``floor_tick(C_t × 0.99)``，限价 = 触发价 × 1.005；
- 止损：``floor_tick(min(L[t−2..t])) − 0.01``，再夹在 4%–8%；
- 离场：``breakeven_r = 1.5``、``trail_ma = 20``、``tight_ma = 10``、``tighten_gain = 0.20``；
- 评分：0.5 × 行业动量分位 / 100 + 0.5 × 个股 RS 百分位 / 100。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

import config
from strategies import base as B
from strategies import indicators as I
from strategies.base import ENTRY_BREAK_ABOVE, ENTRY_DIP_BELOW, ExitSpec, OrderPlan, Reject, Setup

_RS_WINDOW = max(int(k) for k in config.STRATEGY.RS_WEIGHTS)


@dataclass(frozen=True)
class IndustryMomentumParams:
    """S9 的初始参数（一次性设定，未按回测结果调参）。"""

    IND_WINDOW: int = 20
    IND_MIN_MEMBERS: int = 5
    IND_PCT_MIN: float = 90.0
    RS_MIN_PCT: float = 85.0
    MA_TREND: int = 60
    MA_FAST: int = 20
    PULLBACK_MIN: float = 0.02
    HIGH_LOOKBACK: int = 10
    ENTRY_MODE: str = "dip_below"  # "break_above" 或 "dip_below"（研究迭代用开关；样本内 dip 更不差）
    TRIGGER_PCT: float = 0.01  # break_above：触发价 = C_t × (1 + TRIGGER_PCT)
    DIP_PCT: float = 0.01  # dip_below：触发价 = C_t × (1 − DIP_PCT)
    AMT_MIN: float = 5e7
    MIN_LISTED: int = 250
    MIN_PRICE: float = 3.0
    BREAKEVEN_R: float = 1.5
    TRAIL_MA: int = 20
    TIGHT_MA: int = 10
    TIGHTEN_GAIN: float = 0.20


PARAMS = IndustryMomentumParams()


class IndustryMomentumStrategy:
    """S9 行业动量 + 个股回踩转强。"""

    name = "industry_momentum"
    label = "行业动量"
    key_params: tuple[str, ...] = ("IND_WINDOW", "IND_PCT_MIN", "RS_MIN_PCT", "MA_TREND")
    regime_exempt: frozenset[str] = frozenset()
    extras: tuple[str, ...] = ("industry",)  # T21：需要行业分类（data/industry.parquet）

    @property
    def entry_type(self) -> str:
        """入场类型随 ``ENTRY_MODE`` 变化：``break_above`` 或 ``dip_below``。"""
        return ENTRY_DIP_BELOW if str(self.params.ENTRY_MODE) == "dip_below" else ENTRY_BREAK_ABOVE

    def __init__(self, params: IndustryMomentumParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            _RS_WINDOW,
            int(self.params.MA_TREND) + 1,
            int(self.params.HIGH_LOOKBACK),
            int(self.params.IND_WINDOW) + 1,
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
        """股票池：主板、非 ST、上市 ≥ 250、股价 ≥ 3 元、20 日均额 ≥ 5,000 万、行业已知。"""
        p = self.params
        mask = s.eligible & s.price_ok
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        ind = s.industry
        if ind is None:
            return np.zeros(mask.shape, dtype=bool)
        mask &= (ind >= 0)[None, :]
        return mask

    def _ind_pct(self, s: I.Shared) -> np.ndarray | None:
        """所属行业的 20 日等权涨幅在当日各行业中的百分位（T×N；没有行业数据时 None）。"""
        return s.industry_momentum_pct(int(self.params.IND_WINDOW), int(self.params.IND_MIN_MEMBERS))

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + 行业动量分位 + 个股 RS 百分位（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        ind_pct = self._ind_pct(s)
        if ind_pct is None:
            return np.zeros(mask.shape, dtype=bool)
        with np.errstate(invalid="ignore"):
            mask &= ind_pct >= np.float32(self.params.IND_PCT_MIN)
            mask &= s.rs_pct >= np.float32(self.params.RS_MIN_PCT)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件：强势行业 + 强 RS + 趋势内回踩且未破 MA20。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(self._pool(s)[t, j]):
            return None
        ind_pct_arr = self._ind_pct(s)
        if ind_pct_arr is None:
            return None
        ind_pct = float(ind_pct_arr[t, j])
        if not (math.isfinite(ind_pct) and ind_pct >= float(p.IND_PCT_MIN)):
            return None
        rs = float(s.rs_pct[t, j])
        if not (math.isfinite(rs) and rs >= float(p.RS_MIN_PCT)):
            return None
        close = float(s.close[t, j])
        ma_trend = float(s.ma(int(p.MA_TREND))[t, j])
        ma_fast = float(s.ma(int(p.MA_FAST))[t, j])
        if not (math.isfinite(ma_trend) and math.isfinite(ma_fast) and close > ma_trend and close >= ma_fast):
            return None
        if bool(s.zt[t, j]) or bool(s.ld[t, j]):
            return None
        look = int(p.HIGH_LOOKBACK)
        highs = np.asarray(s.high[t - look + 1 : t + 1, j], dtype=np.float64)
        if highs.size < look or not np.isfinite(highs).all():
            return None
        top = float(highs.max())
        if not (top > 0.0 and close <= top * (1.0 - float(p.PULLBACK_MIN))):
            return None
        lows = np.asarray(s.low[t - 2 : t + 1, j], dtype=np.float64)
        if not np.isfinite(lows).all():
            return None
        metrics = {
            "行业动量分位": f"{ind_pct:.0f}",
            "RS 百分位": f"{rs:.0f}",
            "距10日高": f"{(close / top - 1.0) * 100:+.1f}%",
        }
        values = {"ind_pct": ind_pct, "rs_pct": rs, "low": float(lows.min()), "top": top}
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.5 × 行业动量分位 / 100 + 0.5 × 个股 RS 百分位 / 100。"""
        del f, j, t
        v = setup.values
        return 0.5 * float(v["ind_pct"]) / 100.0 + 0.5 * float(v["rs_pct"]) / 100.0

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """条件单：``break_above`` 用 C_t × 1.01，``dip_below`` 用 C_t × 0.99；止损取 min(L[t−2..t]) − 0.01。"""
        del f
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        close_q = raw_cents / 100.0
        up_next, down_next = B.next_day_limits(raw_cents, rp)
        low_q = float(setup.values["low"]) * anchor
        if str(p.ENTRY_MODE) == "dip_below":
            trigger = B.floor_tick(close_q * (1.0 - float(p.DIP_PCT)))
            if B._cents(trigger) <= B._cents(down_next):
                return Reject("触发价低于跌停")
            buy_limit = B.floor_tick(trigger * 1.005)
            stop = B.clamp_stop(B.floor_tick(low_q) - float(rp.TRIGGER_TICK), buy_limit, rp)
            return B.make_order_plan(
                trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
                strategy=self.name, entry_type=ENTRY_DIP_BELOW, exit=self.exit_spec(bp),
            )
        trigger = B.floor_tick(close_q * (1.0 + float(p.TRIGGER_PCT)))
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        stop = B.clamp_stop(B.floor_tick(low_q) - float(rp.TRIGGER_TICK), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

