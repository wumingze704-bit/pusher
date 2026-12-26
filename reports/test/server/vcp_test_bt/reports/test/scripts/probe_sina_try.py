"""尝试新浪行情的几种请求方式，确认 403 的原因（服务器上运行）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
TRIES = [
    ("https://hq.sinajs.cn/list=sh600000", {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}),
    ("https://hq.sinajs.cn/rn=1&list=sh600000", {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}),
    ("http://hq.sinajs.cn/list=sh600000", {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}),
    ("https://hq.sinajs.cn/list=sh600000", {"User-Agent": UA}),
    (
        "https://hq.sinajs.cn/list=sh600000",
        {"User-Agent": UA, "Referer": "https://finance.sina.com.cn", "Accept": "*/*"},
    ),
]
for url, headers in TRIES:
    try:
        r = requests.get(url, headers=headers, timeout=(5, 20))
        print(url, headers.get("Referer"), "->", r.status_code, repr(r.text[:120]))
    except Exception as exc:  # noqa: BLE001
        print(url, "EXC", type(exc).__name__, str(exc)[:120])
