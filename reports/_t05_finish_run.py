"""T05 全量冷启动收尾（合并剩余批次 + 两个核对；一次性脚本，reports/ 不入库）。"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import data_manager as dm
from tests.helpers import rss_mb

logging.basicConfig(
    level=logging.INFO,
    filename="logs/t05_finish.log",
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
print("cross_check", json.dumps({k: report["cross_check"].get(k) for k in ("ok", "rows", "mismatch_rows", "mismatch_ratio", "sources")}, ensure_ascii=False))
print("adjust_check", json.dumps({k: report["adjust_check"].get(k) for k in ("ok", "max_rel_err")}, ensure_ascii=False))
