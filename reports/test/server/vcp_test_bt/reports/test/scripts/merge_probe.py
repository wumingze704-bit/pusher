"""合并两次实测结果（第一次 all 含 em/sina/bs_*；第二次 tx+compare 在修复代码前缀缺陷之后）。

用法：``.venv/bin/python reports/test/scripts/merge_probe.py <base.json> <tx.json>``
写出 ``reports/probe/probe_<date>_merged.json``，用于 ``decide``。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

base = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
tx = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
merged = dict(base)
merged["sources"] = dict(base["sources"])
merged["sources"]["tx"] = tx["sources"]["tx"]
merged["compare"] = {"sources": {"tx": ((tx.get("compare") or {}).get("sources") or {}).get("tx")}}
merged["merged_from"] = [Path(sys.argv[1]).name, Path(sys.argv[2]).name]
merged["merge_note"] = (
    "tx 与 compare:tx 取自第二次运行（修复 000681 等深市代码被误当成 sh 指数的问题之后）；"
    "em / sina / bs_day / bs_parallel 取自第一次运行（同一交易日、同一脚本、相隔约 20 分钟）。"
)
out_dir = Path(ROOT) / "reports" / "probe"
out_dir.mkdir(parents=True, exist_ok=True)
target = out_dir / f"probe_{merged['day']}_merged.json"
target.write_text(json.dumps(merged, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
print("written", target)
print(json.dumps(merged["sources"]["tx"].get("compare"), ensure_ascii=False))
