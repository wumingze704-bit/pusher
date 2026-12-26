"""单只直接请求：BaoStock start=end=20261225 返回的到底是哪一天的数据。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/vcp")

import data_manager as dm  # noqa: E402

with dm.bs_session():
    frame = dm.fetch_bars_baostock([1, 2], 20261225, 20261225)
cols = [c for c in ("code", "date", "open", "high", "low", "close", "preclose", "volume") if c in frame.columns]
print("JSON_RESULT " + json.dumps({"rows": frame[cols].to_dict(orient="records")}, ensure_ascii=False, default=str))
