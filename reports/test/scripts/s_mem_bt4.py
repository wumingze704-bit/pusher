"""看 load_panel / compute_features 之后的当前 RSS 与峰值 RSS（D-06 剩余峰值定位）。"""
from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402


def peak() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def current() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024.0, 1)
    return 0.0


out = {"start": {"cur": current(), "peak": peak()}}
panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=20261225)
out["after_load"] = {"cur": current(), "peak": peak()}
feats = ve.compute_features(panel, config.STRATEGY)
out["after_features"] = {"cur": current(), "peak": peak()}
print("JSON_RESULT " + json.dumps(out))
