"""导出 load_panel 各数组的 sha256，用于验证内存优化前后逐位一致（T04-1 缺陷修复辅助）。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import data_manager as dm  # noqa: E402

CASES = [
    ("n400", 400, None),
    ("full", None, None),
    ("n250_end", 250, 20250630),
    ("n100", 100, None),
]
FIELDS = (
    "dates", "codes", "open", "high", "low", "close", "volume", "amount", "g",
    "close_raw", "preclose_raw", "lim", "traded", "is_st", "listed_days",
)

out: dict = {}
for name, n_bars, end_date in CASES:
    panel = dm.load_panel(n_bars=n_bars, end_date=end_date)
    entry = {}
    for field in FIELDS:
        arr = np.ascontiguousarray(getattr(panel, field))
        entry[field] = hashlib.sha256(arr.tobytes()).hexdigest()[:16]
    out[name] = entry
    del panel
path = Path(sys.argv[1])
path.write_text(json.dumps(out, indent=1), encoding="utf-8")
print("written", path)
