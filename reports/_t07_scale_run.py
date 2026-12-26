"""T07 真实规模冒烟：把真实全量库复制到临时目录，用合成快照（延续最后收盘价）跑一次 daily_update。

东财快照被本机 IP 限流，因此只把 ``fetch_snapshot_em`` 换成合成快照，其余（校验、缺口、除权、
写入、删除过期数据）全部走真实代码路径，用于验证真实规模下的内存与结果。
"""

from __future__ import annotations

import json
import logging
import pathlib
import shutil
import tempfile
import time

import numpy as np
import pandas as pd

import config
import data_manager as dm
from tests.helpers import rss_mb

logging.basicConfig(level=logging.INFO, filename="logs/t07_scale.log", filemode="w", encoding="utf-8",
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")

src = pathlib.Path("data")
root = pathlib.Path(tempfile.mkdtemp())
data_dir = root / "data"
data_dir.mkdir()
for name in ("daily.parquet", "g_base.parquet", "calendar.parquet", "meta.parquet", "state.json"):
    shutil.copy(src / name, data_dir / name)
config.PATHS = config.Paths.under(root)

today = 20261225
cal = dm.get_calendar(refresh=False)
prev = cal.prev_open(today)
last = dm.last_rows()
active = last.loc[last["date"] == prev]
rng = np.random.default_rng(7)
rows = []
for code, close_c, volume in zip(active["code"], active["close"], active["volume"]):
    price = close_c / 100.0
    new_close = round(price * (1.0 + float(rng.normal(0.0, 0.01))), 2)
    rows.append(
        {
            "code": int(code), "date": today, "name": "合成", "open": price,
            "high": round(max(price, new_close) * 1.005, 2), "low": round(min(price, new_close) * 0.995, 2),
            "close": new_close, "preclose": price, "volume": float(volume) * (1.0 + abs(float(rng.normal(0, 0.1)))),
            "amount": float(volume) * new_close, "is_st": 0,
        }
    )
snap = pd.DataFrame(rows)
dm.fetch_snapshot_em = lambda t: snap.copy()

started = time.time()
report = dm.daily_update(today)
peak_after_update = rss_mb()
result = {
    "active_codes": int(len(active)), "rows_added": report.rows_added, "n_stocks": report.n_stocks,
    "ex_events": len(report.ex_events), "resumed": len(report.resumed), "repaired": len(report.repaired),
    "pending_verify": len(dm.load_state()["pending_verify"]),
    "daily_rows": int(__import__("pyarrow.parquet", fromlist=["x"]).ParquetFile(config.PATHS.daily_file).metadata.num_rows),
    "daily_mb": round(config.PATHS.daily_file.stat().st_size / 1024 / 1024, 2),
    "rss_mb": round(peak_after_update, 1), "wall_seconds": round(time.time() - started, 1),
    "warnings": report.warnings[:5],
}
pathlib.Path("reports/T07_scale.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(result, ensure_ascii=False))
