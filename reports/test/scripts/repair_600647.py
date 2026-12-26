"""数据修复：补回 600647 的 2024-06-13（BaoStock 标 tradestatus=0 但当天有成交），修复后重查复权异常（T04-3）。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/vcp")

import numpy as np  # noqa: E402

import data_manager as dm  # noqa: E402

with dm.bs_session():
    raw = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(600647), dm.BS_DAILY_FIELDS,
        "2024-06-13", "2024-06-13", frequency="d", adjustflag="3",
    )
frame = dm._bs_bars_frame(raw, 600647)
table = dm.normalize_bars(frame)
written = dm._merge_new_rows([table]) if table.num_rows else 0

t = dm.read_daily(columns=["code", "date", "close", "preclose"])
items = dm.find_g_anomalies(
    t.column("code").to_numpy(zero_copy_only=False),
    t.column("close").to_numpy(zero_copy_only=False).astype(np.float64),
    t.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64),
)
rows = t.to_pandas()
rows = rows.loc[rows["code"] == 600647].tail(4)
print("JSON_RESULT " + json.dumps({
    "fetched_rows": int(table.num_rows), "written": int(written),
    "rows": table.to_pandas()[["code", "date", "close", "preclose"]].to_dict(orient="records"),
    "anomalies_after": [(int(c), round(float(r), 6)) for c, r in items],
    "tail_600647": rows.to_dict(orient="records"),
}, ensure_ascii=False, default=str))
