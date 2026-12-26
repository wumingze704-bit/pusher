"""D§5 前置：抓取腾讯 / 新浪的原始响应与 BaoStock 的 D 日数据，逐字段对照（服务器上运行）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

CODES = [600000, 1, 600519]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"


def bs_symbol(code: int) -> str:
    return ("sh" if str(code).startswith("6") else "sz") + f"{code:06d}"


def main() -> int:
    cal = dm.get_calendar()
    today = dm._today()
    day = int(today) if (cal.is_open(today) and dm._now_hhmm() >= "17:30") else int(cal.prev_open(today))
    print("day", day)
    out: dict = {"day": day}
    tx_url = "https://qt.gtimg.cn/q=" + ",".join(bs_symbol(c) for c in CODES)
    r = requests.get(tx_url, headers={"User-Agent": UA}, timeout=config.HTTP_TIMEOUT)
    r.encoding = "gbk"
    out["tx_status"] = r.status_code
    out["tx_raw"] = r.text
    out["tx_fields"] = {}
    for line in r.text.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        parts = value.strip().strip('";').split("~")
        out["tx_fields"][key.strip()] = [(i, v) for i, v in enumerate(parts)]
    sina_codes = ",".join(bs_symbol(c) for c in CODES)
    r2 = requests.get(
        "https://hq.sinajs.cn/list=" + sina_codes,
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn"},
        timeout=config.HTTP_TIMEOUT,
    )
    r2.encoding = "gbk"
    out["sina_status"] = r2.status_code
    out["sina_raw"] = r2.text
    out["sina_fields"] = {}
    for line in r2.text.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        parts = value.strip().strip('";').split(",")
        out["sina_fields"][key.strip()] = [(i, v) for i, v in enumerate(parts)]
    with dm.bs_session():
        for code in CODES:
            frame = dm.bs_query(
                "query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                dm._fmt_date(day), dm._fmt_date(day), frequency="d", adjustflag="3",
            )
            out.setdefault("baostock", {})[f"{code:06d}"] = frame.to_dict(orient="records")
    path = Path(ROOT) / "reports/probe/raw_verify.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
