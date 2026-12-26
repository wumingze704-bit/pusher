"""复测脚本：T02-1（日历覆盖）、T07A 速度重测（BS_SEC_PER_CODE 标定）、T04-3（600647 异常行定位）。"""
from __future__ import annotations

import json
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

out: dict = {}
task = sys.argv[1] if len(sys.argv) > 1 else "calendar"

if task == "calendar":
    cal = dm.get_calendar()
    today = dm._today()
    d0 = date(today // 10000, today // 100 % 100, today % 100)
    d1 = date(int(cal.covers_until) // 10000, int(cal.covers_until) // 100 % 100, int(cal.covers_until) % 100)
    out["t02_1"] = {
        "today": today, "covers_until": int(cal.covers_until), "days_beyond_today": (d1 - d0).days,
        "assumed_from": int(cal.assumed_from), "source": cal.source, "n_trading_days": int(cal.dates.size),
        "is_open_today": bool(cal.is_open(today)), "prev_open": int(cal.prev_open(today)),
        "next_open": int(cal.next_open(today)),
        "assumed_days": [int(d) for d in cal.dates if int(d) >= int(cal.assumed_from)][:8] if cal.assumed_from else [],
    }
elif task == "speed":
    today = dm._today()
    cal = dm.get_calendar()
    day = int(cal.prev_open(today))
    meta = dm._load_meta()
    codes = [int(c) for c in meta["code"].tolist()[:70]]
    dm.reset_bs_stats()
    with dm.bs_session():
        for code in codes[:10]:  # 预热（不计入统计）
            dm.bs_query("query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                        dm._fmt_date(day), dm._fmt_date(day), frequency="d", adjustflag="3")
        times = []
        rows = 0
        for code in codes[10:]:
            t0 = time.perf_counter()
            frame = dm.bs_query("query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                                dm._fmt_date(day), dm._fmt_date(day), frequency="d", adjustflag="3")
            rows += len(frame)
            times.append(time.perf_counter() - t0)
    arr = np.asarray(times)
    median = float(np.median(arr))
    sec_per_code = round(median + 0.05, 4)
    measured_total = 901.56  # T07A-4 实测（3186 只）
    estimate = 3186 * sec_per_code
    out["speed"] = {
        "day": day, "n": int(arr.size), "rows": int(rows),
        "median_ms": round(median * 1000, 1), "p90_ms": round(float(np.percentile(arr, 90)) * 1000, 1),
        "max_ms": round(float(arr.max()) * 1000, 1),
        "bs_sec_per_code": sec_per_code,
        "estimate_seconds_3186": round(estimate, 1), "measured_seconds": measured_total,
        "diff_pct": round(abs(estimate - measured_total) / measured_total * 100, 1),
        "t_minutes_3300": round(3300 * sec_per_code / 60.0, 1), "relogins": dm.bs_stats()["relogins"],
    }
elif task == "anomaly":
    table = dm.read_daily(columns=["code", "date", "close", "preclose"])
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    close = table.column("close").to_numpy(zero_copy_only=False).astype(np.float64)
    pre = table.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64)
    items = dm.find_g_anomalies(codes, close, pre)
    rows = []
    for code, ratio in items:
        pos = np.flatnonzero(codes == code)
        seg_d, seg_c, seg_p = dates[pos], close[pos], pre[pos]
        bad = np.flatnonzero(~(np.abs((seg_c[1:] / seg_p[1:]) - ratio) > 0.5))
        idx = [i for i in range(1, len(pos)) if abs(float(seg_c[i - 1] / seg_p[i]) - ratio) < 1e-9]
        for i in idx:
            rows.append({
                "code": int(code), "date": int(seg_d[i]), "prev_date": int(seg_d[i - 1]),
                "prev_close": float(seg_c[i - 1]) / 100, "preclose": float(seg_p[i]) / 100, "r": round(float(ratio), 6),
            })
    detail = []
    with dm.bs_session():
        for item in rows:
            try:
                div = dm.bs_query("query_dividend_data", dm.to_bs_code(item["code"]),
                                  str(item["date"] // 10000), yearType="operate")
                cols = [c for c in ("dividOperateDate", "dividCashPsBeforeTax", "dividStocksPsBeforeTax",
                                    "dividCashPSBeforeTax", "dividStocksPSBeforeTax", "dividCashStock") if c in div.columns]
                detail.append({"row": item, "dividend_rows": div[cols].to_dict(orient="records")[-6:] if len(div) else []})
            except Exception as exc:  # noqa: BLE001
                detail.append({"row": item, "error": dm._short_error(exc)})
    out["anomaly"] = {"items": items and [(int(c), round(float(r), 6)) for c, r in items], "rows": rows, "detail": detail}

print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
