"""一次性驱动：按新规则（影子名额上限 / 内存预算 800MB / T19）刷新全部策略的回测、验证与稳健性结果。

用法：python reports/_refresh_all.py   （输出写 logs/_refresh_all.log）
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
LOG = ROOT / "logs" / "_refresh_all.log"
START, END = "20211103", "20261227"
NAMES = ["vcp", "fb_relay", "zt_pullback", "momentum_pullback", "box_breakout", "panic_rebound", "breakout20"]


def run(tag: str, args: list[str], log) -> int:
    t0 = time.time()
    proc = subprocess.run(args, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-2:])
    log.write(f"[{tag}] exit={proc.returncode} {time.time() - t0:.0f}s\n{tail}\n")
    log.flush()
    return proc.returncode


def main() -> int:
    with LOG.open("a", encoding="utf-8") as log:
        log.write(f"=== start {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        log.flush()
        run("backtests", [PY, "reports/_bt_all.py", START, END], log)
        for name in NAMES:
            run(f"validate:{name}", [PY, "main.py", "strategy-validate", name], log)
        run("robust:vcp", [PY, "main.py", "backtest", "--start", START, "--end", END, "--robust"], log)
        log.write(f"=== done {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
