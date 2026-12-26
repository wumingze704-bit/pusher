"""服务器上测 BaoStock 单只 1,250 根 K 线的耗时（判断是否在服务器上跑 init）。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] if Path(__file__).resolve().parent.name == "reports" else Path("/opt/vcp")
sys.path.insert(0, str(ROOT))

import data_manager as dm  # noqa: E402


def main() -> None:
    codes = [600000, 600519, 1, 2, 4]
    dm.reset_bs_stats()
    t0 = time.time()
    latencies = []
    with dm.bs_session():
        for code in codes:
            t = time.time()
            frame = dm.bs_query(
                "query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                start_date="2021-11-02", end_date="2026-12-24", frequency="d", adjustflag="3",
            )
            latencies.append(round(time.time() - t, 2))
            print(code, len(frame), latencies[-1], flush=True)
    total = time.time() - t0
    print("latencies", latencies, "avg", round(sum(latencies) / len(latencies), 2))
    print("estimated init seconds for 3351 codes:", round(sum(latencies) / len(latencies) * 3351, 1))
    print("total", round(total, 1), "stats", dm.bs_stats())


if __name__ == "__main__":
    main()
