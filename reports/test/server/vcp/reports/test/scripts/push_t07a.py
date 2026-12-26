"""T07A 完成推送（附录 D §12，计入 §1.4 的 8 条上限）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import notifier as nt  # noqa: E402

body = """## T07A 已完成（数据源实测与优化）

- **数据源链**：`SNAPSHOT_SOURCES = ["tx", "em", "sina", "bs"]`
  - 腾讯行情：可用（3,186 只 / 61.8 秒；与 BaoStock 的 OHLC 完全相等 1.0000）
  - 东财 push2：东京服务器 IP 同样被限流（Push2RateLimitError）
  - 新浪 hq.sinajs.cn：HTTP 403
  - BaoStock：永远最后兜底
- **BaoStock 实测速度**：单日请求中位数 610.9 ms（10 日 84.7 ms）；全市场单日估算 T = 36.4 分钟（≤ 40 分钟）
- **调度**：`daily` 保持北京时间 16:30；`BS_SEC_PER_CODE=0.6609`、`BS_WORKERS=1`、`RECONCILE_GROUPS=1`
- **已实施**：D0（缺口回补与 BaoStock 补跑的完整性校验）、D1–D3（探测脚本与 `DECISION.md`）、D4（腾讯适配器与数据源链、`daily_update(source="auto")`）、D6（`bs_wait_ready` 就绪检查、耗时估算、分组对账参数）；D5 不适用
- 服务器上 `fetch_snapshot(today)` 实测：tx，3,185 只、23.98 秒
"""
started = time.perf_counter()
ok = nt.send_report("T07A 已完成", body)
print("push_t07a ok=%s seconds=%.2f" % (ok, time.perf_counter() - started))
