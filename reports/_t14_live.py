"""T14 真实库稳健性检验（后台运行）：把结果写入 reports/T14_live.json 与 reports/robustness_live.md。

用法（项目根目录）：python reports/_t14_live.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402
from tests.helpers import rss_mb  # noqa: E402


def main() -> None:
    start, end = 20211102, 20261225
    t0 = time.time()
    panel = dm.load_panel(n_bars=int(config.STRATEGY.RETENTION_BARS), end_date=end)
    print("load", round(time.time() - t0, 1), "s", panel.close.shape, flush=True)
    t1 = time.time()
    result = ve.robustness(panel, start, end, config.STRATEGY, config.RISK, config.BACKTEST, float(config.CAPITAL))
    seconds = round(time.time() - t1, 1)
    out = {
        "start": start,
        "end": end,
        "seconds": seconds,
        "load_seconds": round(t1 - t0, 1),
        "rss_mb": round(rss_mb(), 1),
        "result": result,
    }
    target = ROOT / "reports" / "T14_live.json"
    target.write_text(json.dumps(out, ensure_ascii=False, default=str), encoding="utf-8")
    (ROOT / "reports" / "robustness_live.md").write_text(ve.robustness_md(result), encoding="utf-8")
    print("done", seconds, "s; rss", out["rss_mb"], flush=True)


if __name__ == "__main__":
    main()
