"""诊断 TX 与 BaoStock 的对比：复现 compare(tx) 的 50 只样本，打印不一致的行（T07A 决策依据）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import data_manager as dm  # noqa: E402
import probe_sources as probe  # noqa: E402

DAY = 20261225


def main() -> int:
    out = probe.fetch_tx(DAY)
    frame = out["frame"]
    rng = np.random.default_rng(int(DAY))
    codes = np.sort(rng.choice(frame["code"].to_numpy(), size=50, replace=False))
    bao = probe._fetch_baostock_day([int(c) for c in codes], DAY)
    fields = ["open", "high", "low", "close"]
    merged = frame.loc[frame["code"].isin(codes), ["code"] + fields + ["volume", "amount", "preclose"]].merge(
        bao[["code"] + fields + ["volume", "amount", "preclose"]], on="code", how="inner", suffixes=("_w", "_b")
    )
    rows = []
    for r in merged.itertuples(index=False):
        bad = []
        for name in fields:
            w, b = float(getattr(r, f"{name}_w")), float(getattr(r, f"{name}_b"))
            if round(w * 100) != round(b * 100):
                bad.append(f"{name}: tx={w} bs={b}")
        if bad:
            rows.append({"code": int(r.code), "bad": bad, "preclose_tx": float(r.preclose_w),
                         "preclose_bs": float(r.preclose_b), "volume_tx": float(r.volume_w), "volume_bs": float(r.volume_b)})
    ratio = 1.0 - len(rows) / max(len(merged), 1)
    print("JSON_RESULT " + json.dumps({"n": int(len(merged)), "mismatched": rows, "ratio": round(ratio, 6)},
                                      ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
