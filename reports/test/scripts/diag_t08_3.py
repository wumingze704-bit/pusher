"""T08-3 差异定位：抽 400 只主板股票，对比生产库（腾讯快照写入的 20261225）与 BaoStock 的 20261225。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/vcp")

import numpy as np  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import data_manager as dm  # noqa: E402

DAY = 20261225
ours = pq.read_table("/opt/vcp/data/daily.parquet", filters=[("date", "=", DAY)]).to_pandas().set_index("code")
rng = np.random.default_rng(7)
codes = sorted(int(c) for c in rng.choice(ours.index.to_numpy(), size=400, replace=False))
with dm.bs_session():
    bao = dm.fetch_bars_baostock(codes, DAY, DAY)
bao = bao.set_index("code")
common = sorted(set(codes) & set(bao.index.tolist()))
fields = ["open", "high", "low", "close", "preclose"]
bad = []
for code in common:
    o = ours.loc[code]
    b = bao.loc[code]
    diffs = []
    for f in fields:
        cand = int(round(float(b[f]) * 100))
        if int(o[f]) != cand:
            diffs.append(f"{f}: tx={int(o[f])} bs={cand}")
    if diffs:
        bad.append({"code": int(code), "diffs": diffs, "tx_vol": int(o["volume"]), "bs_vol": int(b["volume"])})
print("JSON_RESULT " + json.dumps({
    "n_codes": len(codes), "common": len(common), "mismatched": len(bad),
    "examples": bad[:15], "fields_count": {f: sum(1 for x in bad if any(f in d for d in x["diffs"])) for f in fields},
}, ensure_ascii=False, default=str))
