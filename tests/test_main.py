"""T17 测试：``main.py`` 的 CLI 调度（时间判定、文件锁、告警路径、catchup 分支、回测报告与内存保护）。"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm
import main
import notifier as nt
import vcp_engine as ve
from tests.helpers import staggered_vcp_panel

SH = ZoneInfo("Asia/Shanghai")
TOKYO = ZoneInfo("Asia/Tokyo")
TRADING_DAY = 20240102


@pytest.fixture
def paths(tmp_path, monkeypatch):
    p = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", p)
    monkeypatch.setattr(main, "setup_logging", lambda level=logging.INFO: None)
    return p


def _cal(dates=(TRADING_DAY,)) -> dm.Calendar:
    return dm.Calendar(dates=np.asarray(dates, dtype=np.int32))


def _fake_scan(date: int = TRADING_DAY, mult: float = 1.0):
    regime = ve.RegimeState(date=date, mult=mult, level="正常" if mult >= 1 else "减半", reasons=[], metrics={})
    return ve.ScanResult(date=date, next_date=0, regime=regime, funnel={}, candidates=[], compact_list=[], rejects=[])


def _mark_cold_start_done() -> None:
    state = dm.load_state()
    state["cold_start"]["done"] = True
    dm.save_state(state)


# ---------------------------------------------------------------------------
# 时间与日期
# ---------------------------------------------------------------------------


def test_beijing_date_used_when_tokyo_is_next_day():
    """东京时间 00:30（北京时间 23:30）时，日期仍是北京时间的当天。"""
    now = datetime(2024, 1, 3, 0, 30, tzinfo=TOKYO)
    assert main._today(now) == 20240102
    assert main._beijing(now).strftime("%Y%m%d %H:%M") == "20240102 23:30"
    assert main._today(datetime(2024, 1, 2, 16, 30, tzinfo=SH)) == 20240102


def test_daily_exits_on_non_trading_day_and_before_run_not_before(paths, monkeypatch):
    """非交易日退出且不推送；交易日北京时间 15:00（早于 15:30）也退出。"""
    pushed: list = []
    monkeypatch.setattr(nt, "send_daily", lambda rep, res: pushed.append(res) or True)
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 6, 18, 0, tzinfo=SH))  # 周六
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    assert main.main(["daily"]) == 0
    assert pushed == []

    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 15, 0, tzinfo=SH))
    assert main.main(["daily"]) == 0
    assert pushed == []


# ---------------------------------------------------------------------------
# 文件锁与告警
# ---------------------------------------------------------------------------


def test_file_lock_is_exclusive(paths):
    """同时启动两个任务：第二个进程立即退出。"""
    lock = main.FileLock(config.PATHS.lock_file)
    assert lock.acquire() is True
    second = main.FileLock(config.PATHS.lock_file)
    assert second.acquire() is False
    lock.release()
    third = main.FileLock(config.PATHS.lock_file)
    assert third.acquire() is True
    third.release()


def test_second_instance_returns_immediately(paths, monkeypatch):
    """锁被占用时 ``main(["daily"])`` 立即返回，不调用交易日历。"""

    def fail(*args, **kwargs):
        raise AssertionError("拿不到锁时不应继续执行")

    monkeypatch.setattr(dm, "get_calendar", fail)
    lock = main.FileLock(config.PATHS.lock_file)
    assert lock.acquire() is True
    try:
        assert main.main(["daily"]) == 0
    finally:
        lock.release()


def test_daily_update_error_sends_alert_and_skips_scan(paths, monkeypatch):
    """``daily_update`` 抛异常 → 发送告警、不执行扫描，退出码为 1。"""
    alerts: list = []
    scans: list = []
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 16, 40, tzinfo=SH))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: None)
    _mark_cold_start_done()

    def boom(today, source="em", force=False):
        raise dm.DataIntegrityError("数据不完整")

    monkeypatch.setattr(dm, "daily_update", boom)
    monkeypatch.setattr(nt, "send_alert", lambda stage, exc: alerts.append((stage, str(exc))))
    monkeypatch.setattr(main, "run_scan", lambda today: scans.append(today))

    assert main.main(["daily"]) == 1
    assert scans == []
    assert len(alerts) == 1 and alerts[0][0] == "update" and "数据不完整" in alerts[0][1]


def test_daily_exits_when_cold_start_not_done(paths, monkeypatch):
    """冷启动未完成时 daily 直接退出并告警（§7）。"""
    alerts: list = []
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 16, 40, tzinfo=SH))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    monkeypatch.setattr(nt, "send_alert", lambda stage, exc: alerts.append(stage))
    assert main.main(["daily"]) == 1
    assert alerts == ["update"]


def test_daily_dry_run_prints_report_and_does_not_push(paths, monkeypatch, capsys):
    """``daily --dry-run`` 打印 markdown、不推送、不写 state 的推送字段。"""
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 16, 40, tzinfo=SH))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: None)
    monkeypatch.setattr(dm, "daily_update", lambda today, source="em", force=False: dm.UpdateReport(date=today, source="em", n_stocks=3))
    monkeypatch.setattr(main, "run_scan", lambda today: _fake_scan())
    pushed: list = []
    monkeypatch.setattr(nt, "send_daily", lambda rep, res: pushed.append(res) or True)
    _mark_cold_start_done()

    assert main.main(["daily", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "空仓观望" in out
    assert pushed == []
    assert int(dm.load_state().get("last_push_date") or 0) == 0


# ---------------------------------------------------------------------------
# catchup 分支（§3.6）
# ---------------------------------------------------------------------------


@pytest.fixture
def catchup_env(paths, monkeypatch):
    """catchup 的可观测替身：记录调用与推送。"""
    env = {"update": [], "scan": 0, "push": [], "correction": [], "check": 0, "alerts": []}
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 19, 15, tzinfo=SH))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: None)
    _mark_cold_start_done()

    def fake_update(today, source="em", force=False):
        env["update"].append(source)
        return dm.UpdateReport(date=today, source=source, n_stocks=3)

    def fake_scan(today):
        env["scan"] += 1
        return _fake_scan(mult=1.0 if env["scan"] == 1 else 0.5)

    def fake_check(today, rep):
        env["check"] += 1
        return {"systemic": env.get("systemic", False)}

    monkeypatch.setattr(dm, "daily_update", fake_update)
    monkeypatch.setattr(dm, "bs_wait_ready", lambda day: True)
    monkeypatch.setattr(main, "run_scan", fake_scan)
    monkeypatch.setattr(dm, "daily_sample_check", fake_check)
    monkeypatch.setattr(nt, "send_daily", lambda rep, res: env["push"].append(res) or True)
    monkeypatch.setattr(nt, "send_correction", lambda rep, res, reason: env["correction"].append(reason) or True)
    monkeypatch.setattr(nt, "send_alert", lambda stage, exc: env["alerts"].append(stage))
    return env


def _set_state(**kwargs) -> None:
    state = dm.load_state()
    state.update(kwargs)
    dm.save_state(state)


def test_catchup_already_pushed_runs_only_sample_check(catchup_env):
    """今天已推送 → 只执行每日抽检，不更新、不重扫、不推送。"""
    _set_state(last_update_date=TRADING_DAY, last_push_date=TRADING_DAY)
    assert main.main(["catchup"]) == 0
    assert catchup_env["update"] == [] and catchup_env["scan"] == 0 and catchup_env["push"] == []
    assert catchup_env["check"] == 1


def test_catchup_updated_but_not_pushed_rescans_and_pushes(catchup_env):
    """已更新但未推送 → 重新扫描并推送，不重复更新。"""
    _set_state(last_update_date=TRADING_DAY, last_push_date=0)
    assert main.main(["catchup"]) == 0
    assert catchup_env["update"] == [] and catchup_env["scan"] == 1 and len(catchup_env["push"]) == 1
    assert int(dm.load_state()["last_push_date"]) == TRADING_DAY


def test_catchup_not_updated_uses_baostock_then_pushes(catchup_env):
    """今天未更新 → 用 BaoStock 补跑（source='bs'），然后扫描并推送，再抽检。"""
    _set_state(last_update_date=0, last_push_date=0)
    assert main.main(["catchup"]) == 0
    assert catchup_env["update"] == ["bs"]
    assert catchup_env["scan"] == 1 and len(catchup_env["push"]) == 1 and catchup_env["check"] == 1


def test_catchup_systemic_issue_sends_correction_when_result_changes(catchup_env):
    """抽检发现系统性问题且重新扫描后结果变化 → 发送更正推送一次。"""
    _set_state(last_update_date=TRADING_DAY, last_push_date=TRADING_DAY)
    catchup_env["systemic"] = True
    state = dm.load_state()
    state["last_push_digest"] = main.scan_digest(_fake_scan(mult=0.5))  # 与重新扫描（第一次 scan，mult=1.0）不同
    dm.save_state(state)
    assert main.main(["catchup"]) == 0
    assert catchup_env["scan"] == 1  # 抽检后的重新扫描
    assert len(catchup_env["correction"]) == 1
    assert int(dm.load_state()["last_push_date"]) == TRADING_DAY


def test_daily_skips_quietly_on_assumed_holiday(paths, monkeypatch):
    """外推的暂定交易日且没有当日行情（快照时间戳不是今天）→ 视为休市，退出码 0 且不告警。"""
    alerts: list = []
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 16, 40, tzinfo=SH))
    assumed = dm.Calendar(
        dates=np.array([20240102], dtype=np.int32), covers_until=20240201, assumed_from=20240101,
    )
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: assumed)
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: None)
    _mark_cold_start_done()

    def stale(today, source="auto", force=False):
        raise dm.DataSourceError(
            "所有快照数据源都失败：tx：DataIntegrityError: 腾讯行情有 3000 只股票的时间戳不是 20240102 日 15:00 之后"
        )

    monkeypatch.setattr(dm, "daily_update", stale)
    monkeypatch.setattr(nt, "send_alert", lambda stage, exc: alerts.append(stage))

    assert main.main(["daily"]) == 0
    assert alerts == []


def test_daily_uses_auto_source_chain(paths, monkeypatch):
    """``daily`` 用 ``daily_update(source="auto")``（T07A：按数据源链取快照）。"""
    seen: list[str] = []
    monkeypatch.setattr(main, "_now", lambda: datetime(2024, 1, 2, 16, 40, tzinfo=SH))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: _cal())
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: None)
    monkeypatch.setattr(
        dm, "daily_update",
        lambda today, source="auto", force=False: seen.append(source) or dm.UpdateReport(date=today, source="tx", n_stocks=3),
    )
    monkeypatch.setattr(main, "run_scan", lambda today: _fake_scan())
    _mark_cold_start_done()

    assert main.main(["daily", "--dry-run"]) == 0
    assert seen == ["auto"]


def test_catchup_alerts_when_baostock_not_ready(catchup_env, monkeypatch):
    """补跑前 BaoStock 未就绪 → 告警、退出码 1，不执行补跑。"""
    _set_state(last_update_date=0, last_push_date=0)
    monkeypatch.setattr(dm, "bs_wait_ready", lambda day: False)
    assert main.main(["catchup"]) == 1
    assert catchup_env["alerts"] == ["update"] and catchup_env["update"] == []


def test_catchup_systemic_issue_no_correction_when_result_same(catchup_env):
    """抽检发现系统性问题但重新扫描后结果未变化 → 不发送更正推送。"""
    _set_state(last_update_date=TRADING_DAY, last_push_date=TRADING_DAY)
    catchup_env["systemic"] = True
    state = dm.load_state()
    state["last_push_digest"] = main.scan_digest(_fake_scan(mult=1.0))  # 与重新扫描的结果一致
    dm.save_state(state)
    assert main.main(["catchup"]) == 0
    assert catchup_env["correction"] == []


# ---------------------------------------------------------------------------
# 回测报告与内存保护
# ---------------------------------------------------------------------------


@pytest.fixture
def backtest_env(paths, monkeypatch):
    panel, _ = staggered_vcp_panel(n_vcp=2, n_dummy=2, spacing=120)
    dates = np.asarray(panel.dates)
    monkeypatch.setattr(dm, "_load_meta", lambda: pd.DataFrame({"code": np.arange(600000, 600004)}))
    monkeypatch.setattr(main, "_trading_days_between", lambda start, end: 400)
    monkeypatch.setattr(dm, "load_panel", lambda **kwargs: panel)
    monkeypatch.setattr(config, "BACKTEST", config.BacktestParams(BOOTSTRAP_N=50, RANDOM_SEEDS=2))
    return paths, panel, int(dates[0]), int(dates[-1]) + 1


def test_backtest_robust_writes_all_report_files(backtest_env):
    """``backtest --robust`` 生成 §4.10 列出的全部报告文件。"""
    paths, _, start, end = backtest_env
    assert main.main(["backtest", "--start", str(start), "--end", str(end), "--robust"]) == 0
    out_dir = next(p for p in paths.report_dir.iterdir() if p.is_dir() and p.name.startswith("bt_"))
    for name in (
        "summary.json", "trades.csv", "equity.csv", "signals.csv", "shadow.csv", "regime.csv", "audit.json",
        "robustness.md",
    ):
        assert (out_dir / name).exists(), name
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["n_trades"] > 0 and "zero_share" in summary and "skipped" in summary
    audit = json.loads((out_dir / "audit.json").read_text(encoding="utf-8"))
    assert audit["ok"] is True
    assert "回测稳健性检验" in (out_dir / "robustness.md").read_text(encoding="utf-8")


def test_backtest_report_json_is_strict_when_summary_has_nan(paths):
    """报告里的 NaN / inf 写成 ``null``：0 笔交易时 ``fee_to_pnl_ratio``、Profit Factor 可能是 NaN / inf。"""
    res = SimpleNamespace(
        summary={"n_trades": 0, "fee_to_pnl_ratio": float("nan"), "profit_factor": float("inf")},
        audit={"ok": True, "note": float("-inf")},
        trades=pd.DataFrame(), equity=pd.DataFrame(), signals=pd.DataFrame(),
        shadow=pd.DataFrame(), regime=pd.DataFrame(), robustness=None,
    )
    out = main._write_backtest_report(res)
    summary_text = (out / "summary.json").read_text(encoding="utf-8")
    audit_text = (out / "audit.json").read_text(encoding="utf-8")
    for text in (summary_text, audit_text):
        assert "NaN" not in text and "Infinity" not in text
    payload = json.loads(summary_text)
    assert payload["fee_to_pnl_ratio"] is None and payload["n_trades"] == 0
    assert json.loads(audit_text)["note"] is None


def test_attach_holdings_adds_rows_and_ex_notes(paths, monkeypatch):
    """T19：``run_scan`` 的持仓挂载——读 holdings.csv、算离场提醒、查次日除权；失败时不影响扫描结果。"""
    panel, _ = staggered_vcp_panel(n_vcp=1, n_dummy=1)
    res = _fake_scan()
    code = int(panel.codes[0])
    row = {"code": code, "shares": 100, "entry_price": 10.0,
           "entry_date": int(panel.dates[0]), "stop": 5.0}
    monkeypatch.setattr(dm, "load_holdings", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(main, "load_names", lambda: {code: "测试股"})
    monkeypatch.setattr(dm, "next_day_ex_notes", lambda codes, next_day: {code: "每 10 股派 1.00 元"})
    out = main._attach_holdings(res, panel, 20240105)
    assert out.holdings and out.holdings[0]["status"] == "ok"
    assert out.holdings[0]["name"] == "测试股"
    assert out.holdings[0]["ex_note"] == "每 10 股派 1.00 元"
    monkeypatch.setattr(dm, "load_holdings", lambda *a, **k: [])
    assert main._attach_holdings(res, panel, 20240105) is res  # 没有持仓记录时原样返回
    monkeypatch.setattr(dm, "load_holdings", lambda *a, **k: [dict(row)])

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ve, "evaluate_holdings", boom)
    assert main._attach_holdings(res, panel, 20240105) is res  # 持仓提醒失败不影响推送


def test_backtest_refuses_when_memory_estimate_exceeds_limit(paths, monkeypatch, capsys):
    """内存估算超过 ``MAX_BT_MEM_MB``（默认 800MB）时拒绝运行（不加载面板）。"""
    loaded: list = []
    monkeypatch.setattr(dm, "_load_meta", lambda: pd.DataFrame({"code": np.arange(10000)}))
    monkeypatch.setattr(main, "_trading_days_between", lambda start, end: 1250)
    monkeypatch.setattr(dm, "load_panel", lambda **kwargs: loaded.append(1))
    assert main.estimate_backtest_mb(10000, 1250) > float(config.BACKTEST.MAX_BT_MEM_MB)
    assert main.main(["backtest", "--start", "20200101", "--end", "20260101"]) == 1
    assert loaded == []
    assert "拒绝运行" in capsys.readouterr().out


def test_backtest_memory_estimate_matches_design_budget():
    """§3.8：1,250 根 × 3,400 只的估算应低于 ``MAX_BT_MEM_MB`` 上限且高于 300MB。"""
    estimate = main.estimate_backtest_mb(3400, 1250)
    assert 300.0 < estimate < float(config.BACKTEST.MAX_BT_MEM_MB)


def _section(name: str, status: str, codes=()):
    """构造一个分节（候选股的 plan 只需有摘要用到的字段）。"""
    regime = ve.RegimeState(date=TRADING_DAY, mult=1.0, level="正常", reasons=[], metrics={})
    cands = [
        SimpleNamespace(
            code=code, name="", score=1.0, rs_pct=90.0, pattern=None, metrics={},
            plan=SimpleNamespace(trigger=10.0, buy_limit=10.1, stop=9.5, ref_shares=100),
        )
        for code in codes
    ]
    sec = ve.ScanSection(
        name=name, label=name, status=status, regime=regime, funnel={},
        candidates=cands, compact_list=[], rejects=[],
    )
    return sec, regime


def test_scan_digest_ignores_blocked_strategy_candidates():
    """§6.2：未通过验证的策略不推送，其候选股变化不影响摘要（避免没有意义的更正推送）。"""
    import dataclasses

    sec_a, regime = _section("vcp", "未通过", (600001,))
    sec_b, _ = _section("vcp", "未通过", (600002,))
    base = ve.ScanResult(
        date=TRADING_DAY, next_date=0, regime=regime, funnel={}, candidates=[], compact_list=[], rejects=[],
        sections=[sec_a],
    )
    assert main.scan_digest(base) == main.scan_digest(dataclasses.replace(base, sections=[sec_b]))
    ok_a, _ = _section("vcp", "通过", (600001,))
    ok_b, _ = _section("vcp", "通过", (600002,))
    left = dataclasses.replace(base, sections=[ok_a], candidates=ok_a.candidates)
    right = dataclasses.replace(base, sections=[ok_b], candidates=ok_b.candidates)
    assert main.scan_digest(left) != main.scan_digest(right)


def test_scan_digest_changes_with_candidates():
    """推送摘要随候选股 / 闸门变化（更正判断依赖它）。"""
    base = main.scan_digest(_fake_scan(mult=1.0))
    assert base == main.scan_digest(_fake_scan(mult=1.0))
    assert base != main.scan_digest(_fake_scan(mult=0.5))


def test_notify_test_command(monkeypatch, paths, capsys):
    """``notify-test`` 调用 send_markdown 并返回状态码。"""
    calls: list = []
    monkeypatch.setattr(nt, "send_markdown", lambda summary, md: calls.append(summary) or True)
    assert main.main(["notify-test"]) == 0
    assert calls == ["VCP 测试消息"]
    monkeypatch.setattr(nt, "send_markdown", lambda summary, md: False)
    assert main.main(["notify-test"]) == 1