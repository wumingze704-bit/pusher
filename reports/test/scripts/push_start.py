"""测试开始推送（§1.4 第 1 条，计入 8 条上限）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import notifier as nt  # noqa: E402

started = time.perf_counter()
ok = nt.send_report(
    "系统测试开始",
    "## 系统测试开始\n\n"
    "按 docs/TEST-PLAN.md 执行系统测试，期间会收到几条测试消息，标明是测试的告警可以忽略。\n",
)
print("push_start ok=%s seconds=%.2f" % (ok, time.perf_counter() - started))
