"""S3 涨停回调低吸 `zt_pullback` —— STRATEGIES §5 S3。

思路：短期内多次涨停的强势股，缩量回调到关键位置时低吸，博取第二波（“龙回头”的简化版）。
入场 ``dip_below``（回调低吸）：触发价 = floor_tick(max(MA10_t, HH − 0.618·(HH − BL)))，
限价 = 触发价 × 1.005；止盈价 = floor_tick(HH × 0.97)；``time_stop_days=8``。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

import config
from strategies import base as B
from strategies import indicators as I
from strategies.base import ENTRY_DIP_BELOW, ExitSpec, OrderPlan, Reject, Setup


@dataclass(frozen=True)
class ZtPullbackParams:
    """S3 的初始参数（STRATEGIES §5 S3；没有经过回测验证）。"""

    RALLY_LOOKBACK: int = 15
    RALLY_OFFSET: int = 3
    ZT_MIN_COUNT: int = 2
    HIGH_BEFORE: int = 10
    RISE_MIN: float = 0.30
    PULL_MIN: float = 0.30
    PULL_MAX: float = 0.60
    FIB: float = 0.618
    VOL_RATIO_MAX: float = 0.5
    VOL_SHORT_DAYS: int = 3
    TRIGGER_MIN: float = 0.92
    TRIGGER_MAX: float = 0.99
    BUY_LIMIT_MULT: float = 1.005
    STOP_MULT: float = 0.94
    TAKE_PROFIT_COEF: float = 0.97
    BREAKEVEN_R: float = 1.0
    TIME_STOP: int = 8
    AMT20_MIN: float = 1e8
    MIN_LISTED: int = 60
    MIN_PRICE: float = 3.0
    ATRP_MIN: float = 0.03


PARAMS = ZtPullbackParams()


class ZtPullbackStrategy:
    """S3 涨停回调低吸。"""

    name = "zt_pullback"
    label = "涨停回调低吸"
    key_params: tuple[str, ...] = ("PULL_MIN", "PULL_MAX", "VOL_RATIO_MAX", "TAKE_PROFIT_COEF", "TIME_STOP")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_DIP_BELOW

    def __init__(self, params: ZtPullbackParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = int(self.params.RALLY_LOOKBACK) + int(self.params.HIGH_BEFORE) + 2
        self.window = max(needed, 30)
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
        return ExitSpec(breakeven_r=float(p.BREAKEVEN_R), time_stop_days=int(p.TIME_STOP))

    def _pool(self, s: I.Shared) -> np.ndarray:
        """股票池：主板、非 ST、上市 ≥ 60、股价 ≥ 3 元、elastic(t)。"""
        p = self.params
        mask = s.eligible & s.price_ok & s.elastic
        mask &= s.atrp >= np.float32(p.ATRP_MIN)
        mask &= s.amount_mean(20) >= np.float32(p.AMT20_MIN)
        return mask

    def _rally_zt_count(self, s: I.Shared) -> np.ndarray:
        """``[t−15, t−3]`` 内的涨停次数（向量化）。"""

        def build() -> np.ndarray:
            look = int(self.params.RALLY_LOOKBACK) - int(self.params.RALLY_OFFSET) + 1
            shift = int(self.params.RALLY_OFFSET)
            zt = s.zt
            T, N = zt.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T <= look + shift:
                return out
            for c0, c1 in B._col_chunks(T, N):
                count = B.rolling_sum(zt[:, c0:c1].astype(np.float64), look)
                out[shift:, c0:c1] = count[: T - shift].astype(np.float32)
                del count
            return out

        return s._const("zt_pullback_count", build)

    def prefilter(self, f, panel) -> np.ndarray:
        """第一阶段：股票池 + 近期涨停次数（necessary condition）。"""
        s = self._shared(f, panel)
        mask = self._pool(s)
        mask &= self._rally_zt_count(s) >= np.float32(self.params.ZT_MIN_COUNT)
        return mask

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("pool", self._pool(s)), ("prefilter", self.prefilter(f, panel))]

    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件（§5 S3 的 1–6 条）。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j] and s.elastic[t, j]):
            return None
        if not float(s.amount_mean(20)[t, j]) >= float(p.AMT20_MIN):
            return None
        look, off = int(p.RALLY_LOOKBACK), int(p.RALLY_OFFSET)
        start, end = t - look, t - off  # 拉升区间 [t−15, t−3]
        zt_count = int(np.count_nonzero(s.zt[start : end + 1, j]))
        if zt_count < int(p.ZT_MIN_COUNT):
            return None
        highs = np.asarray(s.high[start : end + 1, j], dtype=np.float64)
        if highs.size < look - off + 1 or not np.isfinite(highs).all():
            return None
        p_idx = start + int(np.argmax(highs))
        hh = float(highs.max())
        if p_idx - int(p.HIGH_BEFORE) < 0:
            return None
        lows = np.asarray(s.low[p_idx - int(p.HIGH_BEFORE) : p_idx + 1, j], dtype=np.float64)
        if not np.isfinite(lows).all():
            return None
        bl = float(lows.min())
        if bl <= 0.0:
            return None
        if hh / bl - 1.0 < float(p.RISE_MIN):
            return None
        close = float(s.close[t, j])
        if not (math.isfinite(close) and close < hh and hh > bl):
            return None
        r = (hh - close) / (hh - bl)
        if not (float(p.PULL_MIN) <= r <= float(p.PULL_MAX)):
            return None
        if bool(s.ld[p_idx + 1 : t + 1, j].any()):
            return None  # (p, t] 内出现跌停
        short_days = int(p.VOL_SHORT_DAYS)
        vol_now = float(np.mean(np.asarray(s.volume[t - short_days + 1 : t + 1, j], dtype=np.float64)))
        vol_ref = float(np.mean(np.asarray(s.volume[p_idx - short_days + 1 : p_idx + 1, j], dtype=np.float64)))
        if not (vol_ref > 0.0 and math.isfinite(vol_now) and math.isfinite(vol_ref)):
            return None
        vol_ratio = vol_now / vol_ref
        if vol_ratio > float(p.VOL_RATIO_MAX):
            return None
        ma20 = float(s.ma(20)[t, j])
        ma10 = float(s.ma(10)[t, j])
        if not (math.isfinite(ma20) and math.isfinite(ma10) and close >= ma20):
            return None
        metrics = {
            "近15日涨停": f"{zt_count} 次",
            "回调位置": f"{r * 100:.0f}%",
            "缩量比": f"{vol_ratio:.2f}",
            "前高": f"{hh:.2f}",
        }
        values = {
            "hh": hh,
            "bl": bl,
            "r": r,
            "vol_ratio": vol_ratio,
            "ma10": ma10,
        }
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分：0.5·(1 − r) + 0.5·缩量程度。"""
        del f, j, t
        p = self.params
        v = setup.values
        shrink = 1.0 - float(v["vol_ratio"]) / float(p.VOL_RATIO_MAX)
        return 0.5 * (1.0 - float(v["r"])) + 0.5 * shrink


    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``dip_below`` 回调低吸：触发价、(0.92–0.99)·C_t 区间、限价、止损与止盈价。"""
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        anchor = 1.0 / g_t
        v = setup.values
        hh_q = float(v["hh"]) * anchor
        bl_q = float(v["bl"]) * anchor
        ma10_q = float(v["ma10"]) * anchor
        close_q = raw_cents / 100.0
        level = hh_q - float(p.FIB) * (hh_q - bl_q)
        trigger = B.floor_tick(max(ma10_q, level))
        if not (float(p.TRIGGER_MIN) * close_q <= trigger <= float(p.TRIGGER_MAX) * close_q):
            return Reject("触发价不在回调区间")
        buy_limit = B.floor_tick(trigger * float(p.BUY_LIMIT_MULT))
        stop = B.clamp_stop(B.floor_tick(buy_limit * float(p.STOP_MULT)), buy_limit, rp)
        take_profit = B.floor_tick(hh_q * float(p.TAKE_PROFIT_COEF))
        if not (take_profit > buy_limit):
            take_profit = 0.0
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_DIP_BELOW, take_profit=take_profit, exit=self.exit_spec(bp),
        )

