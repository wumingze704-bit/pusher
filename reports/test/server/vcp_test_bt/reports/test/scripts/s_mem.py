"""测量导入基线、日历查询范围与 load_panel 的增量内存（T04-1 / T02-1 辅助）。"""
from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pyarrow as pa  # noqa: E402

base = rss_mb()

import config  # noqa: E402
import data_manager as dm  # noqa: E402

after_import = rss_mb()
out = {"base_after_libs_mb": base, "after_import_mb": after_import}
task = sys.argv[1] if len(sys.argv) > 1 else "panel"

if task == "calendar":
    with dm.bs_session():
        frame = dm.bs_query("query_trade_dates", start_date="20261201", end_date="20270228")
    dates = frame["calendar_date"].tolist()
    out["requested_end"] = "20270228"
    out["returned_min"] = min(dates)
    out["returned_max"] = max(dates)
    out["n_rows"] = len(dates)
    out["open_after_20261231"] = [
        d for d, f in zip(frame["calendar_date"], frame["is_trading_day"]) if str(d) > "2026-12-31"
    ][:5]
elif task == "panel":
    p = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
    out["n400_rss_mb"] = rss_mb()
    out["n400_delta_mb"] = round(rss_mb() - after_import, 1)
out["rss_mb"] = rss_mb()
print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
