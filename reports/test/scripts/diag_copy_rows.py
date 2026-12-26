"""看副本里 000001 最近几天的行与每天的股票数（T08-3 差异诊断）。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/vcp")

import numpy as np  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

path = "/opt/vcp_test/data/daily.parquet"
t = pq.read_table(path, filters=[[("code", "=", 1), ("date", ">=", 20261218)]]).to_pandas()
dates = pq.read_table(path, columns=["date"]).column("date").to_numpy(zero_copy_only=False)
uniq, counts = np.unique(dates[dates >= 20261218], return_counts=True)
rows = t[["date", "open", "high", "low", "close", "preclose", "volume"]].tail(8).to_dict(orient="records")
print("JSON_RESULT " + json.dumps({"rows": rows, "daily_counts": {int(d): int(c) for d, c in zip(uniq, counts)}},
                                  ensure_ascii=False, default=str))
