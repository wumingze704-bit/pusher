"""§1.4：会发出真实告警的测试（T17-3）执行前先推送提示。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import notifier as nt  # noqa: E402

started = time.perf_counter()
ok = nt.send_report("测试提示", "## 测试提示\n\n下一条告警为测试，可忽略。\n")
print("push_pre_alert ok=%s seconds=%.2f" % (ok, time.perf_counter() - started))
