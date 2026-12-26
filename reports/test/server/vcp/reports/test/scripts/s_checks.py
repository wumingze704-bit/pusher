"""服务器上的只读检查脚本（T01/T02/T03 + §3 冒烟）。

用法：``.venv/bin/python reports/test/scripts/s_checks.py <task>``
输出：一行 ``JSON_RESULT {...}``。只读检查（get_calendar / refresh_meta_safe 会刷新缓存文件）。
"""
from __future__ import annotations

import json
import os
import resource
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def to_date(day: int) -> date:
    return date(day // 10000, day // 100 % 100, day % 100)


def versions() -> dict:
    from importlib.metadata import version

    names = ["pandas", "numpy", "pyarrow", "baostock", "akshare", "requests", "pytest"]
    return {n: version(n) for n in names}


def completeness() -> dict:
    table = pq.read_table(config.PATHS.daily_file, columns=["date"])
    dates = table.column("date").to_numpy(zero_copy_only=False)
    del table
    uniq, counts = np.unique(dates, return_counts=True)
    day_count = {int(d): int(c) for d, c in zip(uniq, counts)}
    lo, hi = int(uniq[0]), int(uniq[-1])
    cal = dm.get_calendar(refresh=False)
    open_days = [int(d) for d in cal.dates if lo <= int(d) <= hi]
    missing = [d for d in open_days if d not in day_count]
    worst = None
    below = []
    for i, day in enumerate(open_days):
        window = open_days[max(0, i - 5): i + 6]
        neighbours = [day_count[d] for d in window if d != day and d in day_count]
        if not neighbours:
            continue
        avg = sum(neighbours) / len(neighbours)
        ratio = day_count.get(day, 0) / avg if avg else 1.0
        if worst is None or ratio < worst[1]:
            worst = (day, round(ratio, 4), day_count.get(day, 0), round(avg, 1))
        if ratio < 0.9:
            below.append((day, day_count.get(day, 0), round(avg, 1), round(ratio, 3)))
    return {
        "range": [lo, hi],
        "trading_days": len(open_days),
        "days_in_db": len(uniq),
        "missing_days": missing[:20],
        "n_missing": len(missing),
        "below_90pct": below[:20],
        "n_below_90pct": len(below),
        "worst": worst,
        "min_count": int(min(day_count.values())),
        "max_count": int(max(day_count.values())),
    }


def storage_checks() -> dict:
    path = Path(config.PATHS.daily_file)
    pf = pq.ParquetFile(path)
    bak = path.with_name(path.name + ".bak")
    info = {
        "schema": [(f.name, str(f.type)) for f in pf.schema_arrow],
        "schema_equal_expected": pf.schema_arrow.equals(dm.SCHEMA),
        "metadata": {k.decode(): v.decode()[:200] for k, v in (pf.schema_arrow.metadata or {}).items()},
        "row_groups": pf.metadata.num_row_groups,
        "rows": pf.metadata.num_rows,
        "bak_exists": bak.exists(),
        "file_mb": round(path.stat().st_size / 1024 / 1024, 2),
    }
    data_dir = Path(config.PATHS.data_dir)
    total = sum(p.stat().st_size for p in data_dir.rglob("*") if p.is_file())
    info["data_dir_mb"] = round(total / 1024 / 1024, 2)
    info["data_files"] = {
        p.name: round(p.stat().st_size / 1024 / 1024, 2) for p in sorted(data_dir.iterdir()) if p.is_file()
    }
    table = pq.read_table(path, columns=["code", "date"])
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    same_code = codes[1:] == codes[:-1]
    ordered = bool(np.all((codes[1:] > codes[:-1]) | (same_code & (dates[1:] > dates[:-1]))))
    dup = int(np.sum(same_code & (dates[1:] == dates[:-1])))
    info["t03_3"] = {"ordered_asc": ordered, "duplicate_keys": dup, "rows": int(codes.size)}
    del table, codes, dates, same_code
    px = pq.read_table(path, columns=["open", "high", "low", "close"])
    o = px.column("open").to_numpy(zero_copy_only=False).astype(np.int64)
    h = px.column("high").to_numpy(zero_copy_only=False).astype(np.int64)
    low = px.column("low").to_numpy(zero_copy_only=False).astype(np.int64)
    c = px.column("close").to_numpy(zero_copy_only=False).astype(np.int64)
    bad = int(np.sum((low > np.minimum(o, c)) | (np.maximum(o, c) > h) | (low <= 0)))
    info["t03_4"] = {"violations": bad, "rows_checked": int(low.size)}
    del px, o, h, low, c
    info["t03_5"] = completeness()
    info["rss_mb"] = rss_mb()
    return info



def basic() -> dict:
    out: dict = {"versions": versions()}
    sp, rp, bp = config.STRATEGY, config.RISK, config.BACKTEST
    out["t01_1"] = {
        "RISK_PCT": rp.RISK_PCT,
        "ONE_LOT_RISK_CAP": rp.ONE_LOT_RISK_CAP,
        "MAX_POSITION_PCT": rp.MAX_POSITION_PCT,
        "MAX_POSITIONS": rp.MAX_POSITIONS,
        "MIN_STOP_PCT": rp.MIN_STOP_PCT,
        "MAX_STOP_PCT": rp.MAX_STOP_PCT,
        "RETENTION_BARS": sp.RETENTION_BARS,
        "LIVE_LOAD_BARS": sp.LIVE_LOAD_BARS,
        "COMMISSION": bp.COMMISSION,
        "MIN_COMMISSION": bp.MIN_COMMISSION,
        "SHADOW_CAPITAL": bp.SHADOW_CAPITAL,
        "CAPITAL": config.CAPITAL,
    }
    out["t01_2_env_mode"] = oct(os.stat(config.ENV_FILE).st_mode & 0o777)
    token = config.get_secret("WXPUSHER_APP_TOKEN")
    hits = []
    log_dir = Path(config.PATHS.log_dir)
    if log_dir.exists():
        for path in sorted(log_dir.rglob("*")):
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if token in text:
                    hits.append(path.name)
    out["t01_3_logs_with_full_token"] = hits
    cal = dm.get_calendar()
    today = dm._today()
    out["s_3"] = {
        "today": today,
        "is_open_today": bool(cal.is_open(today)),
        "prev_open": int(cal.prev_open(today)),
        "next_open": int(cal.next_open(today)),
    }
    out["t02_1"] = {
        "today": today,
        "covers_until": int(cal.covers_until),
        "days_beyond_today": (to_date(int(cal.covers_until)) - to_date(today)).days,
        "n_trading_days": int(cal.dates.size),
        "source": cal.source,
    }
    started = time.perf_counter()
    meta = dm.refresh_meta_safe()
    out["t02_2"] = {
        "total": int(len(meta)),
        "delisted": int((meta["out_date"].astype("int64") > 0).sum()),
        "seconds": round(time.perf_counter() - started, 2),
        "main_board": int(meta["code"].map(dm.is_main_board).sum()),
    }
    out["t03"] = storage_checks()
    return out


def speed() -> dict:
    path = config.PATHS.daily_file
    t0 = time.perf_counter()
    table = pq.read_table(path)
    full_s = time.perf_counter() - t0
    rows = table.num_rows
    del table
    dates = pq.read_table(path, columns=["date"]).column("date").to_numpy(zero_copy_only=False)
    last = int(np.unique(dates)[-400])
    del dates
    t0 = time.perf_counter()
    table = pq.read_table(path, filters=[("date", ">=", int(last))])
    recent_s = time.perf_counter() - t0
    return {
        "full_seconds": round(full_s, 3),
        "full_rows": int(rows),
        "recent_400_seconds": round(recent_s, 3),
        "recent_400_rows": int(table.num_rows),
        "recent_from": int(last),
        "rss_mb": rss_mb(),
    }


TASKS = {"basic": basic, "speed": speed}


def main() -> int:
    task = sys.argv[1]
    out = TASKS[task]()
    out["task"] = task
    print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
