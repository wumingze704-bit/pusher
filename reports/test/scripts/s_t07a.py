"""T06 / T07A 的生产实例只读检查：东财实测、链取快照与校验、BaoStock 就绪检查、参数落实。"""
from __future__ import annotations

import json
import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


out: dict = {"today": dm._today()}
today = int(out["today"])

# T06-1 东财快照实测（失败也不判未通过）
started = time.perf_counter()
try:
    snap = dm.fetch_snapshot_em(today)
    out["t06_1"] = {"ok": True, "rows": int(len(snap)), "seconds": round(time.perf_counter() - started, 2)}
except Exception as exc:  # noqa: BLE001
    out["t06_1"] = {"ok": False, "seconds": round(time.perf_counter() - started, 2),
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

# T07A-3 数据源链：fetch_snapshot(today)（只取数据和校验，不写库）
started = time.perf_counter()
warnings: list[str] = []
try:
    frame, source = dm.fetch_snapshot(today, warnings)
    out["t07a_3"] = {
        "ok": True, "source": source, "rows": int(len(frame)), "seconds": round(time.perf_counter() - started, 2),
        "main_board_rows": int(len(frame)), "warnings": warnings[:10],
        "date_ok": bool((frame["date"] == today).all()) if len(frame) else False,
        "close_positive": bool((frame["close"] > 0).all()) if len(frame) else False,
        "is_st_count": int(frame["is_st"].sum()) if len(frame) else 0,
    }
    # T06-2 快照校验：对链取到的数据再跑一次 validate_snapshot（记录警告数）
    again = frame.copy()
    started2 = time.perf_counter()
    try:
        warns = dm.validate_snapshot(again, dm.last_rows(before=today))
        out["t06_2"] = {"ok": True, "warnings": len(warns), "warning_texts": warns[:5],
                        "rows_after": int(len(again)), "seconds": round(time.perf_counter() - started2, 2)}
    except Exception as exc:  # noqa: BLE001
        out["t06_2"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
except Exception as exc:  # noqa: BLE001
    out["t07a_3"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                     "seconds": round(time.perf_counter() - started, 2)}

# T07A-5 BaoStock 就绪检查
started = time.perf_counter()
ready = dm.bs_wait_ready(today)
out["t07a_5"] = {"ready": bool(ready), "seconds": round(time.perf_counter() - started, 2),
                 "sample": int(config.BS_READY_SAMPLE), "min_ratio": float(config.BS_READY_MIN)}

# T07A-6 参数落实
out["t07a_6"] = {
    "SNAPSHOT_SOURCES": list(config.SNAPSHOT_SOURCES),
    "RUN_NOT_BEFORE": config.RUN_NOT_BEFORE,
    "BS_SEC_PER_CODE": float(config.BS_SEC_PER_CODE),
    "BS_WORKERS": int(config.BS_WORKERS),
    "RECONCILE_GROUPS": int(config.RECONCILE_GROUPS),
    "BS_READY_SAMPLE": int(config.BS_READY_SAMPLE),
    "BS_READY_MIN": float(config.BS_READY_MIN),
    "BS_READY_RETRY_MIN": int(config.BS_READY_RETRY_MIN),
    "BS_READY_DEADLINE": str(config.BS_READY_DEADLINE),
    "TX_BATCH": int(config.TX_BATCH), "TX_INTERVAL": float(config.TX_INTERVAL),
    "SINA_BATCH": int(config.SINA_BATCH), "SINA_INTERVAL": float(config.SINA_INTERVAL),
    "BS_PUSH_MINUTES": float(config.BS_PUSH_MINUTES),
}
out["rss_mb"] = rss_mb()
print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
