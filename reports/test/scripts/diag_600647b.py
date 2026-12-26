"""查 600647 在 2024-06-12 ~ 2024-06-18 的 BaoStock 原始行 + 库中行（T04-3 异常行 20240614 的原因）。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/vcp")

import pyarrow.parquet as pq  # noqa: E402

import data_manager as dm  # noqa: E402

with dm.bs_session():
    raw = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(600647), dm.BS_DAILY_FIELDS,
        "2024-06-05", "2024-06-18", frequency="d", adjustflag="3",
    )
raw_rows = raw[["date", "open", "high", "low", "close", "preclose", "volume", "tradestatus"]].to_dict(orient="records")
ours = pq.read_table("/opt/vcp/data/daily.parquet",
                     filters=[[("code", "=", 600647), ("date", ">=", 20240605), ("date", "<=", 20240618)]]).to_pandas()
ours_rows = ours[["date", "close", "preclose"]].to_dict(orient="records") if len(ours) else []
with dm.bs_session():
    adj = dm.bs_query("query_adjust_factor", dm.to_bs_code(600647), "2024", "2025")
adj_rows = adj.to_dict(orient="records") if len(adj) else []
print("JSON_RESULT " + json.dumps({"baostock": raw_rows, "ours": ours_rows, "adjust_factor": adj_rows[:8]},
                                  ensure_ascii=False, default=str))
