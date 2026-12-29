"""测试推送链路：读取项目根目录 ``.env`` 的推送配置，发一条测试消息。

按 ``notifier._load_channel`` 自动选择通道（可用环境变量 ``PUSH_CHANNEL`` 显式指定）：

- ``wecom``：企业微信群机器人 Webhook（``WECOM_WEBHOOK`` 完整地址，或 ``WECOM_KEY``）；
- ``bark``：``BARK_KEY``（Bark App 里的 key，或完整推送地址 ``https://api.day.app/<key>/``），
  可选 ``BARK_SERVER``（自建服务器）；
- ``wxpusher``：``WXPUSHER_APP_TOKEN`` + ``WXPUSHER_UIDS``。

- 只读取密钥用于发送，屏幕上只打印前缀，**不打印密钥内容**；
- 走与 ``main.py daily`` 相同的 ``notifier.send_markdown``（3 次重试、失败写 ``logs/unsent/``）。

用法::

    python tools/test_push.py            # 发一条测试消息（默认）
    python tools/test_push.py --no-send  # 只检查配置是否可读，不发送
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
    parser = argparse.ArgumentParser(description="测试推送链路（Bark / WxPusher）")
    parser.add_argument("--no-send", action="store_true", help="只检查配置，不发消息")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    env_file = Path(config.ENV_FILE)
    print(f"项目根目录：{config.ROOT}")
    print(f".env：{env_file}（{'存在' if env_file.exists() else '不存在'}）", flush=True)
    loaded = nt._load_channel()
    if loaded is None:
        print("推送配置缺失或错误（见日志），请检查 .env 的 PUSH_CHANNEL / BARK_KEY 或 WXPUSHER_*", flush=True)
        return 2
    channel, cfg = loaded
    print(f"推送通道：{channel}", flush=True)
    if channel == "wecom":
        url = str(cfg.get("url", ""))
        secret = str(cfg.get("secret", ""))
        base = url.split("?", 1)[0]
        print(f"企业微信 Webhook：{base}?key={secret[:4]}***（key 长度 {len(secret)}）", flush=True)
    elif channel == "bark":
        key = str(cfg.get("key", ""))
        print(f"Bark 服务器：{cfg.get('server')}", flush=True)
        print(f"Bark key：长度 {len(key)}，前缀 {key[:4]}***", flush=True)
    else:
        token = str(cfg.get("token", ""))
        print(f"WxPusher token：长度 {len(token)}，前缀 {token[:5]}***", flush=True)
        print(f"WxPusher UID：{len(cfg.get('uids') or [])} 个", flush=True)
    if args.no_send:
        print("--no-send：只检查配置，不发送", flush=True)
        return 0

    now = datetime.now(ZoneInfo(config.TZ)).strftime("%Y-%m-%d %H:%M:%S")
    host = f"{sys.platform} / {Path(config.ROOT).name}"
    md = (
        "## 推送链路测试\n\n"
        f"- 时间：{now}（北京时间）\n"
        f"- 主机：{host}\n"
        f"- 通道：{channel}\n\n"
        "这是一条测试消息，收到即表示推送链路正常。"
    )
    ok = nt.send_markdown("推送测试", md)
    print("发送结果：" + ("成功" if ok else "失败"), flush=True)
    if not ok:
        print(f"（失败内容已写入 {Path(config.PATHS.log_dir) / 'unsent'}）", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
