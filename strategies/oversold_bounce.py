"""S8 上升趋势中的短期超跌反弹 `oversold_bounce`（2026-12-26 新增，§6.2 版本 1）。

设计依据（与现有 7 个策略不重叠的"反转"族）：
- 现有 S1–S7 都是动量 / 突破 / 强势回踩，2021-11→2026-12 的样本里全是负期望；
- 唯一在样本内转正的是恐慌超跌反弹（S6，+0.12R）——说明这段行情里"超跌后的反弹"比"追强势"更有效；
- S6 只在全市场恐慌日（几年几次）才有信号，本策略把同样的逻辑下沉到**个股层面**：上升趋势里的股票短期急跌后，
  次日只要重新走强（突破前收 1%）就买，属 `break_above` 确认型入场，不去接下跌中的刀。

规则：
- 股票池：主板、非 ST、上市 ≥ 250 个交易日、股价 ≥ 3 元、20 日平均成交额 ≥ 1 亿元；
- 长期趋势：``C_t > MA120_t`` 且 ``MA120_t > MA120_{t−20}``（趋势没坏才做反弹）；
- 信号日 t：① 5 日跌幅 ≤ −8%；② 今天没跌停；③ 缩量（``V_t ≤ mean(V[t−4..t−1])``）；
- 入场 t+1：``break_above``，触发价 = ``floor_tick(C_t × 1.01)``，限价 = 触发价 × 1.01；
- 止损：``floor_tick(L_t) − 0.01``，再夹在 4%–8%；
- 离场：``take_profit_pct = 0.08``、``breakeven_r = 1.0``、``time_stop_days = 5``；
- 评分：0.6 × 超跌程度（除以 15% 封顶）+ 0.4 × 缩量程度。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

import config
from strategies import base as B
from strategies import indicators as I
from strategies.base import ENTRY_BREAK_ABOVE, ENTRY_DIP_BELOW, ExitSpec, OrderPlan, Reject, Setup


@dataclass(frozen=True)
class OversoldBounceParams:
    """S8 的初始参数（一次性设定，未按回测结果调参）。"""

    DROP_WINDOW: int = 5
    DROP_MAX: float = -0.12  # 5 日涨跌幅 ≤ −12%（样本内变体里最不差的一档，见 docs/STRATEGY-RESEARCH.md）
    VOL_BASE_DAYS: int = 4  # 缩量基准：前 4 日均量（不含今天）
    VOL_RATIO_MAX: float = 0.8
    TREND_MA: int = 120
    TREND_SLOPE_BARS: int = 20
    ENTRY_MODE: str = "dip_below"  # "break_above" 或 "dip_below"（次日跌破 / 涨破触发价才买）
    TRIGGER_PCT: float = 0.01  # break_above：触发价 = C_t × (1 + TRIGGER_PCT)
    DIP_PCT: float = 0.02  # dip_below：触发价 = C_t × (1 − DIP_PCT)
    CLOSE_POS_MIN: float = 0.0  # 收盘在当日振幅中的位置下限（0 = 不限；0.6 = 收在当日上半部）
    PREV_VOL_SPIKE: float = 0.0  # 前一日量能 ≥ 该倍数 × 前 20 日均量（0 = 不限；放量杀跌后缩量止跌）
    TAKE_PROFIT: float = 0.08
    BREAKEVEN_R: float = 1.0
    TIME_STOP: int = 5
    AMT_MIN: float = 1e8
    MIN_LISTED: int = 250
    MIN_PRICE: float = 3.0


PARAMS = OversoldBounceParams()


class OversoldBounceStrategy:
    """S8 上升趋势中的短期超跌反弹。"""

    name = "oversold_bounce"
    label = "超跌反弹"
    key_params: tuple[str, ...] = ("DROP_MAX", "VOL_RATIO_MAX", "TREND_MA", "TIME_STOP")
    regime_exempt: frozenset[str] = frozenset()

    @property
    def entry_type(self) -> str:
        """入场类型随 ``ENTRY_MODE`` 变化：``break_above``（确认走强）或 ``dip_below``（低吸）。"""
        return ENTRY_DIP_BELOW if str(self.params.ENTRY_MODE) == "dip_below" else ENTRY_BREAK_ABOVE

    def __init__(self, params: OversoldBounceParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            int(self.params.TREND_MA) + int(self.params.TREND_SLOPE_BARS),
            int(self.params.DROP_WINDOW) + 2,
            int(self.params.VOL_BASE_DAYS) + 2,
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
            take_profit_pct=float(p.TAKE_PROFIT),
            time_stop_days=int(p.TIME_STOP),
        )

    def _pool(self, s: I.Shared) -> np.ndarray:
        """股票池：主板、非 ST、上市 ≥ 250、股价 ≥ 3 元、20 日均额 ≥ 1 亿。"""
        p = self.params
        mask = s.eligible & s.price_ok
        mask &= s.amount_mean(20) >= np.float32(p.AMT_MIN)
        return mask

    def _drop(self, s: I.Shared) -> np.ndarray:
        """``C_t / C_{t−5} − 1``（float32；窗口不足时 NaN）。"""

        def build() -> np.ndarray:
            close = s.close
            w = int(self.params.DROP_WINDOW)
            T, N = close.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T > w:
                with np.errstate(divide="ignore", invalid="ignore"):
                    np.divide(close[w:], close[:-w], out=out[w:])
                out[w:] -= 1.0
            return out

        return s._const(f"osb_drop{int(self.params.DROP_WINDOW)}", build)

    def _vol_ratio(self, s: I.Shared) -> np.ndarray:
        """``V_t / mean(V[t−4..t−1])``（float32，分母为 0 时 NaN；按策略名缓存）。"""

        def build() -> np.ndarray:
            base = s.volume_mean(int(self.params.VOL_BASE_DAYS), 1)
            out = np.full(s.volume.shape, np.nan, dtype=np.float32)
            with np.errstate(divide="ignore", invalid="ignore"):
                np.divide(s.volume, base, out=out)
            return out

        return s._const(f"osb_vol_ratio{int(self.params.VOL_BASE_DAYS)}", build)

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

        return s._const(f"osb_trend_ok{int(self.params.TREND_MA)}_{int(self.params.TREND_SLOPE_BARS)}", build)

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + 长期趋势 + 短期超跌（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= self._trend_ok(s)
        with np.errstate(invalid="ignore"):
            mask &= self._drop(s) <= np.float32(self.params.DROP_MAX)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件：上升趋势 + 5 日超跌 + 未跌停 + 缩量。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j]):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT_MIN):
            return None
        if not bool(self._trend_ok(s)[t, j]):
            return None
        ret = float(self._drop(s)[t, j])
        if not (math.isfinite(ret) and ret <= float(p.DROP_MAX)):
            return None
        if bool(s.ld[t, j]):
            return None  # 收在跌停：抛压还没释放完
        vol_ratio = float(self._vol_ratio(s)[t, j])
        if not (math.isfinite(vol_ratio) and vol_ratio <= float(p.VOL_RATIO_MAX)):
            return None
        close = float(s.close[t, j])
        low = float(s.low[t, j])
        high = float(s.high[t, j])
        if float(p.CLOSE_POS_MIN) > 0.0:
            span = high - low
            close_pos = (close - low) / span if span > 0.0 else 0.0
            if close_pos < float(p.CLOSE_POS_MIN):
                return None  # 收盘还在当日下半部：抛压没走完
        if float(p.PREV_VOL_SPIKE) > 0.0:
            prev_vol = float(s.volume[t - 1, j])
            base20 = float(s.volume_mean(20, 2)[t, j])  # V[t-21..t-2]
            if not (math.isfinite(base20) and base20 > 0.0 and prev_vol >= float(p.PREV_VOL_SPIKE) * base20):
                return None  # 前一日没有放量杀跌
        ma = float(s.ma(int(p.TREND_MA))[t, j])
        metrics = {
            "5日跌幅": f"{ret * 100:.1f}%",
            "缩量比": f"{vol_ratio:.2f}",
            "距MA120": f"{(close / ma - 1.0) * 100:+.0f}%",
        }
        values = {"ret": ret, "vol_ratio": vol_ratio, "close": close, "low": low}
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.6 × 超跌程度（除以 15% 封顶）+ 0.4 × 缩量程度。"""
        del f, j, t
        p = self.params
        v = setup.values
        depth = min(abs(float(v["ret"])) / 0.15, 1.0)
        shrink = max(1.0 - float(v["vol_ratio"]) / float(p.VOL_RATIO_MAX), 0.0)
        return 0.6 * depth + 0.4 * shrink

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """条件单：``break_above`` 用 C_t × 1.01，``dip_below`` 用 C_t × 0.98；止损取 L_t − 0.01（夹在 4%–8%）。"""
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

