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


def truncate_panel(panel: dm.Panel, t: int) -> dm.Panel:
    """截断到前 ``t + 1`` 行（R6 截断不变性测试用）。"""
    if not 0 <= t < panel.dates.size:
        raise ValueError(f"t 超出范围：{t}")
    rows = slice(0, t + 1)
    fields = {name: np.ascontiguousarray(getattr(panel, name)[rows]) for name in _PANEL_FIELDS_2D}
    return dm.Panel(dates=np.ascontiguousarray(panel.dates[rows]), codes=np.ascontiguousarray(panel.codes), **fields)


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
    return dm.Panel(dates=np.array(panel.dates, copy=True), codes=np.array(panel.codes, copy=True), **fields)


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
