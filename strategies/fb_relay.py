"""S2 首板次日接力 `fb_relay` —— STRATEGIES §5 S2。

思路：放量突破的第一个涨停板，次日如果继续走强（涨幅超过 2%），说明资金愿意接力。
不在涨停价排队，而是在次日盘中确认强度后买入。入场 ``break_above``（t 日收盘价 × 1.02），
离场 ``take_profit_pct=0.08``、``time_stop_days=2``、``hold_while_limit_up=True``。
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
class FbRelayParams:
    """S2 的初始参数（STRATEGIES §5 S2；没有经过回测验证）。"""

    TRIGGER_PCT: float = 0.02
    TAKE_PROFIT: float = 0.08
    TIME_STOP: int = 2
    HOLD_WHILE_LIMIT_UP: bool = True
    VOL_MIN: float = 1.5
    VOL_MAX: float = 6.0
    VOL_BASE_DAYS: int = 20
    VOL_PEAK_RATIO: float = 3.0  # 评分里的「量比 − 3」
    ZT_MIN: int = 40
    LD_MAX: int = 10
    ZBR_MAX: float = 0.40
    LBH_MIN: int = 3
    BAD_BOARD: float = 0.95
    FIRST_BOARD_LOOKBACK: int = 10
    BREAKOUT_DAYS: int = 60
    BREAKOUT_NEAR: float = 0.98
    AMT_MIN: float = 1e8
    AMT20_MIN: float = 5e7
    MIN_LISTED: int = 60
    MIN_PRICE: float = 3.0


PARAMS = FbRelayParams()


def _rank_pct(values: list[float]) -> list[float]:
    """把一组数值换算成 0–1 的百分位（并列取平均名次，N2 的排名约定）。"""
    n = len(values)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: (values[i], i))
    out = [0.0] * n
    start = 0
    while start < n:
        end = start
        while end + 1 < n and values[order[end + 1]] == values[order[start]]:
            end += 1
        avg_rank = (start + 1 + end + 1) / 2.0
        for pos in range(start, end + 1):
            out[order[pos]] = avg_rank / n
        start = end + 1
    return out


class FbRelayStrategy:
    """S2 首板次日接力。"""

    name = "fb_relay"
    label = "首板次日接力"
    key_params: tuple[str, ...] = ("TRIGGER_PCT", "TAKE_PROFIT", "VOL_MIN", "ZT_MIN", "BAD_BOARD")
    regime_exempt: frozenset[str] = frozenset()
    entry_type = ENTRY_BREAK_ABOVE

    def __init__(self, params: FbRelayParams | None = None) -> None:
        self.params = PARAMS if params is None else params
        needed = max(
            int(self.params.FIRST_BOARD_LOOKBACK) + 1,
            int(self.params.VOL_BASE_DAYS) + 1,
            int(self.params.BREAKOUT_DAYS) + 1,
            20,
        )
        self.window = needed
        self.warmup = needed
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
            time_stop_days=int(p.TIME_STOP),
            hold_while_limit_up=bool(p.HOLD_WHILE_LIMIT_UP),
        )

    # ---- 向量化的中间量（prefilter 与 detect 共用同一套定义） ---------------

    def _market_ok(self, s: I.Shared) -> np.ndarray:
        """情绪条件：ZT ≥ 40、LD ≤ 10、ZBR ≤ 0.40、LBH ≥ 3（逐日，长度 T）。"""
        p = self.params
        m = s.market_counts()
        return (
            (m["ZT"] >= int(p.ZT_MIN))
            & (m["LD"] <= int(p.LD_MAX))
            & (m["ZBR"] <= float(p.ZBR_MAX))
            & (m["LBH"] >= int(p.LBH_MIN))
        )

    def _vol_ratio(self, s: I.Shared) -> tuple[np.ndarray, np.ndarray]:
        """(V_t / mean(V[t−20..t−1]), 分母)。"""
        base = s.volume_mean(int(self.params.VOL_BASE_DAYS), 1)
        return s.volume / base, base

    def _prior_high(self, s: I.Shared) -> np.ndarray:
        """``max(H[t−60..t−1])``（滚动最大值后向下平移一行）。"""

        def build() -> np.ndarray:
            window = int(self.params.BREAKOUT_DAYS)
            high = s.high
            T, N = high.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T < window:
                return out
            for c0, c1 in B._col_chunks(T, N):
                top = B.rolling_max(high[:, c0:c1], window)
                out[1:, c0:c1] = top[:-1].astype(np.float32)
                del top
            return out

        return s._const(f"fb_prior_high{int(self.params.BREAKOUT_DAYS)}", build)

    def _prior_zt(self, s: I.Shared) -> np.ndarray:
        """``[t−10, t−1]`` 内的涨停次数（用于「首板」判断）。"""

        def build() -> np.ndarray:
            look = int(self.params.FIRST_BOARD_LOOKBACK)
            zt = s.zt
            T, N = zt.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T < look + 1:
                return out
            for c0, c1 in B._col_chunks(T, N):
                count = B.rolling_sum(zt[:, c0:c1].astype(np.float64), look)
                out[1:, c0:c1] = count[:-1].astype(np.float32)
                del count
            return out

        return s._const(f"fb_prior_zt{int(self.params.FIRST_BOARD_LOOKBACK)}", build)

    def _candidate_flags(self, s: I.Shared) -> np.ndarray:
        """S2 的全部向量化条件（prefilter 与 detect 都基于它）。"""
        p = self.params
        low_ratio = np.full(s.close.shape, np.nan, dtype=np.float32)
        with np.errstate(divide="ignore", invalid="ignore"):
            np.divide(s.low, s.close, out=low_ratio)
        ratio, base = self._vol_ratio(s)
        prior_high = self._prior_high(s)
        prior_zt = self._prior_zt(s)
        with np.errstate(invalid="ignore"):
            mask = s.zt & ~s.yz
            mask &= low_ratio >= np.float32(p.BAD_BOARD)
            mask &= ratio >= np.float32(p.VOL_MIN)
            mask &= ratio <= np.float32(p.VOL_MAX)
            mask &= s.close >= np.float32(p.BREAKOUT_NEAR) * prior_high
            mask &= s.amount >= np.float32(p.AMT_MIN)
        mask &= s.amount_mean(20) >= np.float32(p.AMT20_MIN)
        mask &= prior_zt <= 0.0
        mask &= self._market_ok(s)[:, None]
        return mask & s.eligible & s.price_ok

    def prefilter(self, f, panel) -> np.ndarray:
        s = self._shared(f, panel)
        return self._candidate_flags(s)

    def funnel_steps(self, f, panel) -> list[tuple[str, np.ndarray]]:
        s = self._shared(f, panel)
        return [("eligible", s.eligible), ("prefilter", self.prefilter(f, panel))]


    def detect(self, panel, f, j: int, t: int) -> Setup | None:
        """信号日 t 的条件（§5 S2 的 1–7 条，与 ``_candidate_flags`` 完全一致）。"""
        p = self.params
        t = int(t)
        if t < self.warmup - 1:
            return None
        s = self._shared(f, panel)
        if not bool(s.eligible[t, j] and s.price_ok[t, j]):
            return None
        if not bool(self._market_ok(s)[t]):
            return None
        if not bool(s.zt[t, j]) or bool(s.yz[t, j]):
            return None
        look = int(p.FIRST_BOARD_LOOKBACK)
        if bool(s.zt[t - look : t, j].any()):
            return None  # 不是首板
        close = float(s.close[t, j])
        low = float(s.low[t, j])
        if not (close > 0.0 and low / close >= float(p.BAD_BOARD)):
            return None
        base = float(s.volume_mean(int(p.VOL_BASE_DAYS), 1)[t, j])
        if not (math.isfinite(base) and base > 0.0):
            return None
        vol_ratio = float(s.volume[t, j]) / base
        if not (float(p.VOL_MIN) <= vol_ratio <= float(p.VOL_MAX)):
            return None
        prior_high = float(self._prior_high(s)[t, j])
        if not (math.isfinite(prior_high) and close >= float(p.BREAKOUT_NEAR) * prior_high):
            return None
        amount = float(s.amount[t, j])
        if not (amount >= float(p.AMT_MIN) and float(s.amount_mean(20)[t, j]) >= float(p.AMT20_MIN)):
            return None
        m = s.market_counts()
        metrics = {
            "涨停家数": f"{int(m['ZT'][t])}",
            "连板高度": f"{int(m['LBH'][t])}",
            "炸板率": f"{float(m['ZBR'][t]) * 100:.0f}%",
            "量比": f"{vol_ratio:.2f}",
            "成交额": f"{amount / 1e8:.2f} 亿",
        }
        values = {
            "amount": amount,
            "vol_ratio": vol_ratio,
            "zt_count": int(m["ZT"][t]),
            "amount_pct": 0.5,
        }
        return Setup(kind=self.name, metrics=metrics, pattern=None, values=values)

    def _score_with(self, setup: Setup, amount_pct: float) -> float:
        p = self.params
        v = setup.values
        vol_part = 1.0 - abs(float(v["vol_ratio"]) - float(p.VOL_PEAK_RATIO)) / float(p.VOL_PEAK_RATIO)
        market_part = min(float(v["zt_count"]) / 100.0, 1.0)
        return 0.4 * float(amount_pct) + 0.3 * vol_part + 0.3 * market_part

    def score(self, setup: Setup, f, j: int, t: int) -> float:
        """评分（单只时的回退：成交额百分位取 ``setup.values['amount_pct']``）。"""
        del f, j, t
        return self._score_with(setup, float(setup.values.get("amount_pct", 0.5)))

    def score_batch(self, items: list[tuple[int, Setup]], f, t: int) -> list[float]:
        """当日信号股一起评分：成交额在信号股中的百分位需要横截面（N2）。"""
        del f, t
        if not items:
            return []
        amounts = [float(setup.values["amount"]) for _, setup in items]
        pcts = _rank_pct(amounts)
        out: list[float] = []
        for (_, setup), pct in zip(items, pcts):
            setup.values["amount_pct"] = float(pct)
            out.append(self._score_with(setup, float(pct)))
        return out

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float):
        """``break_above``：触发价 = t 日收盘价 × 1.02（向下取整），限价 = 触发价 × 1.01；止损 = C_t × 0.97。"""
        del f
        p = self.params
        g_t = float(np.asarray(panel.g)[t, j])
        raw_cents = int(np.asarray(panel.close_raw)[t, j])
        date = int(np.asarray(panel.dates)[t])
        if not (g_t > 0.0 and math.isfinite(g_t)):
            return Reject("复权因子无效")
        close_q = raw_cents / 100.0
        up_next, _ = B.next_day_limits(raw_cents, rp)
        trigger = B.floor_tick(close_q * (1.0 + float(p.TRIGGER_PCT)))
        if B._cents(trigger) >= B._cents(up_next):
            return Reject("突破需涨停")
        buy_limit = min(B.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up_next)
        stop = B.clamp_stop(B.floor_tick(close_q * 0.97), buy_limit, rp)
        return B.make_order_plan(
            trigger, buy_limit, stop, raw_cents, rp, bp, date, capital, mult,
            strategy=self.name, entry_type=ENTRY_BREAK_ABOVE, exit=self.exit_spec(bp),
        )

