"""§4 共用指标（全部用本地日线计算）：策略插件共享的横截面与弹性指标。

设计要点：
- 全部指标按需计算并缓存（``Shared`` 的 ``_cache``），避免整表数组同时驻留内存（§3.8）；
- 逐列滚动一律调用 ``base`` 的 N1 滚动函数（逐偏移累加），因此满足截断不变性与投毒测试；
- 横截面计数用整数、百分位按 ``(值, 代码)`` 排名并取平均名次（N2）；
- ``E_t``（``eligible``）由每个策略自己的 ``min_listed`` 决定，所以缓存按 ``min_listed`` 分开。

符号（STRATEGIES §4）：``zt/yz/touch/zb/ld/lb`` 为个股涨跌停标志；``ZT/LD/ZBR/LBH`` 为市场情绪；
``ATRP/BIG60/ZT120/R20P`` 与 ``elastic(t)`` 为弹性与动量指标。
"""

from __future__ import annotations

import math

import numpy as np

import config
from strategies import base as B

# lim 标志位（§3.7）
LIM_YZ_UP = 0b00001
LIM_YZ_DOWN = 0b00010
LIM_ZT = 0b00100
LIM_LD = 0b01000
LIM_TOUCH_UP = 0b10000

ATRP_WINDOW = 20  # §4：ATRP = ATR20 / C
BIG60_WINDOW = 60
BIG60_THRESHOLD = 0.05
ZT120_WINDOW = 120
ELASTIC_ATRP = 0.03
ELASTIC_BIG60 = 3


def _rolling_mean_nan(x: np.ndarray, mask: np.ndarray, w: int) -> np.ndarray:
    """滚动均值（忽略 NaN：分子分母各做一次逐偏移累加，N1）；分母为 0 时为 NaN。"""
    arr = np.asarray(x, dtype=np.float64)
    msk = np.asarray(mask, dtype=np.float64)
    T, N = arr.shape
    n = int(w)
    out = np.full((T, N), np.nan, dtype=np.float32)
    if T < n:
        return out
    for c0, c1 in B._col_chunks(T, N):
        block = arr[:, c0:c1]
        mblock = msk[:, c0:c1]
        num = block[n - 1 :].copy()
        den = mblock[n - 1 :].copy()
        for k in range(1, n):
            num += block[n - 1 - k : T - k]
            den += mblock[n - 1 - k : T - k]
        with np.errstate(invalid="ignore", divide="ignore"):
            res = np.where(den > 0, num / den, np.nan)
        out[n - 1 :, c0:c1] = res.astype(np.float32)
        del num, den, res
    return out


def _mean_cols(x: np.ndarray, w: int) -> np.ndarray:
    """滚动均值（N1，按列分块）：``rolling_sum(x, w) / w`` 后转 float32。"""
    arr = np.asarray(x)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float32)
    if T < n:
        return out
    for c0, c1 in B._col_chunks(T, arr.shape[1]):
        block = np.asarray(arr[:, c0:c1], dtype=np.float64)
        acc = np.empty((T - n + 1, c1 - c0), dtype=np.float64)
        acc[...] = block[n - 1 :]
        for k in range(1, n):
            acc += block[n - 1 - k : T - k]
        np.divide(acc, float(n), out=acc)
        out[n - 1 :, c0:c1] = acc.astype(np.float32)
        del acc
    return out


def _rank_pct_1d(values: np.ndarray) -> np.ndarray:
    """一维数组的百分位（0–100，并列取平均名次）。"""
    n = int(values.size)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    order = np.argsort(values, kind="stable")
    ordered = values[order]
    starts = np.flatnonzero(np.r_[True, ordered[1:] != ordered[:-1]])
    ends = np.r_[starts[1:], n]
    avg_rank = (starts + 1.0 + ends) / 2.0
    ranks = np.repeat(avg_rank, ends - starts)
    out = np.empty(n, dtype=np.float64)
    out[order] = ranks / n * 100.0
    return out


def _percentile(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """逐日横截面百分位（0–100）：只在当日 ``mask`` 且数值有效的股票中排名，并列取平均名次。"""
    T, N = values.shape
    out = np.full((T, N), np.nan, dtype=np.float32)
    for t in range(T):
        idx = np.flatnonzero(mask[t] & np.isfinite(values[t]))
        n = int(idx.size)
        if n == 0:
            continue
        row_values = values[t, idx]
        order = np.argsort(row_values, kind="stable")
        ordered = row_values[order]
        starts = np.flatnonzero(np.r_[True, ordered[1:] != ordered[:-1]])
        ends = np.r_[starts[1:], n]
        avg_rank = (starts + 1.0 + ends) / 2.0  # 1-based 平均名次
        ranks = np.repeat(avg_rank, ends - starts)
        row = np.empty(n, dtype=np.float32)
        row[order] = (ranks / n * 100.0).astype(np.float32)
        out[t, idx] = row
    return out


class Shared:
    """一个 ``min_listed`` 下的共用指标（按需计算并缓存）。

    ``panel`` 只要求带 §3.7 的字段（``data_manager.Panel`` 或测试替身）。
    """

    def __init__(self, panel, min_listed: int, sp=None) -> None:
        self.panel = panel
        self.min_listed = int(min_listed)
        self.sp = config.STRATEGY if sp is None else sp
        self._cache: dict[str, np.ndarray] = {}

    # ---- 基础数组 ---------------------------------------------------------

    def _field(self, name: str, dtype=None) -> np.ndarray:
        arr = np.asarray(getattr(self.panel, name))
        return arr if dtype is None else arr.astype(dtype, copy=False)

    def _const(self, name: str, builder) -> np.ndarray:
        key = str(name)
        if key not in self._cache:
            self._cache[key] = builder()
        return self._cache[key]

    @property
    def shape(self) -> tuple[int, int]:
        return (int(np.asarray(self.panel.close).shape[0]), int(np.asarray(self.panel.close).shape[1]))

    @property
    def close(self) -> np.ndarray:
        return self._field("close", np.float32)

    @property
    def high(self) -> np.ndarray:
        return self._field("high", np.float32)

    @property
    def low(self) -> np.ndarray:
        return self._field("low", np.float32)

    @property
    def volume(self) -> np.ndarray:
        return self._field("volume", np.float32)

    @property
    def amount(self) -> np.ndarray:
        return self._field("amount", np.float32)

    @property
    def close_raw(self) -> np.ndarray:
        return self._field("close_raw")

    @property
    def lim(self) -> np.ndarray:
        return self._field("lim", np.uint8)

    # ---- 股票池 E_t ------------------------------------------------------

    @property
    def eligible(self) -> np.ndarray:
        """E_t：主板、非 ST、上市 ≥ ``min_listed`` 个交易日、当日有成交（§4）。"""

        def build() -> np.ndarray:
            codes = np.asarray(self.panel.codes)
            main_board = np.fromiter((B._is_main_board_code(c) for c in codes), dtype=bool, count=codes.size)
            mask = self._field("traded", bool) & ~self._field("is_st", bool)
            mask &= np.asarray(self.panel.listed_days) >= self.min_listed
            mask &= main_board[None, :]
            return mask

        return self._const("eligible", build)

    # ---- 涨停相关 --------------------------------------------------------

    @property
    def zt(self) -> np.ndarray:
        """收盘涨停（lim bit2）。"""
        return self._const("zt", lambda: (self.lim & np.uint8(LIM_ZT)) != 0)

    @property
    def yz(self) -> np.ndarray:
        """一字涨停（lim bit0）。"""
        return self._const("yz", lambda: (self.lim & np.uint8(LIM_YZ_UP)) != 0)

    @property
    def touch(self) -> np.ndarray:
        """最高价触及涨停（lim bit4）。"""
        return self._const("touch", lambda: (self.lim & np.uint8(LIM_TOUCH_UP)) != 0)

    @property
    def zb(self) -> np.ndarray:
        """炸板（近似）：触及涨停但未收在涨停。"""
        return self._const("zb", lambda: self.touch & ~self.zt)

    @property
    def ld(self) -> np.ndarray:
        """收盘跌停（lim bit3）。"""
        return self._const("ld", lambda: (self.lim & np.uint8(LIM_LD)) != 0)

    @property
    def lb(self) -> np.ndarray:
        """连板数：截至 t 连续 ``zt`` 的天数，在固定窗口 ``[t−9, t]`` 内计数（最大 10）。"""

        def build() -> np.ndarray:
            zt = self.zt
            T, N = zt.shape
            out = np.zeros((T, N), dtype=np.int16)
            for k in range(10):
                if T < k + 1:
                    break
                part = np.zeros((T, N), dtype=bool)
                for c0, c1 in B._col_chunks(T, N):
                    part[:, c0:c1] = B.rolling_min(zt[:, c0:c1].astype(np.uint8), k + 1) >= 1.0
                out += part.astype(np.int16)
            return out

        return self._const("lb", build)

    # ---- 市场情绪（在 E_t 上） -------------------------------------------

    def market_counts(self) -> dict[str, np.ndarray]:
        """``ZT / LD / ZBR / LBH``（长度 T 的数组）：涨停家数、跌停家数、炸板率、连板高度。"""

        def build() -> np.ndarray:
            eligible = self.eligible
            zt, zb, ld, lb = self.zt, self.zb, self.ld, self.lb
            T = zt.shape[0]
            packed = np.zeros((4, T), dtype=np.int32)
            for t in range(T):
                idx = np.flatnonzero(eligible[t])
                if idx.size == 0:
                    continue
                packed[0, t] = int(np.count_nonzero(zt[t, idx]))
                packed[1, t] = int(np.count_nonzero(ld[t, idx]))
                packed[2, t] = int(np.count_nonzero(zb[t, idx]))
                packed[3, t] = int(lb[t, idx].max())
            return packed

        packed = self._const("market_counts", build)
        zt_count, ld_count, zb_count, lbh = packed[0], packed[1], packed[2], packed[3]
        denom = zt_count + zb_count
        zbr = np.zeros(zt_count.shape[0], dtype=np.float64)
        mask = denom > 0
        zbr[mask] = zb_count[mask] / denom[mask]
        return {"ZT": zt_count, "LD": ld_count, "ZBR": zbr, "LBH": lbh}

    # ---- 均线、ATR、成交额 ------------------------------------------------

    def ma(self, n: int) -> np.ndarray:
        """``MA_n``（float32，N1）。"""
        return self._const(f"ma{int(n)}", lambda: _mean_cols(self.close, int(n)))

    def atr_pct(self, n: int) -> np.ndarray:
        """``ATR_n / C``（float32）：§4.2 的 ATR 用 SMA，不用 Wilder。"""

        def build() -> np.ndarray:
            close = self.close
            high, low = self.high, self.low
            prev = np.empty_like(close)
            prev[0] = np.nan
            prev[1:] = close[:-1]
            tr = np.maximum(high, prev)
            np.minimum(low, prev, out=prev)
            tr -= prev
            del prev
            out = _mean_cols(tr, int(n))
            np.divide(out, close, out=out)
            del tr
            return out

        return self._const(f"atr_pct{int(n)}", build)

    def atr_ratio(self, short: int, long: int) -> np.ndarray:
        """``ATR_short / ATR_long``（float32）。"""

        def build() -> np.ndarray:
            a = self.atr_pct(int(short))
            b = self.atr_pct(int(long))
            out = np.full(a.shape, np.nan, dtype=np.float32)
            np.divide(a, b, out=out)
            return out

        return self._const(f"atr_ratio{int(short)}_{int(long)}", build)

    def amount_mean(self, w: int) -> np.ndarray:
        """近 ``w`` 日平均成交额（float32）。"""
        return self._const(f"amtmean{int(w)}", lambda: _mean_cols(self.amount, int(w)))

    def volume_mean(self, w: int, shift: int = 0) -> np.ndarray:
        """``mean(V[t−shift−w+1 .. t−shift])``（float32，shift=0 即近 w 日均量）。"""

        def build() -> np.ndarray:
            mean = _mean_cols(self.volume, int(w))
            if int(shift) <= 0:
                return mean
            out = np.full(mean.shape, np.nan, dtype=np.float32)
            out[int(shift) :] = mean[: mean.shape[0] - int(shift)]
            return out

        return self._const(f"volmean{int(w)}_{int(shift)}", build)

    # ---- T21 扩展数据：换手率 / 行业 ---------------------------------------

    @property
    def turn(self) -> np.ndarray | None:
        """换手率（%）：T×N float32；面板没带扩展数据（``data/extras.parquet``）时为 None。"""
        raw = getattr(self.panel, "turn", None)
        if raw is None:
            return None
        return self._const("turn", lambda: np.asarray(raw, dtype=np.float32))

    def turn_mean(self, w: int, shift: int = 0) -> np.ndarray | None:
        """近 ``w`` 日换手率均值（忽略 NaN；``shift`` 向后平移天数）；没有 turn 时返回 None。"""
        if self.turn is None:
            return None

        def build() -> np.ndarray:
            turn = self.turn
            mask = np.isfinite(turn)
            mean = _rolling_mean_nan(np.where(mask, turn, 0.0), mask, int(w))
            if int(shift) <= 0:
                return mean
            out = np.full(mean.shape, np.nan, dtype=np.float32)
            out[int(shift) :] = mean[: mean.shape[0] - int(shift)]
            return out

        return self._const(f"turn_mean{int(w)}_{int(shift)}", build)

    @property
    def industry(self) -> np.ndarray | None:
        """行业编号（N, int16；-1 = 未知）；面板没带行业分类（``data/industry.parquet``）时为 None。"""
        raw = getattr(self.panel, "industry", None)
        return None if raw is None else np.asarray(raw, dtype=np.int16)

    def industry_momentum_pct(self, window: int = 20, min_members: int = 5) -> np.ndarray | None:
        """行业等权 ``window`` 日涨幅在当日各行业中的百分位（T×N float32，0–100）；没有行业数据返回 None。

        每个交易日：对 ``eligible`` 且涨幅有效的股票按行业求等权均值（成分数 < ``min_members`` 的行业不计），
        在该日所有有效行业里排名（并列取平均名次），再把结果广播回个股（行业未知 → NaN）。
        注意：行业分类是**当前快照**（BaoStock 只给当前分类），回测用它含幸存者偏差。
        """
        if self.industry is None:
            return None

        def build() -> np.ndarray:
            ind = np.asarray(self.industry, dtype=np.int64)
            close = self.close
            T, N = close.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            n_ind = int(ind.max()) + 1 if N else 0
            if n_ind <= 0:
                return out
            ret = np.full((T, N), np.nan, dtype=np.float32)
            w = int(window)
            if T > w:
                with np.errstate(divide="ignore", invalid="ignore"):
                    np.divide(close[w:], close[:-w], out=ret[w:])
                ret[w:] -= 1.0
            eligible = self.eligible
            known = ind >= 0
            for t in range(w, T):
                idx = np.flatnonzero(eligible[t] & known & np.isfinite(ret[t]))
                if idx.size == 0:
                    continue
                groups = ind[idx]
                sums = np.bincount(groups, weights=ret[t, idx].astype(np.float64), minlength=n_ind)
                cnts = np.bincount(groups, minlength=n_ind)
                valid = cnts >= int(min_members)
                if not bool(valid.any()):
                    continue
                pct = np.full(n_ind, np.nan, dtype=np.float32)
                pct[valid] = _rank_pct_1d(sums[valid] / cnts[valid]).astype(np.float32)
                out[t] = np.where(known, pct[np.clip(ind, 0, n_ind - 1)], np.nan)
            return out

        return self._const(f"ind_mom_pct{int(window)}_{int(min_members)}", build)



    # ---- 弹性与动量 -------------------------------------------------------

    @property
    def atrp(self) -> np.ndarray:
        """``ATRP``：ATR20 / C（float32）。"""
        return self.atr_pct(ATRP_WINDOW)

    def _count_flags(self, key: str, flag: np.ndarray, w: int) -> np.ndarray:
        """近 w 日 ``flag`` 的天数（float32，N1；窗口不足时为 NaN）。"""

        def build() -> np.ndarray:
            T, N = flag.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T < int(w):
                return out
            for c0, c1 in B._col_chunks(T, N):
                acc = B.rolling_sum(flag[:, c0:c1].astype(np.float64), int(w))
                out[:, c0:c1] = acc.astype(np.float32)
                del acc
            return out

        return self._const(key, build)

    def _big60_flags(self) -> np.ndarray:
        """近 60 日的日涨跌幅绝对值 ≥ 5% 的天（bool）。"""

        def build() -> np.ndarray:
            close = self.close
            flags = np.zeros(close.shape, dtype=bool)
            if close.shape[0] > 1:
                with np.errstate(divide="ignore", invalid="ignore"):
                    ret = close[1:] / close[:-1] - 1.0
                flags[1:] = np.abs(ret) >= np.float32(BIG60_THRESHOLD)
                del ret
            return flags

        return self._const("big60_flags", build)

    @property
    def big60(self) -> np.ndarray:
        """``BIG60``：近 60 日日涨跌幅绝对值 ≥ 5% 的天数（float32）。"""
        return self._count_flags("big60", self._big60_flags(), BIG60_WINDOW)

    @property
    def zt120(self) -> np.ndarray:
        """``ZT120``：近 120 日的涨停次数（float32）。"""
        return self._count_flags("zt120", self.zt, ZT120_WINDOW)

    @property
    def r20(self) -> np.ndarray:
        """20 日涨幅 ``C_t / C_{t−20} − 1``（float32；前 20 行为 NaN）。"""

        def build() -> np.ndarray:
            close = self.close
            T, N = close.shape
            out = np.full((T, N), np.nan, dtype=np.float32)
            if T > 20:
                with np.errstate(divide="ignore", invalid="ignore"):
                    np.divide(close[20:], close[:-20], out=out[20:])
                out[20:] -= 1.0
            return out

        return self._const("r20", build)

    @property
    def r20p(self) -> np.ndarray:
        """``R20P``：20 日涨幅在 ``E_t`` 中的百分位（0–100，float32）。"""
        return self._const("r20p", lambda: _percentile(self.r20.astype(np.float64), self.eligible))

    @property
    def rs_pct(self) -> np.ndarray:
        """``RS_pct``：RS_raw 在 ``E_t`` 中的百分位（0–100，float32）。"""

        def build() -> np.ndarray:
            close = self.close
            T, N = close.shape
            total = np.zeros((T, N), dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                for k, weight in sorted(self.sp.RS_WEIGHTS.items()):
                    step = int(k)
                    if step >= T:
                        return np.full((T, N), np.nan, dtype=np.float32)
                    part = np.full((T, N), np.nan, dtype=np.float64)
                    np.divide(close[step:], close[:-step], out=part[step:])
                    part[step:] -= 1.0
                    total += float(weight) * part
                    del part
            return _percentile(total, self.eligible)

        return self._const("rs_pct", build)

    @property
    def elastic(self) -> np.ndarray:
        """通用弹性条件 ``elastic(t)``：``ATRP ≥ 3%`` 且（``BIG60 ≥ 3`` 或 ``ZT120 ≥ 1``）。"""

        def build() -> np.ndarray:
            mask = self.atrp >= np.float32(ELASTIC_ATRP)
            strong = (self.big60 >= np.float32(ELASTIC_BIG60)) | (self.zt120 >= np.float32(1.0))
            return mask & strong

        return self._const("elastic", build)

    @property
    def price_ok(self) -> np.ndarray:
        """不复权收盘价 ≥ ``MIN_PRICE``（元）。"""
        return self._const(
            "price_ok",
            lambda: self.close_raw >= int(round(float(self.sp.MIN_PRICE) * 100.0)),
        )


    # ---- 市场恐慌（§4.9 的定义，在 E_t 上计算） ---------------------------

    def market_metrics(self) -> dict[str, np.ndarray]:
        """市场情绪指标（与 DESIGN-SPEC §4.9 的定义一致，在 ``E_t`` 上计算）。

        返回 ``breadth``（C > MA50 的占比）、``ew_ret``（等权日收益，``math.fsum``）、
        ``down_share``（下跌占比）、``limdown``（收盘跌停占比）。
        """

        def build() -> np.ndarray:
            close = self.close
            eligible = self.eligible
            ma50 = self.ma(50)
            close_raw = self.close_raw
            pre_raw = np.asarray(self.panel.preclose_raw)
            lim = self.lim
            traded = self._field("traded", bool)
            T = int(close.shape[0])
            out = np.full((4, T), np.nan, dtype=np.float64)
            for t in range(T):
                idx = np.flatnonzero(eligible[t])
                n = int(idx.size)
                if n == 0:
                    continue
                out[0, t] = int(np.count_nonzero(close[t, idx] > ma50[t, idx])) / n
                out[2, t] = int(np.count_nonzero(close_raw[t, idx] < pre_raw[t, idx])) / n
                out[3, t] = int(np.count_nonzero(lim[t, idx] & np.uint8(LIM_LD))) / n
                if t >= 1:
                    ok = idx[traded[t - 1, idx] & (close[t - 1, idx] > 0)]
                    if ok.size:
                        out[1, t] = math.fsum(float(close[t, j]) / float(close[t - 1, j]) - 1.0 for j in ok) / n
            return out

        packed = self._const("market_metrics", build)
        return {
            "breadth": packed[0],
            "ew_ret": packed[1],
            "down_share": packed[2],
            "limdown": packed[3],
        }

    def market_panic(self, sp=None) -> np.ndarray:
        """每日是否满足 §4.9 的恐慌条件（``limdown ≥ 3%``，或 ``down_share ≥ 85%`` 且 ``ew_ret ≤ −3%``）。"""

        def build() -> np.ndarray:
            rule = self.sp if sp is None else sp
            m = self.market_metrics()
            limdown, down_share, ew_ret = m["limdown"], m["down_share"], m["ew_ret"]
            first = np.isfinite(limdown) & (limdown >= float(rule.PANIC_LIMDOWN))
            second = (
                np.isfinite(down_share)
                & np.isfinite(ew_ret)
                & (down_share >= float(rule.PANIC_DOWN_SHARE))
                & (ew_ret <= float(rule.PANIC_EW_RET))
            )
            return first | second

        return self._const("market_panic", build)


class FeatureStub:
    """非 VCP 策略的特征替身：只有日期、代码与共用指标缓存（不需要 VCP 的 T×N 特征）。"""

    def __init__(self, panel) -> None:
        self.dates = np.asarray(panel.dates)
        self.codes = np.asarray(panel.codes)
        self.shared_cache: dict[int, Shared] = {}

    def shared(self, panel, min_listed: int, sp=None) -> Shared:
        """取共用指标（与 ``get_shared`` 等价）。"""
        return get_shared(self, panel, min_listed, sp)


def get_shared(f, panel, min_listed: int, sp=None) -> Shared:
    """取 ``f`` 上按 ``min_listed`` 缓存的共用指标（同一策略 / 面板只算一次）。"""
    cache = getattr(f, "shared_cache", None)
    if cache is None:
        cache = {}
        try:
            setattr(f, "shared_cache", cache)
        except AttributeError:  # pragma: no cover - 不可变特征对象
            pass
    key = int(min_listed)
    if key not in cache:
        cache[key] = Shared(panel, key, sp)
    return cache[key]


def clear_shared(f) -> None:
    """释放 ``f`` 上的共用指标（多策略回测时每个策略算完就释放，控制内存峰值）。"""
    cache = getattr(f, "shared_cache", None)
    if isinstance(cache, dict):
        cache.clear()

