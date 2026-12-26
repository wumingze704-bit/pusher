"""对比生产库（腾讯快照写入的 20261225）与副本（BaoStock 补跑的 20261225）的差异行。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path("/opt/vcp")
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import data_manager as dm  # noqa: E402

DAY = 20261225
tx = pq.read_table("/opt/vcp/data/daily.parquet", filters=[("date", "=", DAY)]).to_pandas().set_index("code")
bs = pq.read_table("/opt/vcp_test/data/daily.parquet", filters=[("date", "=", DAY)]).to_pandas().set_index("code")
if len(bs) == 0:
    bs = pq.read_table("/opt/vcp_test/data/daily.parquet", filters=[("date", "=", DAY - 1)]).to_pandas().set_index("code")
merged = tx.join(bs, rsuffix="_bs", how="inner")
for name in ("open", "high", "low", "close", "preclose"):
    merged[f"d_{name}"] = merged[name] - merged[f"{name}_bs"]
bad = merged.loc[
    (merged["open"] != merged["open_bs"]) | (merged["high"] != merged["high_bs"])
    | (merged["low"] != merged["low_bs"]) | (merged["close"] != merged["close_bs"])
]
rows = []
for code, r in bad.head(12).iterrows():
    rows.append({
        "code": int(code),
        "tx": [int(r[k]) for k in ("open", "high", "low", "close", "preclose")],
        "bs": [int(r[f"{k}_bs"]) for k in ("open", "high", "low", "close", "preclose")],
    })
counts = {
    "common": int(len(merged)), "mismatch": int(len(bad)),
    "close_only": int((merged["close"] != merged["close_bs"]).sum()),
    "open_only": int((merged["open"] != merged["open_bs"]).sum()),
    "high_only": int((merged["high"] != merged["high_bs"]).sum()),
    "low_only": int((merged["low"] != merged["low_bs"]).sum()),
    "preclose_only": int((merged["preclose"] != merged["preclose_bs"]).sum()),
}
print("JSON_RESULT " + json.dumps({"counts": counts, "examples": rows}, ensure_ascii=False))
