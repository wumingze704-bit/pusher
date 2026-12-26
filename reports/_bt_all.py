"""一次性驱动脚本：对全部已注册策略各跑一次回测（闸门开 / 关），收集 summary 供 docs/STRATEGY-BACKTEST.md 使用。

用法：python reports/_bt_all.py [start] [end]
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
START = int(sys.argv[1]) if len(sys.argv) > 1 else 20211103
END = int(sys.argv[2]) if len(sys.argv) > 2 else 20261227
OUT = ROOT / "reports" / "strategies" / "backtest_runs"
OUT.mkdir(parents=True, exist_ok=True)

NAMES = ["vcp", "fb_relay", "zt_pullback", "momentum_pullback", "box_breakout", "panic_rebound", "breakout20"]


def _compress_regime(regime: dict) -> dict:
    """把 ``regime.rules`` 里带上具体数值的长键归并成规则名（只保留触发天数最多的前 12 条）。"""
    rules = regime.get("rules") or {}
    merged: dict[str, int] = {}
    for key, count in rules.items():
        base = str(key).split("：")[0].split(" ")[0]
        merged[base] = merged.get(base, 0) + int(count)
    top = sorted(merged.items(), key=lambda item: (-item[1], item[0]))[:12]
    return {"days": regime.get("days"), "rules": dict(top), "n_rule_keys": len(rules)}


def run(name: str, regime_on: bool) -> dict:
    """跑一次 CLI 回测，读 summary.json 后删掉大体积的报告目录。"""
    cmd = [PY, "main.py", "backtest", "--start", str(START), "--end", str(END), "--strategy", name]
    if not regime_on:
        cmd.append("--no-regime")
    before = {p.name for p in (ROOT / "reports").glob("bt_*")}
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.time() - t0
    text = (proc.stdout or "") + (proc.stderr or "")
    after = sorted(p for p in (ROOT / "reports").glob("bt_*") if p.name not in before)
    tag = name if regime_on else f"{name}_no_regime"
    record = {
        "strategy": name,
        "regime_on": regime_on,
        "start": START,
        "end": END,
        "exit_code": proc.returncode,
        "seconds": round(elapsed, 1),
    }
    if proc.returncode != 0 or not after:
        record["error"] = text[-2000:]
        print(f"[FAIL] {tag} exit={proc.returncode} {elapsed:.0f}s")
        return record
    folder = after[-1]
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    audit = json.loads((folder / "audit.json").read_text(encoding="utf-8"))
    keep = {
        "start", "end", "n_days", "n_signals", "n_signals_filled", "n_trades",
        "win_rate", "expectancy_r", "profit_factor", "payoff_ratio", "avg_win_pct", "avg_loss_pct",
        "total_return", "annual_return", "max_drawdown", "avg_hold_days", "exposure",
        "max_consec_losses", "total_fees", "total_pnl", "fee_to_pnl_ratio", "final_equity",
        "initial_capital", "exit_reasons", "skipped", "skipped_total", "signal_stats",
        "zero_share", "by_strategy", "regime",
    }
    record["summary"] = {key: summary.get(key) for key in keep if key in summary}
    record["summary"]["n_days"] = summary.get("n_days", record["summary"].get("n_days"))
    if isinstance(record["summary"].get("regime"), dict):
        record["summary"]["regime"] = _compress_regime(record["summary"]["regime"])
    record["audit"] = {"ok": True, "keys": sorted(audit.keys())[:12]}
    record["report_dir"] = folder.name
    (OUT / f"{tag}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    # 删除大体积 CSV（signals.csv 可达 36MB），只保留上面收集的摘要
    shutil.rmtree(folder, ignore_errors=True)
    print(f"[OK] {tag}: trades={summary.get('n_trades')} signals={summary.get('n_signals')} "
          f"{elapsed:.0f}s dir={folder.name}")
    return record


def main() -> int:
    picked = sys.argv[3:] or (NAMES + ["all"])
    out = []
    for name in picked:
        if name == "all":
            out.append(run("all", True))  # 多策略组合（共用 3 个持仓名额与同一份资金）
            continue
        for regime_on in (True, False):
            out.append(run(name, regime_on))
    failed = [r["strategy"] + ("" if r["regime_on"] else "(no_regime)") for r in out if r.get("error")]
    print("FAILED:", failed or "none")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
