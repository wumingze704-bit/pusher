"""测试副本（/opt/vcp_test）中的场景测试：T07-2/3/4、T08-1/2/3/4、T15-2、T17-2/3、T07A-4。

用法（在副本目录下，用生产 venv 的 python）：``/opt/vcp/.venv/bin/python reports/test/scripts/c_scenarios.py <task>``
输出：一行 ``JSON_RESULT {...}``。所有写操作都发生在副本里。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pyarrow as pa  # noqa: E402
import pyarrow.compute as pc  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

TODAY = 20261225
PY = sys.executable


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else ""


def hashes() -> dict:
    return {name: sha(config.PATHS.daily_file if name == "daily" else config.PATHS.state_file)
            for name in ("daily", "state")}


def run_main(args: list[str], *, env: dict | None = None, timeout: int = 3600) -> dict:
    """在副本里运行 ``main.py <args>``；返回退出码、耗时和输出尾部。"""
    full_env = dict(os.environ)
    full_env.update(env or {})
    started = time.perf_counter()
    proc = subprocess.run(
        [PY, str(ROOT / "main.py"), *args], cwd=str(ROOT), env=full_env, capture_output=True, text=True,
        timeout=timeout,
    )
    return {
        "args": args, "code": proc.returncode, "seconds": round(time.perf_counter() - started, 2),
        "stdout_tail": proc.stdout[-800:], "stderr_tail": proc.stderr[-800:],
    }


def drop_dates(days: list[int]) -> int:
    """从副本的 daily.parquet 里删除若干日期的行；返回删除行数。"""
    table = dm.read_daily()
    keep = np.ones(table.num_rows, dtype=bool)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    for day in days:
        keep &= dates != int(day)
    out = table.filter(pa.array(keep))
    dm.write_daily(out)
    return int(table.num_rows - out.num_rows)


def set_state(**kwargs) -> None:
    state = dm.load_state()
    state.update(kwargs)
    dm.save_state(state)


def compare_restored(b, a, days: list[int]) -> dict:
    """比较补回的数据与删除前的数据：OHLC/preclose 完全相等、volume 差 ≤ 100 股、amount 相对误差 ≤ 0.5%。"""
    merged = b.merge(a, on=["code", "date"], suffixes=("_b", "_a"), how="inner")
    ohlc_cols = ["open", "high", "low", "close", "preclose"]
    equal = np.ones(len(merged), dtype=bool)
    for name in ohlc_cols:
        equal &= merged[f"{name}_b"].to_numpy() == merged[f"{name}_a"].to_numpy()
    vol_diff = np.abs(merged["volume_b"].to_numpy(np.int64) - merged["volume_a"].to_numpy(np.int64))
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = np.abs(merged["amount_a"].to_numpy(np.float64) - merged["amount_b"].to_numpy(np.float64)) / merged[
            "amount_b"
        ].to_numpy(np.float64)
    rel = rel[np.isfinite(rel)]
    counts = {}
    for day in days:
        counts[str(day)] = int((merged["date"] == int(day)).sum())
    return {
        "rows_before": int(len(b)), "rows_after": int(len(a)), "matched": int(len(merged)),
        "columns_compared": ohlc_cols, "ohlc_preclose_equal_rows": int(equal.sum()),
        "ohlc_mismatch_rows": int((~equal).sum()),
        "volume_diff_max": int(vol_diff.max()) if vol_diff.size else 0,
        "volume_diff_gt_100": int((vol_diff > 100).sum()),
        "amount_rel_max": round(float(rel.max()), 6) if rel.size else 0.0,
        "amount_rel_gt_0p5pct": int((rel > 0.005).sum()),
        "rows_by_day": counts,
        "ok": bool((~equal).sum() == 0 and (vol_diff > 100).sum() == 0 and (rel > 0.005).sum() == 0),
    }


def frame_of(days: list[int]):
    table = dm.read_daily()
    dates = table.column("date").to_numpy(zero_copy_only=False)
    mask = np.isin(dates, np.asarray(days, dtype=np.int32))
    return table.filter(pa.array(mask)).to_pandas().sort_values(["code", "date"]).reset_index(drop=True)


def _daily_state() -> dict:
    state = dm.load_state()
    return {k: state.get(k) for k in ("last_update_date", "last_source", "last_push_date", "pending_verify")}


def t07_2() -> dict:
    """T07-2 幂等：连续运行两次 ``daily --dry-run``，第二次直接返回“已更新”，行数不变。"""
    first = run_main(["daily", "--dry-run"])
    rows1 = pq.ParquetFile(config.PATHS.daily_file).metadata.num_rows
    second = run_main(["daily", "--dry-run"])
    rows2 = pq.ParquetFile(config.PATHS.daily_file).metadata.num_rows
    already = "已更新" in (second["stdout_tail"] + second["stderr_tail"])
    log_hit = "已更新，跳过" in (ROOT / "logs/app.log").read_text(encoding="utf-8", errors="ignore")[-4000:]
    return {
        "first": {"code": first["code"], "seconds": first["seconds"]},
        "second": {"code": second["code"], "seconds": second["seconds"]},
        "rows_before": int(rows1), "rows_after": int(rows2), "rows_unchanged": rows1 == rows2,
        "second_reports_already_updated": bool(already or log_hit), "state": _daily_state(),
        "ok": bool(first["code"] == 0 and second["code"] == 0 and rows1 == rows2 and (already or log_hit)),
    }


def t07_3() -> dict:
    """T07-3 缺口恢复：删除副本中最近 2 个交易日（23、24 日），再运行 daily --dry-run 补回并对比。"""
    days = [20261223, 20261224]
    before = frame_of(days)
    removed = drop_dates(days)
    state = dm.load_state()
    state["last_update_date"] = 20261222
    dm.save_state(state)
    result = run_main(["daily", "--dry-run"])
    after = frame_of(days)
    comparison = compare_restored(before, after, days)
    return {
        "removed_rows": removed, "daily": {"code": result["code"], "seconds": result["seconds"],
                                           "stdout_tail": result["stdout_tail"][-300:]},
        "comparison": comparison, "state": _daily_state(), "rows_by_day": comparison["rows_by_day"],
        "ok": bool(result["code"] == 0 and comparison["ok"]),
    }


def t07_4() -> dict:
    """T07-4 回补失败不写库：让 BaoStock 回补返回空，在有缺口的副本上调用 daily_update → DataIntegrityError，库不变。"""
    import dataclasses

    work = Path("/tmp/vcp_t074")
    if work.exists():
        shutil.rmtree(work)
    (work / "data").mkdir(parents=True)
    for name in ("daily.parquet", "meta.parquet", "g_base.parquet", "calendar.parquet", "state.json"):
        shutil.copy2(config.PATHS.data_dir / name, work / "data" / name)
    (work / "logs").mkdir()
    original_paths = config.PATHS
    config.PATHS = config.Paths.under(work)
    try:
        removed = drop_dates([20261223, 20261224])
        state = dm.load_state()
        state["last_update_date"] = 20261222
        dm.save_state(state)
        before = hashes()
        original_fetch = dm.fetch_bars_baostock
        dm.fetch_bars_baostock = lambda codes, start, end: dm.pd.DataFrame()  # 回补返回空
        error = None
        try:
            dm.daily_update(TODAY, source="auto")
        except Exception as exc:  # noqa: BLE001 - 记录异常类型
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            dm.fetch_bars_baostock = original_fetch
        after = hashes()
        return {
            "removed_rows": removed, "error": error,
            "type_ok": bool(error and error.startswith("DataIntegrityError")),
            "daily_unchanged": before["daily"] == after["daily"],
            "state_unchanged": before["state"] == after["state"],
            "ok": bool(error and error.startswith("DataIntegrityError") and before == after),
        }
    finally:
        config.PATHS = original_paths


def t08_1() -> dict:
    """T08-1 每日抽检：``daily_sample_check(today, None)``。"""
    started = time.perf_counter()
    res = dm.daily_sample_check(TODAY, None)
    return {
        "seconds": round(time.perf_counter() - started, 2), "check_date": res["check_date"],
        "codes": res["codes"], "rows": res["rows"], "mismatch_rows": res["mismatch_rows"],
        "ratio": res["ratio"], "systemic": res["systemic"], "replaced": res["replaced"],
        "details": res["details"][:10], "warnings": res["warnings"], "ok": not res["systemic"],
    }


def t08_2() -> dict:
    """T08-2 系统性问题：把今天 10% 的 close 改错 → 抽检返回系统性问题、重拉当天数据、更正推送 1 次。"""
    import notifier as nt
    import main as m

    before = frame_of([TODAY])
    table = dm.read_daily()
    dates = table.column("date").to_numpy(zero_copy_only=False)
    codes = table.column("code").to_numpy(zero_copy_only=False)
    today_codes = np.unique(codes[dates == TODAY])
    rng = np.random.default_rng(20261225)
    picked = rng.choice(today_codes, size=max(today_codes.size // 10, 1), replace=False)
    mask = (dates == TODAY) & np.isin(codes, picked)
    close_idx = table.schema.get_field_index("close")
    new_close = pc.if_else(pa.array(mask), pc.add(table.column("close"), 50), table.column("close"))
    corrupted = table.set_column(close_idx, "close", new_close)
    dm.write_daily(corrupted)
    bad_res = m.run_scan(TODAY)
    set_state(last_update_date=TODAY, last_push_date=TODAY, last_source="tx", last_push_digest=m.scan_digest(bad_res))
    corrections: list[str] = []
    original_corr, original_alert, original_daily = nt.send_correction, nt.send_alert, nt.send_daily
    nt.send_correction = lambda rep, res, reason: corrections.append(reason) or True
    nt.send_alert = lambda stage, exc: None
    nt.send_daily = lambda rep, res: True
    started = time.perf_counter()
    try:
        code = m.main(["catchup"])
    finally:
        nt.send_correction, nt.send_alert, nt.send_daily = original_corr, original_alert, original_daily
    after = frame_of([TODAY])
    comparison = compare_restored(before, after, [TODAY])
    return {
        "corrupted_codes": int(picked.size), "catchup_code": int(code),
        "seconds": round(time.perf_counter() - started, 2),
        "correction_calls": len(corrections), "correction_reason": corrections[0] if corrections else "",
        "comparison": comparison, "state": _daily_state(),
        "ok": bool(code == 0 and len(corrections) == 1 and comparison["ok"]),
    }




def t08_3() -> dict:
    """T08-3 补跑：删除今天的数据、state 恢复未更新，运行 ``main.py catchup``（推送用替身拦截）。"""
    import notifier as nt
    import main as m

    before = frame_of([TODAY])
    removed = drop_dates([TODAY])
    state = dm.load_state()
    state["last_update_date"] = 0
    state["last_push_date"] = 0
    dm.save_state(state)
    pushes: list = []
    original = (nt.send_daily, nt.send_alert, nt.send_correction)
    nt.send_daily = lambda rep, res: pushes.append(rep.source) or True
    nt.send_alert = lambda stage, exc: None
    nt.send_correction = lambda rep, res, reason: True
    started = time.perf_counter()
    try:
        code = m.main(["catchup"])
    finally:
        nt.send_daily, nt.send_alert, nt.send_correction = original
    after = frame_of([TODAY])
    comparison = compare_restored(before, after, [TODAY])
    return {
        "removed_rows": removed, "catchup_code": int(code), "seconds": round(time.perf_counter() - started, 2),
        "pushes": len(pushes), "push_sources": pushes, "comparison": comparison, "state": _daily_state(),
        "ok": bool(code == 0 and len(pushes) == 1 and comparison["ok"]),
    }


def t08_4() -> dict:
    """T08-4 对账：``reconcile()``（RECONCILE_GROUPS=1 时全量）。"""
    started = time.perf_counter()
    res = dm.reconcile()
    seconds = time.perf_counter() - started
    estimate_min = float(res["codes"]) * float(config.BS_SEC_PER_CODE) * 2.0 / 60.0
    return {
        "seconds": round(seconds, 2), "codes": res["codes"], "rows": res["rows"], "fixed": res["fixed"],
        "filled": res["filled"], "ours_only": res["ours_only"], "written": res["written"],
        "group": res.get("group"), "groups": res.get("groups"), "cross_check": res.get("cross_check"),
        "warnings": res["warnings"], "details": res["details"][:10], "file_mb": res["file_mb"],
        "estimate_minutes_ref": round(estimate_min, 1),
        "ok": bool(res["fixed"] == 0 or res["fixed"] < 50),
    }


def t15_2() -> dict:
    """T15-2 推送失败的兜底：副本 .env 的 token 改为无效值 → send_markdown 返回 False、生成 unsent 文件、不抛异常。"""
    env_path = config.ENV_FILE
    original = env_path.read_text(encoding="utf-8")
    unsent_dir = config.PATHS.log_dir / "unsent"
    before = set(p.name for p in unsent_dir.glob("*")) if unsent_dir.exists() else set()
    try:
        lines = []
        for line in original.splitlines():
            if line.startswith("WXPUSHER_APP_TOKEN="):
                lines.append("WXPUSHER_APP_TOKEN=AT_invalid_token_for_test")
            else:
                lines.append(line)
        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.environ["WXPUSHER_APP_TOKEN"] = "AT_invalid_token_for_test"
        import notifier as nt

        error = None
        started = time.perf_counter()
        try:
            ok = nt.send_markdown("测试 T15-2", "## 推送失败兜底测试\n\n这条消息不应送达。\n")
        except Exception as exc:  # noqa: BLE001
            ok = None
            error = f"{type(exc).__name__}: {exc}"
        elapsed = round(time.perf_counter() - started, 2)
        after = set(p.name for p in unsent_dir.glob("*")) if unsent_dir.exists() else set()
        return {
            "ok": ok, "error": error, "seconds": elapsed, "new_unsent_files": sorted(after - before),
            "pass": bool(ok is False and error is None and (after - before)),
        }
    finally:
        env_path.write_text(original, encoding="utf-8")
        os.environ.pop("WXPUSHER_APP_TOKEN", None)


def t15_3() -> dict:
    """T15-3 告警不抛异常：token 无效时调用 send_alert。"""
    env_path = config.ENV_FILE
    original = env_path.read_text(encoding="utf-8")
    try:
        lines = ["WXPUSHER_APP_TOKEN=AT_invalid_token_for_test" if line.startswith("WXPUSHER_APP_TOKEN=") else line
                 for line in original.splitlines()]
        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.environ["WXPUSHER_APP_TOKEN"] = "AT_invalid_token_for_test"
        import notifier as nt

        error = None
        try:
            nt.send_alert("test", RuntimeError("T15-3 模拟异常"))
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        return {"raised": error, "pass": error is None}
    finally:
        env_path.write_text(original, encoding="utf-8")
        os.environ.pop("WXPUSHER_APP_TOKEN", None)


def t17_2() -> dict:
    """T17-2 文件锁：同时启动两个 ``daily --dry-run``，第二个立即退出。"""
    first = subprocess.Popen(
        [PY, str(ROOT / "main.py"), "daily", "--dry-run"], cwd=str(ROOT), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(3)
    started = time.perf_counter()
    second = subprocess.run(
        [PY, str(ROOT / "main.py"), "daily", "--dry-run"], cwd=str(ROOT), capture_output=True, text=True, timeout=300,
    )
    second_seconds = time.perf_counter() - started
    out1 = first.communicate(timeout=1800)[0]
    tail2 = (second.stdout or "") + (second.stderr or "")
    return {
        "second_seconds": round(second_seconds, 2), "second_code": second.returncode,
        "second_fast": bool(second_seconds < 10.0), "lock_message": "另一个任务正在运行" in tail2,
        "first_code": first.returncode, "first_tail": out1[-200:], "second_tail": tail2[-300:],
        "ok": bool(second_seconds < 10.0 and second.returncode == 0 and "另一个任务正在运行" in tail2),
    }


def t17_3() -> dict:
    """T17-3 告警路径：data/ 不可写、删除今天的数据后运行 daily → 发送异常告警、退出码 1（真实推送）。"""
    drop_dates([TODAY])
    state = dm.load_state()
    state["last_update_date"] = 0
    state["last_push_date"] = 0
    dm.save_state(state)
    os.chmod(config.PATHS.data_dir, 0o555)
    try:
        res = run_main(["daily"], timeout=1800)
    finally:
        os.chmod(config.PATHS.data_dir, 0o755)
    log = (ROOT / "logs/app.log").read_text(encoding="utf-8", errors="ignore")[-8000:]
    return {
        "code": res["code"], "seconds": res["seconds"], "stdout_tail": res["stdout_tail"][-300:],
        "alert_logged": "推送成功（VCP 异常" in log, "failed_logged": "daily 失败" in log,
        "stage": next((line[-60:] for line in log.splitlines() if "daily 失败" in line), ""),
        "state": _daily_state(), "ok": bool(res["code"] == 1 and "推送成功（VCP 异常" in log),
    }


def t07a_4() -> dict:
    """T07A-4 网页源全部失败：删除今天的数据 + 代理指向无效地址，运行 daily --dry-run → 落到 BaoStock。"""
    before = frame_of([TODAY])
    removed = drop_dates([TODAY])
    state = dm.load_state()
    state["last_update_date"] = 0
    dm.save_state(state)
    proxy = "http://127.0.0.1:9"
    env = {"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy}
    res = run_main(["daily", "--dry-run"], env=env, timeout=5400)
    after = frame_of([TODAY])
    comparison = compare_restored(before, after, [TODAY])
    log = (ROOT / "logs/app.log").read_text(encoding="utf-8", errors="ignore")[-20000:]
    codes = int(after["code"].nunique()) if len(after) else 0
    estimate_seconds = codes * float(config.BS_SEC_PER_CODE)
    return {
        "removed_rows": removed, "code": res["code"], "seconds": res["seconds"],
        "n_codes_today": codes, "estimate_seconds": round(estimate_seconds, 1),
        "diff_vs_estimate": round(abs(res["seconds"] - estimate_seconds) / estimate_seconds, 3) if estimate_seconds else None,
        "source_bs_in_log": "数据源 bs" in log,
        "warnings": [line[-160:] for line in log.splitlines() if "快照数据源" in line][-6:],
        "comparison": comparison, "state": _daily_state(), "stdout_tail": res["stdout_tail"][-400:],
        "ok": bool(res["code"] == 0 and comparison["ok"]),
    }


TASKS = {
    "t07_2": t07_2, "t07_3": t07_3, "t07_4": t07_4, "t08_1": t08_1, "t08_2": t08_2, "t08_3": t08_3,
    "t08_4": t08_4, "t15_2": t15_2, "t15_3": t15_3, "t17_2": t17_2, "t17_3": t17_3, "t07a_4": t07a_4,
}


def main() -> int:
    task = sys.argv[1]
    out = TASKS[task]()
    out["task"] = task
    print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

