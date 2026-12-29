"""等 BaoStock 解除黑名单后自动用**单进程**续传长历史数据（研究用）。

背景：BaoStock 匿名账号并发登录会触发 ``10001011 黑名单用户``，所以并发只用于探测登录；
探测成功后自动跑 ``tools/build_long_history.py --workers 1 --resume``（单进程 → 只有一条会话）。

用法::

    python tools/wait_bs_and_build.py [--interval 600] [--workers 1] [--root DIR]

每次探测都会打印时间戳与返回值，输出可以直接重定向到日志文件。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _now() -> str:
    """北京时间时间戳（只用于日志）。"""
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def probe() -> tuple[bool, str]:
    """单次尝试 BaoStock 登录；成功立刻登出，返回 (是否成功, 说明)。"""
    try:
        import baostock as bs

        result = bs.login()
        ok = str(result.error_code) == "0"
        message = f"{result.error_code} {result.error_msg}"
        if ok:
            bs.logout()
        return ok, message
    except Exception as exc:  # noqa: BLE001 - 探测失败一律当作“仍未解封”
        return False, f"{type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None) -> int:
    """循环探测登录 → 解封后单进程续传 → 返回 build 的退出码。"""
    parser = argparse.ArgumentParser(description="等 BaoStock 解封后自动单进程续传长历史数据")
    parser.add_argument("--interval", type=int, default=600, help="探测间隔（秒），默认 600")
    parser.add_argument("--workers", type=int, default=1, help="下载时的进程数（必须为 1，避免再次被封）")
    parser.add_argument("--root", default=None, help="研究数据目录（默认 <仓库同级>/pusher_long_data）")
    parser.add_argument("--max-wait", type=int, default=0, help="最多等多少秒（0 = 一直等）")
    parser.add_argument("--then-backtest", action="store_true", help="下载成功后接着跑长历史回测（--seeds）")
    parser.add_argument("--seeds", type=int, default=10, help="回测的随机对照种子数（配合 --then-backtest）")
    args = parser.parse_args(argv)
    started = time.time()
    probe_no = 0
    while True:
        probe_no += 1
        ok, message = probe()
        print(f"[{_now()}] 探测 #{probe_no}：{'已解封' if ok else '仍在黑名单'}（{message}）", flush=True)
        if ok:
            break
        if args.max_wait and time.time() - started >= args.max_wait:
            print(f"[{_now()}] 等待超过 {args.max_wait} 秒仍未解封，退出", flush=True)
            return 2
        time.sleep(max(int(args.interval), 30))
    print(f"[{_now()}] 登录成功，等待 60 秒后开始单进程续传（workers={args.workers}）", flush=True)
    time.sleep(60)
    cmd = [sys.executable, str(ROOT / "tools" / "build_long_history.py"), "--workers", str(args.workers), "--resume"]
    if args.root:
        cmd += ["--root", args.root]
    print(f"[{_now()}] 执行：{' '.join(cmd)}", flush=True)
    rc = int(subprocess.call(cmd, cwd=str(ROOT)))
    if rc != 0 or not args.then_backtest:
        return rc
    bt_cmd = [sys.executable, str(ROOT / "tools" / "rotation_long_backtest.py"), "--seeds", str(args.seeds)]
    if args.root:
        bt_cmd += ["--root", args.root]
    print(f"[{_now()}] 下载完成，开始长历史回测：{' '.join(bt_cmd)}", flush=True)
    return int(subprocess.call(bt_cmd, cwd=str(ROOT)))


if __name__ == "__main__":
    raise SystemExit(main())
