"""策略插件框架的公共部分（STRATEGIES §2、§4）。

内容：
- ``Strategy`` 协议、``Setup``、``ExitSpec``、``OrderPlan``、``Reject``；
- A 股规则工具（整数分运算、涨跌停价、最小价位取整）与费用函数；
- N1 滚动函数（逐偏移累加）；
- 共用的下单辅助函数：``position_size``、``clamp_stop``、``check_plan``、``make_order_plan``；
- 默认离场规格 ``default_exit``（由 ``BacktestParams`` 生成，等价于 VCP 的固定离场规则）。

约定：
- 本模块是**叶子模块**：只依赖 ``numpy`` / ``config``，不导入 ``vcp_engine``（避免循环导入）。
- ``vcp_engine`` 把这里的名字原样再导出，保持既有测试与调用方的接口不变。
- 所有价格换算到整数分后在整数域比较（N4），容差 ``TICK_EPS``。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import numpy as np

import config

# 入场类型（§2.3）
ENTRY_BREAK_ABOVE = "break_above"
ENTRY_DIP_BELOW = "dip_below"
ENTRY_TYPES: tuple[str, ...] = (ENTRY_BREAK_ABOVE, ENTRY_DIP_BELOW)

# 主板代码前缀（§3.1；与 data_manager.MAIN_BOARD_PREFIXES 一致）
MAIN_BOARD_PREFIXES: tuple[str, ...] = ("600", "601", "603", "605", "000", "001", "002", "003")


# ---------------------------------------------------------------------------
# §4.1 A 股规则工具（整数分运算）
# ---------------------------------------------------------------------------


def limit_up_cents(preclose_cents: int, pct: int = 10) -> int:
    """涨停价（分）：(preclose × (100 + pct) + 50) // 100，四舍五入（§4.1）。"""
    if int(pct) <= 0:
        raise ValueError(f"涨跌幅必须为正数：{pct}")
    return (int(preclose_cents) * (100 + int(pct)) + 50) // 100


def limit_down_cents(preclose_cents: int, pct: int = 10) -> int:
    """跌停价（分）：(preclose × (100 − pct) + 50) // 100，四舍五入（§4.1）。"""
    if not 0 < int(pct) < 100:
        raise ValueError(f"涨跌幅必须在 (0, 100) 内：{pct}")
    return (int(preclose_cents) * (100 - int(pct)) + 50) // 100


def _eps_cents() -> float:
    """TICK_EPS 换算成“分”（N4：容差 0.0005 元 = 0.05 分）。"""
    return float(config.RISK.TICK_EPS) * 100.0


def floor_tick(x: float) -> float:
    """向下取整到最小价位 0.01 元，``TICK_EPS`` 吸收 float32 存储误差（§4.1）。"""
    return math.floor(float(x) * 100.0 + _eps_cents()) / 100.0


def ceil_tick(x: float) -> float:
    """向上取整到最小价位 0.01 元，``TICK_EPS`` 吸收 float32 存储误差（§4.1）。"""
    return math.ceil(float(x) * 100.0 - _eps_cents()) / 100.0


def _cents(x: float) -> int:
    """价格（元）→ 整数分（N4：价格换算到分后在整数域比较）。"""
    return int(round(float(x) * 100.0))


def _rate_at(schedule: tuple[tuple[int, float], ...], date: int) -> float:
    """按生效日期在升序费率表里取费率（第一项生效日期为 0）。"""
    rate = 0.0
    for start, value in schedule:
        if int(date) >= int(start):
            rate = float(value)
        else:
            break
    return rate


def trade_cost(amount: float, side: str, date: int, bp: config.BacktestParams) -> float:
    """单边交易费用（§4.1）：佣金（含最低 5 元）+ 过户费 + 卖出印花税。"""
    value = float(amount)
    if value < 0:
        raise ValueError(f"成交额不能为负：{amount}")
    kind = str(side).lower()
    if kind not in ("buy", "sell"):
        raise ValueError(f"side 必须是 buy/sell：{side!r}")
    if value == 0:
        return 0.0
    commission = max(value * bp.COMMISSION, bp.MIN_COMMISSION)
    transfer = value * _rate_at(bp.transfer_fee_schedule, date)
    stamp = value * _rate_at(bp.stamp_duty_schedule, date) if kind == "sell" else 0.0
    return commission + transfer + stamp


def roundtrip_cost(buy_price: float, sell_price: float, shares: int, date: int, bp: config.BacktestParams) -> float:
    """买入 + 卖出（同一日期计费）的往返费用（§8）。"""
    qty = int(shares)
    if qty <= 0:
        return 0.0
    buy_amount = float(buy_price) * qty
    sell_amount = float(sell_price) * qty
    return trade_cost(buy_amount, "buy", date, bp) + trade_cost(sell_amount, "sell", date, bp)


# ---------------------------------------------------------------------------
# N1 滚动函数：逐偏移累加（与加载长度、股票数无关的逐位一致结果）
# ---------------------------------------------------------------------------


def _check_window(arr: np.ndarray, w: int) -> None:
    """校验滚动窗口与数组形状。"""
    if not isinstance(w, (int, np.integer)) or int(w) < 1:
        raise ValueError(f"滚动窗口必须是正整数：{w!r}")
    if arr.ndim not in (1, 2):
        raise ValueError(f"只支持 1D/2D 数组：ndim={arr.ndim}")


def rolling_sum(x: np.ndarray, w: int) -> np.ndarray:
    """滚动求和（N1）：前 w−1 行为 NaN，其余为 float64 逐偏移累加的结果。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]  # 视图：前 n−1 行保持 NaN
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        np.add(acc, arr[n - 1 - k : T - k], out=acc, casting="unsafe")
    return out


def rolling_max(x: np.ndarray, w: int) -> np.ndarray:
    """滚动最大值（N1）：用 ``np.maximum`` 逐偏移合并；窗口内出现 NaN 则结果为 NaN。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        np.maximum(acc, arr[n - 1 - k : T - k], out=acc, casting="unsafe")
    return out


def rolling_min(x: np.ndarray, w: int) -> np.ndarray:
    """滚动最小值（N1）：用 ``np.minimum`` 逐偏移合并；窗口内出现 NaN 则为 NaN。"""
    arr = np.asarray(x)
    _check_window(arr, w)
    n = int(w)
    T = arr.shape[0]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if T < n:
        return out
    acc = out[n - 1 :]
    acc[...] = arr[n - 1 :]
    for k in range(1, n):
        np.minimum(acc, arr[n - 1 - k : T - k], out=acc, casting="unsafe")
    return out


_FEATURE_CHUNK_ELEMS: int = 250_000  # 特征计算按列分块的元素上限（float64 约 2MB/块）


def _col_chunks(rows: int, cols: int):
    """按列分块（每块元素数 ≤ ``_FEATURE_CHUNK_ELEMS``）；逐元素计算顺序不变。"""
    step = max(1, int(_FEATURE_CHUNK_ELEMS // max(int(rows), 1)))
    for c0 in range(0, int(cols), step):
        yield c0, min(int(cols), c0 + step)


def _is_main_board_code(code: int) -> bool:
    """主板代码判断（§3.1）。"""
    return f"{int(code):06d}"[:3] in MAIN_BOARD_PREFIXES


# ---------------------------------------------------------------------------
# 离场规格、形态与策略协议
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExitSpec:
    """离场规格（§2.4）：策略可选的离场规则，``None`` 表示不启用。

    初始止损、T+1、一字跌停顺延、收盘破位、被 ST、停牌持有、数据结束强制平仓
    对所有策略都生效，不在这里配置。
    """

    breakeven_r: float | None = None  # 收盘浮盈达到该 R 后，次日起止损上移到保本价（含费）
    trail_ma: int | None = None  # 收盘跌破该均线 → 次日开盘卖出
    tight_ma: int | None = None  # 浮盈曾达到 tighten_gain 后改用的均线
    tighten_gain: float | None = None
    take_profit_pct: float | None = None  # 止盈价 = 入场价 × (1 + take_profit_pct)
    time_stop_days: int | None = None  # 持有满 N 个交易日仍未离场 → 第 N+1 天开盘卖出
    hold_while_limit_up: bool = False  # 到期当天收盘涨停时，时间止损顺延 1 天
    donchian_exit: int | None = None  # 收盘价 < 近 N 日最低价（不含当天）→ 次日开盘卖出

    def with_take_profit_pct(self, pct: float | None) -> "ExitSpec":
        """返回替换了 ``take_profit_pct`` 的副本。"""
        return ExitSpec(
            breakeven_r=self.breakeven_r,
            trail_ma=self.trail_ma,
            tight_ma=self.tight_ma,
            tighten_gain=self.tighten_gain,
            take_profit_pct=pct,
            time_stop_days=self.time_stop_days,
            hold_while_limit_up=self.hold_while_limit_up,
            donchian_exit=self.donchian_exit,
        )


def default_exit(bp: config.BacktestParams) -> ExitSpec:
    """VCP 的默认离场规格：参数来自 ``BacktestParams``（与 T12 的行为完全一致）。"""
    return ExitSpec(
        breakeven_r=float(bp.BREAKEVEN_R),
        trail_ma=int(bp.TRAIL_MA),
        tight_ma=int(bp.TIGHT_MA),
        tighten_gain=float(bp.TIGHTEN_GAIN),
    )


DEFAULT_EXIT = ExitSpec(breakeven_r=1.5, trail_ma=20, tight_ma=10, tighten_gain=0.20)


@dataclass
class Setup:
    """策略识别出的形态（§2.2）：``kind`` 是策略名，``metrics`` 供推送展示。

    ``pattern`` 保存策略自己的结构（VCP 为 ``VcpPattern``，其他策略为字典）；
    ``values`` 放 ``plan`` 需要的数值（信号日尺度价格、ATR 等）。
    """

    kind: str
    metrics: dict = field(default_factory=dict)
    pattern: Any = None
    values: dict = field(default_factory=dict)


@runtime_checkable
class Strategy(Protocol):
    """策略插件协议（§2.2）。"""

    name: str
    label: str
    window: int
    warmup: int
    min_listed: int
    params: Any
    key_params: tuple[str, ...]
    regime_exempt: frozenset

    def prefilter(self, f, panel) -> np.ndarray: ...  # T×N bool，向量化、只用过去

    def detect(self, panel, f, j: int, t: int) -> Setup | None: ...  # 固定窗口上的纯函数

    def plan(self, setup: Setup, panel, f, j: int, t: int, rp, bp, capital: float, mult: float): ...

    def score(self, setup: Setup, f, j: int, t: int) -> float: ...



# ---------------------------------------------------------------------------
# §4.5 条件单参数与参考股数
# ---------------------------------------------------------------------------


@dataclass
class OrderPlan:
    """条件单参数（价格单位：元；比例字段为小数，0.054 表示 5.4%）。

    ``ref_loss`` / ``one_lot_risk`` 都是止损亏损（含往返费用）。新字段（§2.2）：
    ``strategy`` 策略名、``entry_type`` 入场类型、``take_profit`` 止盈价（0 表示没有）、
    ``exit`` 离场规格（None 表示 VCP 默认规格）。
    """

    trigger: float
    buy_limit: float
    stop: float
    stop_pct: float
    ref_shares: int
    ref_loss: float
    est_roundtrip_fee: float
    fee_pct: float
    one_lot_cost: float
    one_lot_risk: float
    one_lot_risk_pct: float
    limit_up_next: float
    notes: list[str] = field(default_factory=list)
    strategy: str = "vcp"
    entry_type: str = ENTRY_BREAK_ABOVE
    take_profit: float = 0.0
    exit: ExitSpec | None = None


@dataclass
class Reject:
    """被拒绝的信号（§4.5、§4.8）：``reason`` 为原因；``scan`` 中附带 code / name / rs_pct。"""

    reason: str
    code: int = 0
    name: str = ""
    rs_pct: float = float("nan")


def _stop_loss(buy_limit: float, stop: float, shares: int, date: int, bp: config.BacktestParams) -> float:
    """``shares`` 股的止损亏损（含往返费用，§4.5 的 loss(n)）；``shares ≤ 0`` 时为 0。"""
    qty = int(shares)
    if qty <= 0:
        return 0.0
    return qty * (float(buy_limit) - float(stop)) + roundtrip_cost(buy_limit, stop, qty, date, bp)


def position_size(
    buy_limit: float,
    stop: float,
    equity: float,
    cash: float,
    mult: float,
    rp: config.RiskParams,
    bp: config.BacktestParams,
    date: int,
) -> int:
    """参考股数（§4.5；实盘与回测共用），返回 100 的整数倍，可能为 0。

    - 风险预算 = ``equity × RISK_PCT × mult``，按止损亏损（含往返费用）向下取整到 100 股；
    - 不足 1 手但 1 手止损亏损 ≤ ``equity × ONE_LOT_RISK_CAP × mult`` 时给 1 手；
    - 单只仓位不超过 ``MAX_POSITION_PCT``；现金按实际买入费用（含最低佣金）检查。
    """
    limit = float(buy_limit)
    stop_p = float(stop)
    per_share = limit - stop_p
    if per_share <= 0.0 or float(equity) <= 0.0 or float(mult) <= 0.0:
        return 0
    budget = float(equity) * float(rp.RISK_PCT) * float(mult)
    shares = int(math.floor(budget / per_share / 100.0)) * 100
    while shares > 0 and _stop_loss(limit, stop_p, shares, date, bp) > budget:
        shares -= 100
    cap = float(equity) * float(rp.ONE_LOT_RISK_CAP) * float(mult)
    if shares == 0 and _stop_loss(limit, stop_p, 100, date, bp) <= cap:
        shares = 100
    max_by_pct = int(math.floor(float(equity) * float(rp.MAX_POSITION_PCT) / limit / 100.0)) * 100
    shares = min(shares, max_by_pct)
    while shares > 0 and shares * limit + trade_cost(shares * limit, "buy", date, bp) > float(cash):
        shares -= 100
    return max(shares, 0)


def clamp_stop(stop: float, buy_limit: float, rp: config.RiskParams) -> float:
    """把止损价夹在 4%–8%（§2.2）：至少 ``MIN_STOP_PCT``、最多 ``MAX_STOP_PCT``（相对买入限价）。"""
    floor_stop = min(float(stop), floor_tick(float(buy_limit) * (1.0 - float(rp.MIN_STOP_PCT))))
    return max(floor_stop, ceil_tick(float(buy_limit) * (1.0 - float(rp.MAX_STOP_PCT))))



def check_plan(
    stop: float,
    trigger: float,
    buy_limit: float,
    up_next: float,
    down_next: float,
    entry_type: str = ENTRY_BREAK_ABOVE,
    shares: int | None = None,
) -> None:
    """条件单不变量检查（§2.2），不满足时抛 ``AssertionError``。

    - 突破买入：``stop < trigger ≤ buy_limit ≤ 次日涨停价``，且 ``stop > 次日跌停价``；
    - 回调低吸：``stop < trigger ≤ buy_limit``（同样要求 ``stop > 次日跌停价``）；
    - 价格都是 0.01 元的整数倍；股数（如给出）是 100 的倍数。
    """
    kind = str(entry_type)
    if kind not in ENTRY_TYPES:
        raise AssertionError(f"未知的入场类型：{entry_type!r}")
    stop_c, trig_c, buy_c = _cents(stop), _cents(trigger), _cents(buy_limit)
    up_c, down_c = _cents(up_next), _cents(down_next)
    for name, price, cents_value in (("stop", stop, stop_c), ("trigger", trigger, trig_c), ("buy_limit", buy_limit, buy_c)):
        if abs(float(price) * 100.0 - cents_value) > 1e-6:
            raise AssertionError(f"{name}={price} 不是 0.01 元的整数倍")
    if not stop_c < trig_c <= buy_c:
        raise AssertionError(f"价格不满足 stop < trigger ≤ buy_limit：stop={stop_c} trigger={trig_c} buy={buy_c}")
    if kind == ENTRY_BREAK_ABOVE and buy_c > up_c:
        raise AssertionError(f"限价 {buy_limit} 高于次日涨停价 {up_next}")
    if kind == ENTRY_BREAK_ABOVE and stop_c <= down_c:
        raise AssertionError(f"止损 {stop} 不高于次日跌停价 {down_next}")
    if shares is not None and (int(shares) < 0 or int(shares) % 100 != 0):
        raise AssertionError(f"股数不是 100 的倍数：{shares}")


def next_day_limits(close_raw_cents: int, rp: config.RiskParams) -> tuple[float, float]:
    """t 日不复权收盘价（分）→ (次日涨停价, 次日跌停价)（元）。"""
    pct = int(rp.LIMIT_PCT)
    return (
        limit_up_cents(int(close_raw_cents), pct) / 100.0,
        limit_down_cents(int(close_raw_cents), pct) / 100.0,
    )


def make_order_plan(
    trigger: float,
    buy_limit: float,
    stop: float,
    close_raw_cents: int,
    rp: config.RiskParams,
    bp: config.BacktestParams,
    date: int,
    capital: float,
    mult: float,
    *,
    strategy: str,
    entry_type: str = ENTRY_BREAK_ABOVE,
    take_profit: float = 0.0,
    exit: ExitSpec | None = None,
    notes: tuple[str, ...] | list[str] = (),
) -> OrderPlan | Reject:
    """共用的下单辅助函数（§2.2）：校验不变量、算参考股数 / 费用 / 1 手风险，返回 ``OrderPlan``。"""
    up_next, down_next = next_day_limits(int(close_raw_cents), rp)
    trigger_f, buy_f, stop_f = round(float(trigger), 2), round(float(buy_limit), 2), round(float(stop), 2)
    check_plan(stop_f, trigger_f, buy_f, up_next, down_next, entry_type)
    if rp.EXCLUDE_UNAFFORDABLE and 100.0 * buy_f > float(capital):
        return Reject("1 手金额超过本金")
    shares = position_size(buy_f, stop_f, equity=capital, cash=capital, mult=mult, rp=rp, bp=bp, date=int(date))
    lot_qty = 100 if shares <= 0 else int(shares)
    fee = roundtrip_cost(buy_f, buy_f, lot_qty, date, bp)
    fee_base = buy_f * lot_qty
    one_lot_risk = _stop_loss(buy_f, stop_f, 100, date, bp)
    tp = round(float(take_profit), 2) if float(take_profit) > 0.0 else 0.0
    return OrderPlan(
        trigger=trigger_f,
        buy_limit=buy_f,
        stop=stop_f,
        stop_pct=(buy_f - stop_f) / buy_f,
        ref_shares=int(shares),
        ref_loss=_stop_loss(buy_f, stop_f, shares, date, bp),
        est_roundtrip_fee=fee,
        fee_pct=(fee / fee_base) if fee_base > 0 else 0.0,
        one_lot_cost=100.0 * buy_f,
        one_lot_risk=one_lot_risk,
        one_lot_risk_pct=(one_lot_risk / float(capital)) if float(capital) > 0 else 0.0,
        limit_up_next=up_next,
        notes=[str(item) for item in notes],
        strategy=str(strategy),
        entry_type=str(entry_type),
        take_profit=tp,
        exit=exit,
    )

