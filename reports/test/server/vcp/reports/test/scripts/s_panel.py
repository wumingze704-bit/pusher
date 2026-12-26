"""服务器上的面板 / 复权 / BaoStock 会话检查（T02-3、T04、T05-3、S-4）。

用法：``.venv/bin/python reports/test/scripts/s_panel.py <task>``
"""
from __future__ import annotations

import json
import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def panel() -> dict:
    out = {}
    t0 = time.perf_counter()
    p = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
    out["n400"] = {
        "seconds": round(time.perf_counter() - t0, 2),
        "shape": [int(p.dates.size), int(p.codes.size)],
        "last_date": int(p.dates[-1]),
        "rss_mb": rss_mb(),
    }
    del p
    t0 = time.perf_counter()
    p = dm.load_panel()
    out["full"] = {
        "seconds": round(time.perf_counter() - t0, 2),
        "shape": [int(p.dates.size), int(p.codes.size)],
        "last_date": int(p.dates[-1]),
        "rss_mb": rss_mb(),
    }
    return out


def anchor() -> dict:
    full = dm.load_panel()
    sub = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
    rng = np.random.default_rng(20261225)
    idx = np.sort(rng.choice(sub.codes.size, size=min(20, sub.codes.size), replace=False))
    codes = sub.codes[idx]
    full_pos = np.searchsorted(full.codes, codes)
    date_pos = np.searchsorted(full.dates, sub.dates)
    diffs = []
    for k, j in enumerate(idx):
        f = int(full_pos[k])
        g_equal = bool(np.array_equal(full.g[np.ix_(date_pos, [f])], sub.g[:, [int(j)]]))
        px_equal = all(
            bool(
                np.array_equal(
                    getattr(full, name)[np.ix_(date_pos, [f])], getattr(sub, name)[:, [int(j)]]
                )
            )
            for name in ("open", "high", "low", "close")
        )
        diffs.append({"code": int(codes[k]), "g_equal": g_equal, "px_equal": px_equal})
    return {
        "n": len(diffs),
        "all_equal": all(d["g_equal"] and d["px_equal"] for d in diffs),
        "detail": diffs,
        "rss_mb": rss_mb(),
    }


def anomaly() -> dict:
    table = dm.read_daily(columns=["code", "date", "close", "preclose"])
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    close = table.column("close").to_numpy(zero_copy_only=False).astype(np.float64)
    pre = table.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64)
    items = dm.find_g_anomalies(codes, close, pre)
    detail = []
    for code, ratio in items[:200]:
        pos = np.flatnonzero(codes == code)
        rows = [(int(dates[i]), float(close[i]) / 100, float(pre[i]) / 100) for i in pos]
        detail.append({"code": int(code), "r": round(ratio, 6), "rows": rows[-4:]})
    return {"count": len(items), "items": detail, "rss_mb": rss_mb()}


def adjust() -> dict:
    started = time.perf_counter()
    res = dm.verify_adjustment()
    res["seconds"] = round(time.perf_counter() - started, 2)
    res["rss_mb"] = rss_mb()
    return res


def bs50() -> dict:
    """T02-3：连续 50 次单日请求；也用于 S-4（登录后请求 1 只 1 天）。"""
    today = dm._today()
    cal = dm.get_calendar()
    day = int(cal.prev_open(today))
    meta = dm._load_meta()
    codes = [int(c) for c in meta["code"].tolist()[:50]]
    dm.reset_bs_stats()
    times = []
    failures = []
    rows = 0
    started = time.perf_counter()
    with dm.bs_session():
        for code in codes:
            t0 = time.perf_counter()
            try:
                frame = dm.bs_query(
                    "query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                    dm._fmt_date(day), dm._fmt_date(day), frequency="d", adjustflag="3",
                )
                rows += len(frame)
            except Exception as exc:  # noqa: BLE001
                failures.append({"code": code, "error": dm._short_error(exc)})
            times.append(time.perf_counter() - t0)
    stats = dm.bs_stats()
    arr = np.array(times)
    return {
        "day": day,
        "requests": len(codes),
        "rows": int(rows),
        "failures": failures[:5],
        "n_failures": len(failures),
        "first_ms": round(float(arr[0]) * 1000, 1),
        "median_ms": round(float(np.median(arr)) * 1000, 1),
        "p90_ms": round(float(np.percentile(arr, 90)) * 1000, 1),
        "max_ms": round(float(arr.max()) * 1000, 1),
        "total_seconds": round(time.perf_counter() - started, 2),
        "relogins": stats["relogins"],
        "logins": stats["logins"],
        "reasons": stats["reasons"][:5],
        "rss_mb": rss_mb(),
    }


def crosscheck() -> dict:
    started = time.perf_counter()
    res = dm.cross_check(100)
    res["seconds"] = round(time.perf_counter() - started, 2)
    res["rss_mb"] = rss_mb()
    return res


TASKS = {
    "panel": panel,
    "anchor": anchor,
    "anomaly": anomaly,
    "adjust": adjust,
    "bs50": bs50,
    "crosscheck": crosscheck,
}


def main() -> int:
    task = sys.argv[1]
    out = TASKS[task]()
    out["task"] = task
    print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
