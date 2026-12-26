"""查 000001 的 BaoStock 原始 D 日数据与生产库（tx 写入）的对比（T08-3 差异诊断）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, "/opt/vcp")

import pyarrow.parquet as pq  # noqa: E402

import data_manager as dm  # noqa: E402

with dm.bs_session():
    raw = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(1), dm.BS_DAILY_FIELDS,
        "2026-12-24", "2026-12-25", frequency="d", adjustflag="3",
    )
bs_rows = raw[["date", "open", "high", "low", "close", "preclose", "volume"]].to_dict(orient="records")
tx = pq.read_table("/opt/vcp/data/daily.parquet", filters=[[("code", "=", 1), ("date", ">=", 20261224)]]).to_pandas()
tx_rows = tx[["date", "open", "high", "low", "close", "preclose", "volume"]].to_dict(orient="records")
copy = pq.read_table("/opt/vcp_test/data/daily.parquet", filters=[[("code", "=", 1), ("date", ">=", 20261224)]]).to_pandas()
copy_rows = copy[["date", "open", "high", "low", "close", "preclose", "volume"]].to_dict(orient="records") if len(copy) else []
print("JSON_RESULT " + json.dumps({"baostock": bs_rows, "prod_tx": tx_rows, "copy": copy_rows}, ensure_ascii=False, default=str))
