"""T09–T14 共用的测试工具：由简单价格序列构造 Panel，以及截断/投毒版本。

这些工具不联网、不做 I/O，只负责生成确定性的合成面板（随机数一律用固定种子）。
"""

from __future__ import annotations

import sys
from datetime import date, timedelta

import numpy as np

import data_manager as dm

_PANEL_FIELDS_2D: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "g",
    "close_raw",
    "preclose_raw",
    "lim",
    "traded",
    "is_st",
    "listed_days",
)


def synth_dates(n_days: int, start: date = date(2024, 1, 2)) -> np.ndarray:
    """生成 n_days 个连续交易日（跳过周末），int32 yyyymmdd。"""
    out: list[int] = []
    current = start
    while len(out) < n_days:
        if current.weekday() < 5:
            out.append(int(current.strftime("%Y%m%d")))
        current += timedelta(days=1)
    return np.asarray(out, dtype=np.int32)


def _resolve(value, shape, default, dtype, name: str) -> np.ndarray:
    """把可选输入展开成指定形状/类型的连续数组。"""
    arr = np.asarray(default if value is None else value)
    if arr.ndim == 0:
        arr = np.broadcast_to(arr, shape)
    elif arr.ndim == 1 and shape[1] == 1:
        arr = arr[:, None]
    elif arr.ndim == 2 and arr.shape[1] == 1 and shape[1] > 1:
        arr = np.broadcast_to(arr, shape)
    if arr.shape != shape:
        raise ValueError(f"{name} 形状应为 {shape}，实际 {arr.shape}")
    return np.ascontiguousarray(arr, dtype=dtype)


def make_panel(
    close,
    *,
    codes=None,
    dates=None,
    open=None,
    high=None,
    low=None,
    volume=None,
    amount=None,
    g=None,
    close_raw=None,
    preclose_raw=None,
    lim=None,
    traded=None,
    is_st=None,
    listed_days=None,
    turn=None,
    industry=None,
) -> dm.Panel:
    """由简单价格序列（元）构造 ``data_manager.Panel``。

    ``close`` 可以是 (T,) 单只股票或 (T, N) 多只股票；其余字段缺省时按以下规则推导：
    open = 前一日 close（首行等于首日 close）、high/low = max/min(open, close) 上下 0.5%、
    volume = 1e6、amount = volume × close、g = 1、close_raw = round(close × 100)、
    preclose_raw = 前一日 close_raw、lim = 0、traded = True、is_st = False、
    listed_days = 0,1,2,…,T−1（按行递增）。``codes`` 缺省为 600000 起的 N 只主板代码。
    """
    price = np.asarray(close, dtype=np.float64)
    if price.ndim == 1:
        price = price[:, None]
    if price.ndim != 2:
        raise ValueError(f"close 必须是 1D 或 2D，实际 ndim={price.ndim}")
    n_days, n_codes = price.shape
    shape = (n_days, n_codes)

    close32 = np.ascontiguousarray(price, dtype=np.float32)
    prev_close = np.vstack([close32[:1], close32[:-1]]) if n_days else close32
    open32 = _resolve(open, shape, prev_close, np.float32, "open")
    high32 = _resolve(high, shape, np.maximum(open32, close32) * np.float32(1.005), np.float32, "high")
    low32 = _resolve(low, shape, np.minimum(open32, close32) * np.float32(0.995), np.float32, "low")
    volume32 = _resolve(volume, shape, 1e6, np.float32, "volume")
    amount32 = _resolve(amount, shape, volume32 * close32, np.float32, "amount")
    g64 = _resolve(g, shape, 1.0, np.float64, "g")
    raw_cents = _resolve(close_raw, shape, np.rint(price * 100.0), np.int32, "close_raw")
    if n_days:
        prev_cents = np.vstack([raw_cents[:1], raw_cents[:-1]])
    else:
        prev_cents = raw_cents
    pre_cents = _resolve(preclose_raw, shape, prev_cents, np.int32, "preclose_raw")
    lim8 = _resolve(lim, shape, 0, np.uint8, "lim")
    traded_b = _resolve(traded, shape, True, bool, "traded")
    st_b = _resolve(is_st, shape, False, bool, "is_st")
    listed_default = np.minimum(np.arange(n_days, dtype=np.int32), np.iinfo(np.int16).max)[:, None]
    listed16 = _resolve(listed_days, shape, listed_default, np.int16, "listed_days")

    code_arr = np.asarray(600000 + np.arange(n_codes) if codes is None else codes, dtype=np.int32)
    if code_arr.shape != (n_codes,):
        raise ValueError(f"codes 长度应为 {n_codes}，实际 {code_arr.shape}")
    date_arr = synth_dates(n_days) if dates is None else np.asarray(dates, dtype=np.int32)
    if date_arr.shape != (n_days,):
        raise ValueError(f"dates 长度应为 {n_days}，实际 {date_arr.shape}")

    turn32 = None if turn is None else _resolve(turn, shape, np.nan, np.float32, "turn")
    industry16 = None if industry is None else np.asarray(industry, dtype=np.int16)
    if industry16 is not None and industry16.shape != (n_codes,):
        raise ValueError(f"industry 长度应为 {n_codes}，实际 {industry16.shape}")
    return dm.Panel(
        dates=np.ascontiguousarray(date_arr),
        codes=np.ascontiguousarray(code_arr),
        open=open32,
        high=high32,
        low=low32,
        close=close32,
        volume=volume32,
        amount=amount32,
        g=g64,
        close_raw=raw_cents,
        preclose_raw=pre_cents,
        lim=lim8,
        traded=traded_b,
        is_st=st_b,
        listed_days=listed16,
        turn=turn32,
        industry=industry16,
    )


def random_walk_panel(
    n_codes: int = 40,
    n_days: int = 320,
    seed: int = 7,
    drift: float = 0.0008,
    vol: float = 0.02,
    price_range: tuple[float, float] = (6.0, 30.0),
) -> dm.Panel:
    """几何随机游走的合成面板（固定种子）：含成交量/成交额，可跑完整特征与预筛。"""
    rng = np.random.default_rng(seed)
    steps = rng.normal(drift, vol, size=(n_days, n_codes))
    start = rng.uniform(price_range[0], price_range[1], size=(1, n_codes))
    close = start * np.exp(np.cumsum(steps, axis=0))
    volume = rng.lognormal(15.0, 0.4, size=(n_days, n_codes))
    codes = (600000 + np.arange(n_codes)).astype(np.int32)
    return make_panel(close, codes=codes, volume=volume)


# ---------------------------------------------------------------------------
# T12–T14 共用：错开日期的 VCP 形态面板（可以产生多笔可成交的信号）
# ---------------------------------------------------------------------------

_VCP_PREFIX_LEN = 190
_VCP_LEGS: tuple[tuple[int, int, float, float], ...] = (
    (0, 40, 8.0, 20.00),
    (40, 55, 20.00, 15.00),
    (55, 70, 15.00, 19.50),
    (70, 85, 19.50, 17.16),
    (85, 100, 17.16, 19.05),
    (100, 115, 19.05, 19.05 * 0.95),
    (115, 130, 19.05 * 0.95, 18.85),
    (130, 149, 18.85, 18.75),
)


def vcp_block(prefix_start: float = 4.0) -> np.ndarray:
    """340 根：190 根上升前缀（``prefix_start`` → 8.0）+ 150 根 VCP 窗口（25% → 12% → 5%）。"""
    window = np.empty(150, dtype=np.float64)
    for start, end, p0, p1 in _VCP_LEGS:
        window[start : end + 1] = np.linspace(p0, p1, end - start + 1)
    return np.concatenate([np.linspace(prefix_start, 8.0, _VCP_PREFIX_LEN), window])


def staggered_vcp_panel(
    n_vcp: int = 4,
    n_dummy: int = 4,
    spacing: int = 150,
    tail: int = 60,
    breakout: float = 1.32,
    listed_days: int = 300,
    n_pool: int = 2,
):
    """``n_vcp`` 只 VCP 形态股（各自的形态结束点错开 ``spacing`` 根）+ ``n_dummy`` 只下跌股
    + ``n_pool`` 只稳定上涨股（通过趋势 / 流动性 / 干净，但没有 VCP 形态，供随机入场对照取样）。

    形态结束后的走势：先跳空放量突破（触发条件单），再涨到 ``breakout`` 倍枢轴后回落（由移动止盈 /
    止损离场），因此回测能看到多笔成交、离场与费用。返回 ``(panel, names)``。
    """
    block_len = _VCP_PREFIX_LEN + 150
    base_end = block_len - 1
    length = base_end + max(n_vcp - 1, 0) * spacing + tail + 1
    columns, volumes, spreads = [], [], []
    for k in range(n_vcp):
        end = base_end + k * spacing
        start_price = 4.0 - 0.05 * k
        series = np.empty(length, dtype=np.float64)
        head = end - block_len + 1
        if head > 0:
            # 形态之前先下跌（相对强度低），避免自己的形态还没形成时就被其它股票抢走 RS 排名
            series[:head] = np.linspace(start_price * 1.6, start_price, head)
        block = vcp_block(start_price)
        series[head : end + 1] = block
        rise = block[-1] * breakout
        n_rise = min(20, max(tail - 5, 2))
        series[end + 1] = block[-1] * 1.04  # 跳空突破 → 触发条件单
        series[end + 2 : end + 1 + n_rise] = np.linspace(block[-1] * 1.04, rise, n_rise - 1)
        remain = length - (end + 1 + n_rise)
        if remain > 0:
            series[end + 1 + n_rise :] = np.linspace(rise, rise * 0.78, remain)
        vol = np.full(length, 4e6)
        vol[end - 49 : end - 33] = 3e6  # 最后一次收缩区间缩量
        vol[end - 4 : end + 1] = 2.2e6
        vol[end + 1] = 8e6  # 突破日放量
        spread = np.full(length, 0.005)
        spread[end - 9 : end + 1] = 0.0005
        columns.append(series)
        volumes.append(vol)
        spreads.append(spread)
    for i in range(n_pool):
        # 稳定上涨的股票：通过趋势 / 流动性 / 干净，但没有 VCP 形态（随机入场对照的取样池）
        columns.append((5.0 + 0.5 * i) * np.exp(0.003 * np.arange(length)))
        volumes.append(np.full(length, 4e6))
        spreads.append(np.full(length, 0.005))
    for i in range(n_dummy):
        columns.append(np.linspace(10.0, 9.4 - 0.1 * i, length))
        volumes.append(np.full(length, 4e6))
        spreads.append(np.full(length, 0.005))
    close = np.column_stack(columns)
    volume = np.column_stack(volumes)
    spread = np.column_stack(spreads)
    prev = np.vstack([close[:1], close[:-1]])
    high = np.maximum(prev, close) * (1.0 + spread)
    low = np.minimum(prev, close) * (1.0 - spread)
    codes = [600000 + i for i in range(close.shape[1])]
    names = {code: f"股票{i:02d}" for i, code in enumerate(codes)}
    panel = make_panel(close, codes=codes, volume=volume, high=high, low=low, listed_days=listed_days)
    return panel, names


def truncate_panel(panel: dm.Panel, t: int) -> dm.Panel:
    """截断到前 ``t + 1`` 行（R6 截断不变性测试用）；T21 的 turn / industry 一并保留。"""
    if not 0 <= t < panel.dates.size:
        raise ValueError(f"t 超出范围：{t}")
    rows = slice(0, t + 1)
    fields = {name: np.ascontiguousarray(getattr(panel, name)[rows]) for name in _PANEL_FIELDS_2D}
    turn = getattr(panel, "turn", None)
    return dm.Panel(
        dates=np.ascontiguousarray(panel.dates[rows]), codes=np.ascontiguousarray(panel.codes), **fields,
        turn=None if turn is None else np.ascontiguousarray(turn[rows]),
        industry=None if getattr(panel, "industry", None) is None else np.array(panel.industry, copy=True),
    )


def poison_panel(panel: dm.Panel, d: int, seed: int = 1234) -> dm.Panel:
    """把 D 日之后的数据替换为随机值（R9 未来数据投毒测试）。

    D 日及之前的全部字段与原面板逐位相同；D 日之后为随机但数值合法的价格/成交量。
    """
    fields = {name: np.array(getattr(panel, name), copy=True) for name in _PANEL_FIELDS_2D}
    n_days, n_codes = panel.close.shape
    if d + 1 < n_days:
        rng = np.random.default_rng(seed)
        rows = slice(d + 1, n_days)
        shape = (n_days - d - 1, n_codes)
        close_new = rng.uniform(2.0, 60.0, size=shape)
        open_new = close_new * rng.uniform(0.95, 1.05, size=shape)
        high_new = np.maximum(open_new, close_new) * rng.uniform(1.0, 1.03, size=shape)
        low_new = np.minimum(open_new, close_new) * rng.uniform(0.97, 1.0, size=shape)
        volume_new = rng.lognormal(15.0, 0.5, size=shape)
        fields["close"][rows] = close_new
        fields["open"][rows] = open_new
        fields["high"][rows] = high_new
        fields["low"][rows] = low_new
        fields["volume"][rows] = volume_new
        fields["amount"][rows] = volume_new * close_new
        fields["g"][rows] = rng.uniform(0.5, 3.0, size=shape)
        fields["close_raw"][rows] = np.rint(close_new * 100.0).astype(np.int32)
        fields["preclose_raw"][rows] = np.rint(open_new * 100.0).astype(np.int32)
        fields["lim"][rows] = rng.integers(0, 32, size=shape, dtype=np.uint8)
        fields["traded"][rows] = rng.random(shape) < 0.8
        fields["is_st"][rows] = rng.random(shape) < 0.2
        fields["listed_days"][rows] = rng.integers(0, 4000, size=shape).astype(np.int16)
    turn = getattr(panel, "turn", None)
    if turn is not None:
        turn_new = np.array(turn, copy=True)
        if d + 1 < n_days:
            turn_new[d + 1 :] = rng.uniform(0.1, 20.0, size=(n_days - d - 1, n_codes)).astype(np.float32)
    industry = getattr(panel, "industry", None)
    return dm.Panel(
        dates=np.array(panel.dates, copy=True), codes=np.array(panel.codes, copy=True), **fields,
        turn=None if turn is None else turn_new,
        industry=None if industry is None else np.array(industry, copy=True),
    )


def rss_mb() -> float:
    """当前进程常驻内存（MB）：Linux 读 /proc/self/statm，Windows 用 psapi，其他退回 ru_maxrss。"""
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/statm", encoding="utf-8") as handle:
                pages = int(handle.read().split()[1])
            return pages * 4096 / (1024.0 * 1024.0)
        except OSError:
            pass
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo 失败")
        return counters.WorkingSetSize / (1024.0 * 1024.0)
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
