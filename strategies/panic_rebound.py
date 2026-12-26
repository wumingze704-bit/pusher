"""S6 恐慌超跌反弹 `panic_rebound`（事件型）—— STRATEGIES §5 S6。

思路：A 股恐慌性下跌（大面积跌停）之后常有快速反弹。挑选恐慌前就强势、被错杀的股票，
次日确认反弹再买入。入场 ``break_above``（t 日收盘价 × 1.02）；
闸门豁免：恐慌、趋势破坏、波动放大、宽度规则（``regime_exempt``）。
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

# S6 豁免的市场类闸门规则（§3.3：策略专门在恐慌之后交易；健康度规则照常）
PANIC_EXEMPT: frozenset[str] = frozenset({"宽度偏弱", "宽度极弱", "恐慌", "趋势破坏", "波动放大"})


@dataclass(frozen=True)
class PanicReboundParams:
    """S6 的初始参数（STRATEGIES §5 S6；没有经过回测验证）。"""

    PANIC_LOOKBACK: int = 2  # t 日或 t−1 日满足恐慌条件
    RS_PRE_OFFSET: int = 5
    RS_PRE_MIN: float = 70.0
    DROP_WINDOW: int = 5
    DROP_MAX: float = -0.15
    TRIGGER_PCT: float = 0.02
    TAKE_PROFIT: float = 0.10
    TIME_STOP: int = 5
    BREAKEVEN_R: float = 1.0
    AMT20_MIN: float = 1e8
    MIN_LISTED: int = 250
    MIN_PRICE: float = 3.0


PARAMS = PanicReboundParams()


class PanicReboundStrategy:
    """S6 恐慌超跌反弹（事件型）。"""

    name = "panic_rebound"
    label = "恐慌超跌反弹"
    key_params: tuple[str, ...] = ("DROP_MAX", "RS_PRE_MIN", "TAKE_PROFIT", "TIME_STOP")
    regime_exempt = PANIC_EXEMPT
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: PanicReboundParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            _RS_WINDOW + int(self.params.RS_PRE_OFFSET),
            int(self.params.DROP_WINDOW),
            int(self.params.PANIC_LOOKBACK),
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
            take_profit_pct=float(p.TAKE_PROFIT),
            breakeven_r=float(p.BREAKEVEN_R),
            time_stop_days=int(p.TIME_STOP),
        )

    def _pool(self, s: I.Shared) -> np.ndarray:
        """股票池：主板、非 ST、上市 ≥ 250、股价 ≥ 3 元、20 日均额 ≥ 1 亿。"""
        p = self.params
        mask = s.eligible & s.price_ok
        mask &= s.amount_mean(20) >= np.float32(p.AMT20_MIN)
        return mask

    def _panic_days(self, s: I.Shared) -> np.ndarray:
        """t 日或 t−1 日满足恐慌条件（长度 T 的 bool）。"""

        def build() -> np.ndarray:
            panic = s.market_panic(self.sp)
            out = panic.copy()
            look = int(self.params.PANIC_LOOKBACK)
            for k in range(1, look):
                out[k:] |= panic[: panic.size - k]
            return out

        return s._const("panic_window", build)

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + 恐慌窗口（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= self._panic_days(s)[:, None]
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件（§5 S6 的 1–4 条）。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j]):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT20_MIN):
            return None
        if not bool(self._panic_days(s)[t]):
            return None
        off = int(p.RS_PRE_OFFSET)
        rs_pre = float(s.rs_pct[t - off, j])
        if not (math.isfinite(rs_pre) and rs_pre >= float(p.RS_PRE_MIN)):
            return None
        win = int(p.DROP_WINDOW)
        close = float(s.close[t, j])
        close_prev = float(s.close[t - win, j])
        if not (close > 0.0 and close_prev > 0.0 and math.isfinite(close) and math.isfinite(close_prev)):
            return None
        ret = close / close_prev - 1.0
        if not ret <= float(p.DROP_MAX):
            return None
        if bool(s.ld[t, j]):
            return None  # 收在跌停 → 卖压没有松动
        m = s.market_metrics()
        drop = 1.0 - close / close_prev
        metrics = {
            "恐慌前 RS": f"{rs_pre:.0f}",
            "5日跌幅": f"{ret * 100:.1f}%",
            "跌停占比": f"{float(m['limdown'][t]) * 100:.1f}%" if math.isfinite(float(m["limdown"][t])) else "-",
        }
        values = {"rs_pre": rs_pre, "drop": drop, "ret": ret, "low": float(s.low[t, j])}
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.5·RS(t−5)/100 + 0.5·min(超跌幅度/0.3, 1)。"""
        del f, j, t
        v = setup.values
        return 0.5 * float(v["rs_pre"]) / 100.0 + 0.5 * min(float(v["drop"]) / 0.3, 1.0)

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = t 日收盘价 × 1.02；止损 = floor_tick(L_t) − 0.01（夹在 4%–8%）。"""
        del f
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        close_q = raw_cents / 100.0
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(close_q * (1.0 + float(p.TRIGGER_PCT)))
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        low_q = float(setup.values["low"]) * anchor
        stop = B.clamp_stop(B.floor_tick(low_q) - float(rp.TRIGGER_TICK), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

