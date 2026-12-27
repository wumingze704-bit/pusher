"""S2–S7 的合成面板夹具：每个策略 1 个正样本 + 3 个负样本（STRATEGIES §3.2）。

构造原则：目标股（第 0 列）走出策略要的形态，其余「市场股」用来控制 RS 百分位、
涨跌停家数、市场情绪等横截面条件。所有数值固定，不依赖随机数。
"""

from __future__ import annotations

import numpy as np

from tests.helpers import make_panel

VOLUME = 4.0e7  # 成交额 = 成交量 × 价格，远高于各策略的成交额门槛
SPREAD = 0.02  # 默认振幅 ±2% → ATR20 / C ≈ 4%（满足 elastic 的 ATRP ≥ 3%）


def _ohlc(close: np.ndarray, spread: float = SPREAD) -> tuple[np.ndarray, np.ndarray]:
    """由收盘价生成高开低（前收盘为开盘价的近似，日内振幅 ±spread）。"""
    prev = np.vstack([close[:1], close[:-1]])
    base = np.maximum(prev, close)
    low_base = np.minimum(prev, close)
    return base * (1.0 + spread), low_base * (1.0 - spread)


def _build(
    target: np.ndarray,
    *,
    helpers: list[np.ndarray] | None = None,
    n_days: int | None = None,
    spread: float = SPREAD,
    volume_target: np.ndarray | None = None,
    volume_other: float = VOLUME,
    lim_target: np.ndarray | None = None,
    lim_other: np.ndarray | None = None,
    helper_lim: dict[int, np.ndarray] | None = None,
    turn_target: np.ndarray | None = None,
    turn_other: float = 2.0,
    industry: list[int] | None = None,
):
    """目标股 + 若干市场股 = 面板（末尾自动补 ``TAIL`` 根，信号日不变）。"""
    del n_days
    target = _pad(target)
    columns = [np.asarray(target, dtype=np.float64)]
    for series in helpers or []:
        columns.append(_pad(np.asarray(series, dtype=np.float64)))
    close = np.column_stack(columns)
    n_codes = close.shape[1]
    high, low = _ohlc(close, spread)
    volume = np.full(close.shape, float(volume_other), dtype=np.float64)
    if volume_target is not None:
        volume[:, 0] = _pad(np.asarray(volume_target, dtype=np.float64))
    lim = np.zeros(close.shape, dtype=np.uint8)
    if lim_target is not None:
        lim[:, 0] = np.concatenate([np.asarray(lim_target, dtype=np.uint8), np.zeros(TAIL, dtype=np.uint8)])
    if lim_other is not None:
        lim[:, 1:] = np.asarray(lim_other)[:, None] if np.ndim(lim_other) == 1 else np.asarray(lim_other)
    for col, flags in (helper_lim or {}).items():
        lim[:, int(col)] = np.concatenate([np.asarray(flags, dtype=np.uint8), np.zeros(TAIL, dtype=np.uint8)])
    codes = [600000 + i for i in range(n_codes)]
    names = {code: f"股票{i:02d}" for i, code in enumerate(codes)}
    turn = None
    if turn_target is not None:
        turn = np.full(close.shape, float(turn_other), dtype=np.float64)
        turn[:, 0] = _pad(np.asarray(turn_target, dtype=np.float64))
    panel = make_panel(
        close, codes=codes, high=high, low=low, volume=volume, lim=lim, listed_days=400, dates=None,
        turn=turn, industry=industry,
    )
    return panel, names


def declining(n_days: int, start: float = 20.0, end: float = 12.0) -> np.ndarray:
    """缓慢下跌的市场股（让目标股的 RS 百分位靠前）。"""
    return np.linspace(start, end, n_days)


def flat(n_days: int, price: float = 10.0) -> np.ndarray:
    return np.full(n_days, float(price), dtype=np.float64)


TAIL = 6  # 信号日之后再补几根（用于未来数据投毒测试：D 日之后必须不影响 D 日）


def _pad(series) -> np.ndarray:
    """在序列末尾补 ``TAIL`` 根（取最后一天的收盘价），信号日 ``t`` 不变。"""
    arr = np.asarray(series, dtype=np.float64)
    return np.concatenate([arr, np.full(TAIL, arr[-1], dtype=np.float64)])


# ---------------------------------------------------------------------------
# S7 breakout20：20 日新高突破
# ---------------------------------------------------------------------------


def breakout20_panel(kind: str = "positive"):
    """``positive``：强势股突破 20 日新高；负样本：RS 低 / 远离 20 日新高 / 不满足 elastic。"""
    n = 270
    i = np.arange(n)
    target = 10.0 * np.exp(0.004 * i)
    helpers = [declining(n, 20.0, 12.0) for _ in range(6)]
    spread = SPREAD
    lim = np.zeros(n, dtype=np.uint8)
    lim[200] = 0b00100  # 一次涨停（近 120 日内）→ ZT120 ≥ 1
    if kind == "low_rs":
        target = np.full(n, 10.0)
        helpers = [10.0 * np.exp(0.005 * np.arange(n)) for _ in range(6)]
    elif kind == "far_from_high":
        target[-1] = target[-2] * 0.92  # 跌 8%：C < 0.95 × H20
    elif kind == "not_elastic":
        spread = 0.002
        lim = np.zeros(n, dtype=np.uint8)
    else:
        assert kind == "positive"
    return _build(target, helpers=helpers, spread=spread, lim_target=lim)


# ---------------------------------------------------------------------------
# S2 fb_relay：首板次日接力
# ---------------------------------------------------------------------------

FB_DAYS = 80
FB_T = FB_DAYS - 1
FB_HELPERS = 60


def fb_relay_panel(kind: str = "positive"):
    """``positive``：目标股放量首板 + 情绪达标；负样本：一字板 / 非首板 / 烂板。"""
    close = np.full((FB_DAYS, FB_HELPERS + 1), 10.0, dtype=np.float64)
    volume = np.full((FB_DAYS, FB_HELPERS + 1), 6.0e6, dtype=np.float64)
    lim = np.zeros((FB_DAYS, FB_HELPERS + 1), dtype=np.uint8)
    t = FB_T
    # 目标股（第 0 列）：t 日涨停（放量 3 倍、盘中最低只有涨停价的 95% 以上）
    # 说明：末尾会补 TAIL 根（价格持平、无涨跌停），信号日仍是 FB_T。
    close[t, 0] = 11.0
    volume[t, 0] = 3.0 * 6.0e6
    lim[t, 0] = 0b00100 | 0b10000
    # 市场股：45 只当天涨停，其中 5 只连续 3 天涨停（连板高度 ≥ 3）
    lim[t, 1:46] = 0b00100
    lim[t - 2 : t + 1, 1:6] = 0b00100
    if kind == "yizi":
        lim[t, 0] = 0b00001 | 0b00100 | 0b10000  # 一字涨停
    elif kind == "not_first_board":
        lim[t - 3, 0] = 0b00100  # 10 日内已有涨停 → 不是首板
    elif kind == "bad_board":
        close[t, 0] = 11.0
    else:
        assert kind == "positive"
    close = np.vstack([close, np.repeat(close[-1:], TAIL, axis=0)])
    volume = np.vstack([volume, np.full((TAIL, close.shape[1]), 6.0e6)])
    lim = np.vstack([lim, np.zeros((TAIL, close.shape[1]), dtype=np.uint8)])
    panel = make_panel(
        close, high=close * 1.0, low=close * 1.0, volume=volume, lim=lim, listed_days=400,
    )
    if kind == "bad_board":
        low = np.array(np.asarray(panel.low, dtype=np.float64), copy=True)
        low[t, 0] = 10.0  # 盘中最低 10.0 → L/C = 0.91 < 0.95（烂板）
        panel = make_panel(
            close, high=close * 1.0, low=low, volume=volume, lim=lim, listed_days=400,
        )
    names = {600000 + i: f"股票{i:02d}" for i in range(FB_HELPERS + 1)}
    return panel, names



# ---------------------------------------------------------------------------
# S4 momentum_pullback：强势回踩转强
# ---------------------------------------------------------------------------

MP_DAYS = 270
MP_T = MP_DAYS - 1


def momentum_pullback_panel(kind: str = "positive"):
    """``positive``：上升趋势后缩量回踩 MA10 再转强；负样本：RS 低 / 回调过深 / 没有缩量。"""
    n = MP_DAYS
    i = np.arange(n)
    close = 6.0 * np.exp(0.0045 * i)
    volume = np.full(n, VOLUME, dtype=np.float64)
    top = close[259]
    # 最后 10 天：先回踩约 4%（最低价更深）、再反弹到 MA10 上方
    pullback = top * np.array([0.995, 0.984, 0.974, 0.966, 0.961, 0.958, 0.961, 0.971, 0.979, 0.984])
    close[260:] = pullback[: n - 260]
    volume[-3:] = 0.35 * VOLUME  # 近 3 天缩量
    helpers = [np.linspace(30.0, 8.0, n) for _ in range(6)]
    if kind == "low_rs":
        helpers = [np.linspace(8.0, 30.0, n) for _ in range(6)]
    elif kind == "deep_pullback":
        close[260:] = top * np.array([0.95, 0.90, 0.86, 0.82, 0.80, 0.79, 0.80, 0.82, 0.84, 0.85])
        volume[-3:] = 0.35 * VOLUME
    elif kind == "no_volume_shrink":
        volume[-3:] = 2.0 * VOLUME
    else:
        assert kind == "positive"
    return _build(close, helpers=helpers, volume_target=volume)


# ---------------------------------------------------------------------------
# S5 box_breakout：箱体突破
# ---------------------------------------------------------------------------

BB_DAYS = 270
BB_T = BB_DAYS - 1


def box_breakout_panel(kind: str = "positive"):
    """``positive``：窄箱体 + 缩量 + 接近箱顶；负样本：箱体太宽 / 不在箱顶 / 没有缩量。"""
    n = BB_DAYS
    close = np.empty(n, dtype=np.float64)
    close[:200] = np.linspace(20.0, 10.0, 200)
    close[200:240] = np.linspace(10.0, 11.2, 40)
    # 箱体（最后 30 天）：10.7 – 11.2 之间来回，最后一天靠近箱顶
    pattern = np.array([10.7, 11.15, 10.85, 11.2, 10.75, 11.1, 10.9, 11.18, 10.8, 11.05])
    close[240:269] = np.resize(pattern, 29)
    close[269] = 11.25
    volume = np.full(n, VOLUME, dtype=np.float64)
    volume[265:] = 0.5 * VOLUME  # 箱体缩量
    spread = np.full(n, SPREAD, dtype=np.float64)
    spread[240:260] = 0.03  # 箱体前半段波动更大 → ATR10/ATR30 ≤ 0.85
    spread[260:] = 0.014
    lim = np.zeros(n, dtype=np.uint8)
    lim[250] = 0b00100  # 一次涨停 → ZT120 ≥ 1（elastic）
    helpers = [np.linspace(25.0, 14.0, n) for _ in range(6)]
    if kind == "wide_box":
        close[250:] = np.resize(
            np.array([10.4, 13.2, 10.5, 13.0, 10.4, 13.4, 10.6, 13.1, 10.5, 13.3]), 20
        )
        close[269] = 11.25
    elif kind == "not_near_top":
        close[269] = 10.7  # 收盘远离箱顶
    elif kind == "no_volume_shrink":
        volume[265:] = 1.5 * VOLUME
    else:
        assert kind == "positive"
    close_mat = np.column_stack([_pad(close)] + [_pad(np.asarray(h, dtype=np.float64)) for h in helpers])
    prev = np.vstack([close_mat[:1], close_mat[:-1]])
    base = np.maximum(prev, close_mat)
    low_base = np.minimum(prev, close_mat)
    sp = np.full(close_mat.shape, SPREAD)
    sp[:, 0] = _pad(spread)
    high = base * (1.0 + sp)
    low = low_base * (1.0 - sp)
    volume_mat = np.column_stack([_pad(volume)] + [np.full(close_mat.shape[0], VOLUME) for _ in helpers])
    lim_mat = np.zeros(close_mat.shape, dtype=np.uint8)
    lim_mat[:, 0] = np.concatenate([lim, np.zeros(TAIL, dtype=np.uint8)])
    codes = [600000 + idx for idx in range(close_mat.shape[1])]
    panel = make_panel(
        close_mat, codes=codes, high=high, low=low, volume=volume_mat, lim=lim_mat, listed_days=400
    )
    names = {code: f"股票{idx:02d}" for idx, code in enumerate(codes)}
    return panel, names



# ---------------------------------------------------------------------------
# S3 zt_pullback：涨停回调低吸（dip_below）
# ---------------------------------------------------------------------------

ZP_DAYS = 126
ZP_T = ZP_DAYS - 1
ZP_P = 110  # 拉升的最高点（在 [t−15, t−3] 内）


def zt_pullback_panel(kind: str = "positive"):
    """``positive``：两连板后缩量回调到 MA10 附近；负样本：涨停次数不足 / 回调太浅 / 缩量不够。"""
    n = ZP_DAYS
    close = np.full(n, 8.0, dtype=np.float64)
    ramp = np.linspace(8.0, 12.0, ZP_P - 105 + 1)
    close[105 : ZP_P + 1] = ramp
    pullback = np.array([11.4, 10.7, 10.2, 9.9, 9.6, 9.4, 9.2, 9.1, 9.2, 9.4, 9.6, 9.8, 10.0, 10.1, 10.14])
    close[ZP_P + 1 :] = pullback[: n - ZP_P - 1]
    volume = np.full(n, VOLUME, dtype=np.float64)
    volume[ZP_P - 2 : ZP_P + 1] = 2.0 * VOLUME
    volume[-3:] = 0.5 * VOLUME  # 缩量到 0.5 倍以下
    lim = np.zeros(n, dtype=np.uint8)
    lim[ZP_P] = 0b00100  # 第一板（拉升最高点）
    lim[ZP_P + 8] = 0b00100  # 第二板（仍在 [t−15, t−3] 内）
    if kind == "few_zt":
        lim[:] = 0  # 没有涨停 → 不满足「拉升」条件
    elif kind == "shallow_pullback":
        close[ZP_P + 1 :] = np.linspace(12.0, 11.9, n - ZP_P - 1)  # 几乎没回调
    elif kind == "no_volume_shrink":
        volume[-3:] = 2.0 * VOLUME
    else:
        assert kind == "positive"
    return _build(close, helpers=[declining(n, 20.0, 15.0)], volume_target=volume, lim_target=lim)


# ---------------------------------------------------------------------------
# S6 panic_rebound：恐慌超跌反弹（事件型）
# ---------------------------------------------------------------------------

PR_DAYS = 260
PR_T = PR_DAYS - 1


def panic_rebound_panel(kind: str = "positive"):
    """``positive``：恐慌日 + 前期强势股超跌 30%；负样本：没有恐慌 / 恐慌前不强 / 跌得不够。"""
    n = PR_DAYS
    i = np.arange(n)
    target = 5.0 * np.exp(0.0055 * i)
    helpers = [flat(n, 10.0) for _ in range(19)]
    target[251:255] = 20.0  # t−5 日为 20.0
    target[255] = 19.0
    target[256] = 18.0
    target[257] = 17.0
    target[258] = 16.0
    target[259] = 14.0  # C_t / C_{t−5} − 1 = −30%
    lim_other = np.zeros((n, 20), dtype=np.uint8)
    lim_other[PR_T, 1:3] = 0b01000  # 2 只跌停 → limdown = 2/20 = 10% ≥ 3%
    if kind == "no_panic":
        lim_other[:] = 0
    elif kind == "weak_before":
        target[:251] = 20.0  # 恐慌前没有强势（RS 百分位低）
        helpers = [5.0 * np.exp(0.0045 * i) for _ in range(19)]
    elif kind == "small_drop":
        target[251:255] = 20.0
        target[255:] = [19.8, 19.6, 19.4, 19.2, 19.0]  # 只跌 5%
    else:
        assert kind == "positive"
    close = np.column_stack([target] + [np.asarray(h, dtype=np.float64) for h in helpers])
    high, low = _ohlc(close, SPREAD)
    volume = np.full(close.shape, VOLUME, dtype=np.float64)
    lim = np.zeros(close.shape, dtype=np.uint8)
    lim[:, 1:] = lim_other[:, 1:]
    # 末尾补 TAIL 根（价格持平、无涨跌停），信号日仍是 PR_T
    close = np.vstack([close, np.repeat(close[-1:], TAIL, axis=0)])
    high = np.vstack([high, np.repeat(high[-1:], TAIL, axis=0)])
    low = np.vstack([low, np.repeat(low[-1:], TAIL, axis=0)])
    volume = np.vstack([volume, np.full((TAIL, close.shape[1]), VOLUME)])
    lim = np.vstack([lim, np.zeros((TAIL, close.shape[1]), dtype=np.uint8)])
    codes = [600000 + idx for idx in range(close.shape[1])]
    panel = make_panel(close, codes=codes, high=high, low=low, volume=volume, lim=lim, listed_days=400)
    names = {code: f"股票{idx:02d}" for idx, code in enumerate(codes)}
    return panel, names


# ---------------------------------------------------------------------------
# S8 oversold_bounce：上升趋势中的短期超跌反弹（2026-12-26 新增）
# ---------------------------------------------------------------------------

OB_DAYS = 270
OB_DROP = np.array([0.975, 0.948, 0.921, 0.894, 0.875])  # 5 日累计 −12.5%


def oversold_bounce_panel(kind: str = "positive"):
    """``positive``：上升趋势中 5 日急跌 12.5% + 缩量；负样本：无上升趋势 / 跌得不够 / 没有缩量。"""
    n = OB_DAYS
    i = np.arange(n)
    close = 8.0 * np.exp(0.003 * i)
    volume = np.full(n, VOLUME, dtype=np.float64)
    if kind == "positive":
        close[-5:] = close[-6] * OB_DROP
        volume[-1] = 0.5 * VOLUME
    elif kind == "no_uptrend":
        close = np.linspace(20.0, 13.0, n)
        close[-5:] = close[-6] * OB_DROP
        volume[-1] = 0.5 * VOLUME
    elif kind == "shallow_drop":
        close[-5:] = close[-6] * np.array([0.992, 0.985, 0.978, 0.970, 0.940])
        volume[-1] = 0.5 * VOLUME
    elif kind == "no_volume_shrink":
        close[-5:] = close[-6] * OB_DROP
        volume[-1] = 2.0 * VOLUME
    else:
        assert kind == "positive"
    helpers = [declining(n, 30.0, 8.0) for _ in range(4)]
    return _build(close, helpers=helpers, volume_target=volume)


# ---------------------------------------------------------------------------
# S9 industry_momentum：行业动量 + 个股回踩（T21：行业分类）
# ---------------------------------------------------------------------------

IM_DAYS = 300


def industry_momentum_panel(kind: str = "positive"):
    """行业 0 = 目标股 + 4 只同行业股，行业 1 = 5 只弱势股（共 10 只、2 个行业）。

    ``positive``：行业 0 强势，目标股强趋势后回踩 2.4%（未破 MA20）；
    负样本：``weak_industry``（行业 0 被同行业拖垮）/ ``wide_pullback``（回踩破 MA20）/ ``low_rs``（同行业涨得更猛，RS 低）。
    """
    n = IM_DAYS
    i = np.arange(n)
    base = 10.0 * np.exp(0.002 * i)  # 240 天 +62%
    # 最后 20 天加速上涨，再回踩 2.4%（仍在 MA20 之上、距 10 日高 ≥ 2%）
    base[-20:] = base[-21] * np.linspace(1.0, 1.16, 20)
    base[-4:] = base[-5] * np.array([0.997, 0.994, 0.988, 0.976])
    target = base.copy()
    steady = 10.0 * np.exp(0.002 * i)  # 同行业「温和上涨」的同一板块股
    strong = 10.0 * np.exp(0.006 * i)  # 同行业「涨得更猛」的股票
    weak = declining(n, 20.0, 12.0)  # 行业 1 的弱势股
    helpers: list[np.ndarray] = []
    if kind == "positive":
        helpers = [steady.copy() for _ in range(4)] + [weak.copy() for _ in range(5)]
    elif kind == "weak_industry":
        crash = 10.0 * np.exp(0.002 * i)
        crash[-20:] = crash[-21] * np.linspace(1.0, 0.80, 20)  # 同行业 20 天 −20%
        helpers = [crash.copy() for _ in range(4)] + [steady.copy() for _ in range(5)]
    elif kind == "wide_pullback":
        target = base.copy()
        target[-4:] = base[-5] * np.array([0.96, 0.93, 0.90, 0.88])  # 回踩 12% → 跌破 MA20
        helpers = [steady.copy() for _ in range(4)] + [weak.copy() for _ in range(5)]
    elif kind == "low_rs":
        helpers = [strong.copy() for _ in range(4)] + [weak.copy() for _ in range(5)]
    else:
        assert kind == "positive"
    industry = [0] * 5 + [1] * 5
    return _build(target, helpers=helpers, industry=industry)


# ---------------------------------------------------------------------------
# S10 low_turn_trend：低换手趋势（T21：换手率）
# ---------------------------------------------------------------------------

LTT_DAYS = 300


def low_turn_trend_panel(kind: str = "positive"):
    """``positive``：上升趋势 + 20 日涨幅 5% + 换手率降到 120 日均值的一半；
    负样本：``high_turn``（换手放大）/ ``no_trend``（没有上升趋势）/ ``low_ret20``（20 日涨幅不足）。
    """
    n = LTT_DAYS
    i = np.arange(n)
    close = 10.0 * np.exp(0.0025 * i)  # 20 日 +5.1%
    turn = np.full(n, 2.0, dtype=np.float64)
    if kind == "positive":
        turn[-1] = 1.0
    elif kind == "high_turn":
        turn[-1] = 3.0
    elif kind == "no_trend":
        close = np.linspace(20.0, 10.0, n)
        turn[-1] = 1.0
    elif kind == "low_ret20":
        close = 10.0 * np.exp(0.0025 * i)
        close[-25:] = close[-26]  # 近 25 天横盘 → 20 日涨幅 0
        turn[-1] = 1.0
    else:
        assert kind == "positive"
    return _build(close, helpers=[declining(n, 30.0, 12.0) for _ in range(3)], turn_target=turn)


def _t_of(panel) -> int:
    """信号日 = 面板长度 − 1 − TAIL（末尾补的 TAIL 根不影响信号日）。"""
    return int(len(panel.dates) - 1 - TAIL)


PANELS = {
    "breakout20": (breakout20_panel, _t_of),
    "box_breakout": (box_breakout_panel, _t_of),
    "momentum_pullback": (momentum_pullback_panel, _t_of),
    "fb_relay": (fb_relay_panel, _t_of),
    "zt_pullback": (zt_pullback_panel, _t_of),
    "panic_rebound": (panic_rebound_panel, _t_of),
    "oversold_bounce": (oversold_bounce_panel, _t_of),
    "industry_momentum": (industry_momentum_panel, _t_of),
    "low_turn_trend": (low_turn_trend_panel, _t_of),
}

