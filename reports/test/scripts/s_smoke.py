"""冒烟测试 S-1 / S-2 / S-3 / S-4（TEST-PLAN §3）：模块导入、CLI 帮助、交易日历、BaoStock 登录。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

PY = sys.executable
out: dict = {}

# S-1 模块导入
try:
    import notifier  # noqa: F401
    import vcp_engine  # noqa: F401

    out["s1"] = {"ok": True, "modules": ["config", "data_manager", "vcp_engine", "notifier"]}
except Exception as exc:  # noqa: BLE001
    out["s1"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

# S-2 CLI 帮助
helps = {}
for args in ([], ["init"], ["daily"], ["catchup"], ["reconcile"], ["backtest"], ["notify-test"]):
    proc = subprocess.run([PY, str(ROOT / "main.py"), *args, "--help"], cwd=str(ROOT), capture_output=True, text=True)
    helps[" ".join(args) or "main"] = {"code": proc.returncode, "has_usage": "usage" in proc.stdout.lower()}
out["s2"] = {"details": helps, "ok": all(v["code"] == 0 and v["has_usage"] for v in helps.values())}

# S-3 交易日历
cal = dm.get_calendar()
today = dm._today()
out["s3"] = {
    "today": today, "is_open": bool(cal.is_open(today)), "prev_open": int(cal.prev_open(today)),
    "next_open": int(cal.next_open(today)), "source": cal.source, "covers_until": int(cal.covers_until),
}

# S-4 BaoStock 登录 + 1 只股票最近 1 天
meta = dm._load_meta()
code = int(meta["code"].iloc[0]) if meta is not None and len(meta) else 600000
day = int(cal.prev_open(today))
dm.reset_bs_stats()
with dm.bs_session():
    t0 = time.perf_counter()
    frame = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
        dm._fmt_date(day), dm._fmt_date(day), frequency="d", adjustflag="3",
    )
    seconds = time.perf_counter() - t0
out["s4"] = {"code": code, "day": day, "rows": int(len(frame)), "seconds": round(seconds, 3),
             "logins": dm.bs_stats()["logins"], "ok": len(frame) > 0}

print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
