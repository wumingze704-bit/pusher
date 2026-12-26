"""检查 fetch_tx 的结果里 code=681 的行与原始响应（诊断 compare 不一致的原因）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import probe_sources as probe  # noqa: E402

DAY = 20261225


def main() -> int:
    out = probe.fetch_tx(DAY)
    frame = out["frame"]
    print("rows", len(frame), "dups", int(frame["code"].duplicated().sum()))
    hit = frame.loc[frame["code"] == 681]
    print("681 rows", hit.to_dict(orient="records"))
    # 原始响应中找 000681
    raw = probe._fetch_quote_batches(
        [681], url_of=lambda group: "https://qt.gtimg.cn/q=" + ",".join(probe.bs_symbol(c) for c in group),
        parse=probe.parse_tx_text, day=DAY, batch=10, interval=0.0, limit=1,
    )
    print("single fetch rows", raw["frame"].to_dict(orient="records"), raw["failures"], raw["stale_rows"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
