"""一次性驱动脚本：依次对全部已注册策略运行 ``main.py strategy-validate``（与生产同一入口）。

用法：python reports/_validate_all.py [name ...]
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
NAMES = ["vcp", "fb_relay", "zt_pullback", "momentum_pullback", "box_breakout", "panic_rebound", "breakout20"]
LOG = ROOT / "logs" / "_validate_all.log"


def main() -> int:
    picked = [a for a in sys.argv[1:] if a] or NAMES
    with LOG.open("a", encoding="utf-8") as log:
        log.write(f"=== start {time.strftime('%Y-%m-%d %H:%M:%S')} {picked}\n")
        log.flush()
        for name in picked:
            t0 = time.time()
            proc = subprocess.run(
                [PY, "main.py", "strategy-validate", name], cwd=str(ROOT),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            tail = "\n".join((proc.stdout or "").strip().splitlines()[-2:])
            log.write(f"[{name}] exit={proc.returncode} {time.time() - t0:.0f}s\n{tail}\n")
            log.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
