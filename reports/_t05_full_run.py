"""T05 全量冷启动实跑（一次性脚本；reports/ 不入库）。"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import data_manager as dm
from tests.helpers import rss_mb

logging.basicConfig(
    level=logging.INFO,
    filename="logs/t05_full.log",
    filemode="w",
    encoding="utf-8",
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
started = time.time()
report = dm.cold_start()
report["rss_mb"] = round(rss_mb(), 1)
report["wall_seconds"] = round(time.time() - started, 1)
Path("reports/T05_full.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
keys = ("codes_total", "codes_processed", "codes_done", "rows", "file_mb", "gbase_codes", "retry", "failed",
        "logins", "relogins", "requests", "rss_mb", "wall_seconds")
print(json.dumps({key: report[key] for key in keys}, ensure_ascii=False))
