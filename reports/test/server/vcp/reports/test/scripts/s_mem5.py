"""定位全量 load_panel 的内存峰值（T12-1 预算）。"""
from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

marks: list[tuple[str, float]] = []


def mark(name: str) -> None:
    marks.append((name, round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)))


mark("start")
path = Path(config.PATHS.daily_file)
data_dates = dm._history_dates(path)
mark("history_dates")
cal = dm._load_calendar()
dates = dm._panel_dates(data_dates, cal, None, None)
d0, d1 = int(dates[0]), int(dates[-1])
history = dm._stream_history(path, d0, d1)
mark("stream_history")
r_codes, r_dates, r_g = history["codes"], history["dates"], history["g"]
codes = np.unique(r_codes).astype(np.int32)
t_len, n_codes = dates.size, codes.size
ti = np.searchsorted(dates, r_dates).astype(np.int32)
cj = np.searchsorted(codes, r_codes).astype(np.int32)
mark("index_arrays")
arrays = dm._wide_arrays(t_len, n_codes)
mark("wide_arrays")
rows = dm._stream_fill(path, d0, d1, ti, cj, r_g, arrays)
mark("stream_fill")
del ti, cj
traded = arrays["traded"]
for name in dm._PANEL_FILL_COLUMNS:
    arrays[name] = dm._fill_forward(arrays[name], traded, copy=False)
mark("fill_forward")
first_dates = history["first_dates"]
del history, r_codes, r_dates, r_g
listed = dm._panel_listed_days(dates, codes, cal, dm._load_meta(), first_dates, data_dates)
mark("listed_days")
print("JSON_RESULT " + json.dumps({"marks": marks, "rows": rows, "T": t_len, "N": n_codes}))
