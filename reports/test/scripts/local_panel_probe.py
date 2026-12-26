"""本地（开发主机）面板加载探针：打印耗时、形状与进程峰值工作集（Windows）。"""
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


class _PMC(ctypes.Structure):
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


def peak_mb() -> float:
    counters = _PMC()
    counters.cb = ctypes.sizeof(_PMC)
    ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    )
    return round(counters.PeakWorkingSetSize / 1024.0 / 1024.0, 1)


import data_manager as dm  # noqa: E402

base = peak_mb()
t = time.perf_counter()
panel = dm.load_panel(int(sys.argv[1]) if len(sys.argv) > 1 else 400)
print("sec", round(time.perf_counter() - t, 2), panel.dates.size, panel.codes.size, "peak_mb", peak_mb(), "base_mb", base)

