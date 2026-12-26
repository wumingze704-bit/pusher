"""查 600647 在 2024-06-26 前后的 BaoStock 原始行，解释复权比例异常（T04-3）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import data_manager as dm  # noqa: E402

with dm.bs_session():
    raw = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(600647), dm.BS_DAILY_FIELDS,
        "2024-06-17", "2024-07-03", frequency="d", adjustflag="3",
    )
print("JSON_RESULT " + json.dumps(raw[["date", "open", "high", "low", "close", "preclose", "volume", "tradestatus", "isST"]].to_dict(orient="records"), ensure_ascii=False))
