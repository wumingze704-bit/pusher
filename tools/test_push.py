"""测试微信推送（WxPusher）链路：读取项目根目录 ``.env`` 的配置，发一条测试消息。

- 只通过 ``config.get_secret`` 读取密钥，屏幕上只打印 token 前缀与 UID 数量，**不打印密钥内容**；
- 走与 ``main.py daily`` 相同的 ``notifier.send_markdown``（含 3 次重试、失败写 ``logs/unsent/``）。

用法::

    python tools/test_push.py            # 发一条测试消息（默认）
    python tools/test_push.py --no-send  # 只检查 .env 配置是否可读，不发送
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import notifier as nt  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    """检查配置 → 发送测试消息 → 打印结果；返回 0 成功 / 1 发送失败 / 2 配置缺失。"""
    parser = argparse.ArgumentParser(description="测试 WxPusher 微信推送链路")
    parser.add_argument("--no-send", action="store_true", help="只检查配置，不发消息")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    env_file = Path(config.ENV_FILE)
    print(f"项目根目录：{config.ROOT}")
    print(f".env：{env_file}（{'存在' if env_file.exists() else '不存在'}）", flush=True)
    try:
        token = config.get_secret("WXPUSHER_APP_TOKEN")
        raw_uids = config.get_secret("WXPUSHER_UIDS")
    except config.ConfigError as exc:
        print(f"配置读取失败：{exc}", flush=True)
        return 2
    uids = [item.strip() for item in raw_uids.split(",") if item.strip()]
    print(f"WXPUSHER_APP_TOKEN：长度 {len(token)}，前缀 {token[:5]}***", flush=True)
    print(f"WXPUSHER_UIDS：{len(uids)} 个", flush=True)
    if args.no_send:
        print("--no-send：只检查配置，不发送", flush=True)
        return 0

    now = datetime.now(ZoneInfo(config.TZ)).strftime("%Y-%m-%d %H:%M:%S")
    role = f"{sys.platform} / {Path(config.ROOT).name}"
    md = (
        "## 推送链路测试\n\n"
        f"- 时间：{now}（北京时间）\n"
        f"- 主机：{role}\n\n"
        "这是一条测试消息，收到即表示微信推送正常。"
    )
    ok = nt.send_markdown("推送测试", md)
    print("发送结果：" + ("成功" if ok else "失败"), flush=True)
    if not ok:
        print(f"（失败内容已写入 {Path(config.PATHS.log_dir) / 'unsent'}）", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
