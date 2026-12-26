"""T19 测试：持仓跟踪与离场提醒（``data/holdings.csv``、持仓区、时间止损到期日、次日除权）。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm
import notifier as nt
import vcp_engine as ve
from strategies.base import ExitSpec
from tests.helpers import make_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST


def holding(panel, entry_idx: int, price: float, stop: float, **extra) -> dict:
    """按面板的日期生成一行持仓。"""
    row = {
        "code": int(panel.codes[0]),
        "shares": 100,
        "entry_price": float(price),
        "entry_date": int(panel.dates[entry_idx]),
        "stop": float(stop),
    }
    row.update(extra)
    return row


def evaluate(panel, rows, **kwargs):
    return ve.evaluate_holdings(panel, rows, BP, SP, **kwargs)


# ---------------------------------------------------------------------------
# 持仓表（data/holdings.csv）
# ---------------------------------------------------------------------------


def test_load_holdings_reads_csv_and_ignores_comments(tmp_path):
    """正常读取：忽略注释与空行，可选列缺省取默认值。"""
    path = tmp_path / "holdings.csv"
    path.write_text(
        "# 注释行\n\n"
        "code,shares,entry_price,entry_date,stop,take_profit,strategy\n"
        "600000,100,10.00,20240102,9.50,,\n"
        "600001,200,20.00,20240102,18.00,26.00,fb_relay\n",
        encoding="utf-8",
    )
    rows = dm.load_holdings(path)
    assert [row["code"] for row in rows] == [600000, 600001]
    assert rows[0]["strategy"] == "vcp" and rows[0]["take_profit"] == 0.0
    assert rows[1]["shares"] == 200 and rows[1]["strategy"] == "fb_relay"


def test_load_holdings_missing_file_and_invalid_rows(tmp_path):
    """文件不存在返回空列表；字段不合法的行被跳过（不影响其他行）。"""
    assert dm.load_holdings(tmp_path / "none.csv") == []
    path = tmp_path / "holdings.csv"
    path.write_text(
        "code,shares,entry_price,entry_date,stop\n"
        "600000,150,10.00,20240102,9.50\n"
        "600001,100,-1.00,20240102,9.50\n"
        "600002,100,10.00,20240102,9.50\n",
        encoding="utf-8",
    )
    rows = dm.load_holdings(path)
    assert [row["code"] for row in rows] == [600002]


def test_load_holdings_rejects_missing_columns(tmp_path):
    """表头缺少必需列时忽略整个文件（返回空列表）。"""
    path = tmp_path / "holdings.csv"
    path.write_text("code,shares,entry_price\n600000,100,10.00\n", encoding="utf-8")
    assert dm.load_holdings(path) == []


def test_write_holdings_template_does_not_overwrite(tmp_path):
    """模板只在文件不存在时写入。"""
    path = tmp_path / "holdings.csv"
    assert dm.write_holdings_template(path) == path
    first = path.read_text(encoding="utf-8")
    path.write_text("code,shares,entry_price,entry_date,stop\n", encoding="utf-8")
    dm.write_holdings_template(path)
    assert "code,shares,entry_price,entry_date,stop" in first
    assert path.read_text(encoding="utf-8") == "code,shares,entry_price,entry_date,stop\n"


# ---------------------------------------------------------------------------
# 离场提醒（与 simulate_exit 共用同一套规则函数）
# ---------------------------------------------------------------------------


def test_breakeven_stop_moves_after_one_and_half_r():
    """收盘浮盈达到 1.5R 后，止损上移到保本价（含往返费用，向上取整到 0.01 元）。"""
    close = np.array([10.00, 10.30, 10.90, 11.00])
    panel = make_panel(close, open=close, high=close * 1.01, low=close * 0.995, listed_days=300)
    row = evaluate(panel, [holding(panel, 0, 10.00, 9.50)])[0]
    assert row["status"] == "ok"
    assert row["breakeven_moved"] is True
    assert row["stop"] == pytest.approx(10.11)  # 10.00 + 往返费用 11.04 元 / 100 股
    assert row["stop0"] == pytest.approx(9.50)
    assert row["should_sell"] is False and row["pending"] == ""


def test_close_break_on_entry_day_sells_next_open():
    """T+1 无法卖出且收盘跌破止损 → 次日开盘卖出（收盘破位）。"""
    close = np.array([10.00, 9.40, 9.60])
    panel = make_panel(
        close, open=np.array([10.00, 9.60, 9.55]), high=close * 1.01, low=close * 0.99, listed_days=300
    )
    row = evaluate(panel, [holding(panel, 1, 10.00, 9.50)])[0]
    assert row["should_sell"] is True
    assert row["exit_reason"] == "收盘破位"
    assert row["exit_date"] == int(panel.dates[2])
    assert row["exit_price"] == pytest.approx(9.55)


def test_pending_alert_before_next_day():
    """入场日就是面板最后一天：只给出「次日开盘卖出」的待执行提示。"""
    close = np.array([10.00, 9.40])
    panel = make_panel(close, open=close, high=close * 1.01, low=close * 0.99, listed_days=300)
    row = evaluate(panel, [holding(panel, 1, 10.00, 9.50)])[0]
    assert row["pending"] == "收盘破位"
    assert row["should_sell"] is True and row["exit_date"] == 0
    text = nt.format_holdings([row])
    assert "次日开盘卖出" in text and "收盘破位" in text


def test_intraday_stop_reports_should_have_sold():
    """盘中跌破止损 → 报告里给出「按规则应已离场」的日期、价格与原因。"""
    close = np.array([10.00, 10.20, 9.30, 9.60])
    panel = make_panel(
        close, open=np.array([10.00, 10.10, 9.60, 9.55]), high=close * 1.01, low=close * 0.99, listed_days=300
    )
    row = evaluate(panel, [holding(panel, 0, 10.00, 9.50)])[0]
    assert row["should_sell"] is True
    assert row["exit_reason"] == "止损"
    assert row["exit_date"] == int(panel.dates[2])
    assert row["exit_price"] <= 9.50


def test_ma_break_sets_next_open_sell():
    """收盘跌破 MA20 → 次日开盘卖出（与 simulate_exit 的均线离场同一条规则）。"""
    close = np.concatenate([np.linspace(10.0, 11.5, 22), np.array([10.6])])
    panel = make_panel(close, open=close, high=close * 1.01, low=close * 0.995, listed_days=300)
    row = evaluate(panel, [holding(panel, 0, 10.00, 8.00)])[0]
    assert row["tightened"] is False
    assert row["below_ma20"] is True
    assert row["pending"] == "跌破MA20"
    assert row["should_sell"] is True
    assert "低于 MA20" in nt.format_holdings([row])



def test_tighten_uses_ma10_after_twenty_percent_gain():
    """浮盈曾 ≥ 20% 之后改用 MA10：跌破 MA10 就是待执行的次日开盘卖出。"""
    close = np.concatenate([np.linspace(10.0, 12.8, 12), np.array([11.0])])
    panel = make_panel(close, open=close, high=close * 1.01, low=close * 0.995, listed_days=300)
    row = evaluate(panel, [holding(panel, 0, 10.00, 8.00)])[0]
    assert row["tightened"] is True
    assert row["pending"] == "跌破MA10"
    assert row["below_ma10"] is True


def test_time_stop_due_date_comes_from_strategy_exit_spec():
    """带时间止损的策略（fb_relay：持有 2 个交易日）给出到期日与剩余天数。"""
    close = np.full(10, 10.0)
    panel = make_panel(close, open=close, high=close * 1.005, low=close * 0.995, listed_days=300)
    row = evaluate(panel, [holding(panel, 2, 10.00, 9.40, strategy="fb_relay")])[0]
    assert row["status"] == "ok"
    assert row["time_stop_due"] == int(panel.dates[4])  # 入场日 2 + 2
    assert row["take_profit"] == pytest.approx(10.80)  # take_profit_pct = 0.08
    assert "时间止损" in nt.format_holdings([row])


def test_unknown_strategy_falls_back_to_vcp_with_note():
    """未知策略名按 VCP 的离场规格计算，并在提醒里附上说明。"""
    close = np.full(6, 10.0)
    panel = make_panel(close, open=close, high=close * 1.005, low=close * 0.995, listed_days=300)
    row = evaluate(panel, [holding(panel, 0, 10.00, 9.40, strategy="nope")])[0]
    assert row["status"] == "ok"
    assert any("未知策略 nope" in note for note in row["notes"])


def test_st_flag_marks_next_open_sell():
    """被 ST → 次日开盘卖出。"""
    close = np.full(5, 10.0)
    panel = make_panel(
        close, open=close, high=close * 1.005, low=close * 0.995,
        is_st=np.array([False, False, False, False, True]), listed_days=300,
    )
    row = evaluate(panel, [holding(panel, 0, 10.00, 8.00)])[0]
    assert row["is_st"] is True
    assert row["pending"] == "被ST"
    assert "已被 ST" in nt.format_holdings([row])


def test_unknown_code_and_bad_entry_date_report_status():
    """代码不在面板、入场日不是交易日时给出状态说明，不抛异常。"""
    close = np.full(5, 10.0)
    panel = make_panel(close, open=close, high=close * 1.005, low=close * 0.995, listed_days=300)
    rows = evaluate(
        panel,
        [
            {"code": 600999, "shares": 100, "entry_price": 10.0, "entry_date": int(panel.dates[0]), "stop": 9.5},
            {"code": int(panel.codes[0]), "shares": 100, "entry_price": 10.0, "entry_date": 20240101, "stop": 9.5},
        ],
    )
    assert rows[0]["status"] == "代码不在面板中"
    assert rows[1]["status"] == "入场日不在面板的交易日中"
    assert "状态：代码不在面板中" in nt.format_holdings(rows)


def test_ex_dividend_uses_actual_prices_via_g():
    """后复权价按 G 换算回实际价：除权后真实价格仍与止损价可比。"""
    # 第 3 天 10 送 10：实际价 20 → 10，后复权价连续（P^h = 实际价 × G）
    post = np.array([20.0, 20.0, 20.0, 20.4])
    g = np.array([1.0, 1.0, 2.0, 2.0])
    panel = make_panel(
        post, open=post, high=post * 1.01, low=post * 0.995, g=g,
        close_raw=np.array([2000, 2000, 1000, 1020], dtype=np.int32), listed_days=300,
    )
    row = evaluate(panel, [holding(panel, 0, 20.00, 9.50)])[0]
    assert row["status"] == "ok"
    assert row["last_close"] == pytest.approx(10.2, rel=1e-4)  # 实际价 = P^h / G
    assert row["should_sell"] is False


def test_exit_spec_default_used_when_strategy_missing():
    """``_holding_exit_spec``：已知策略用它的规格，未知策略退回 VCP 默认规格。"""
    spec, warn = ve._holding_exit_spec("fb_relay", BP)
    assert isinstance(spec, ExitSpec) and spec.time_stop_days == 2 and warn == ""
    fallback, warn2 = ve._holding_exit_spec("missing", BP)
    assert fallback == ve.default_exit(BP) and "未知策略" in warn2



# ---------------------------------------------------------------------------
# 次日除权（data_manager，查询失败时不抛异常）
# ---------------------------------------------------------------------------


def test_next_day_ex_notes_reports_cash_and_split(monkeypatch):
    """次日除权时给出「每 10 股派 … 元 / 送转 … 股」的说明。"""
    frame = pd.DataFrame({"dividOperateDate": ["2026-12-28", "2026-05-06"], "dividCashPsBeforeTax": [2.56, 0.0]})

    def fake_rows(code: int, years) -> pd.DataFrame:
        assert years[0] == 2026
        return frame

    monkeypatch.setattr(dm, "_dividend_rows", fake_rows)
    assert dm.next_day_ex_notes([600519], 20261228) == {600519: "每 10 股派 25.60 元"}
    assert dm.next_day_ex_notes([600519], 20261229) == {}
    assert dm.next_day_ex_notes([600519], 0) == {}


def test_next_day_ex_notes_reports_unknown_on_error(monkeypatch):
    """查询失败时写「未能确认」，不抛异常。"""

    def boom(code: int, years) -> pd.DataFrame:
        raise dm.DataSourceError("boom")

    monkeypatch.setattr(dm, "_dividend_rows", boom)
    assert "未能确认" in dm.next_day_ex_notes([600519], 20261228)[600519]


# ---------------------------------------------------------------------------
# 推送：持仓区（没有持仓时版式不变）
# ---------------------------------------------------------------------------


def test_format_holdings_empty_returns_blank_string():
    """没有持仓时不产生任何内容（既有 golden 版式逐字不变）。"""
    assert nt.format_holdings([]) == ""
    assert nt.format_holdings(None) == ""


def test_format_holdings_lists_stop_and_flags():
    """持仓段的文案：代码、股数、成本、止损、保本上移、止盈、次日除权。"""
    row = {
        "code": 600519, "name": "贵州茅台", "shares": 100, "entry_price": 1500.0, "entry_date": 20261218,
        "stop": 1511.0, "stop0": 1480.0, "breakeven_moved": True, "tightened": False, "take_profit": 1650.0,
        "status": "ok", "trail_ma": 20, "tight_ma": 10, "last_close": 1520.0, "pending": "",
        "below_ma20": False, "below_ma10": False, "is_st": False, "time_stop_due": 0,
        "time_stop_days_left": -1, "ex_note": "每 10 股派 25.60 元", "notes": [],
    }
    text = nt.format_holdings([row])
    assert text.startswith("### 持仓（holdings.csv）")
    assert "**600519 贵州茅台** · 100 股 · 成本 1500.00 · 入场 2026-12-18" in text
    assert "止损 ≤ **1511.00**（已上移保本，原 1480.00） · 止盈 ≥ 1650.00" in text
    assert "次日除权：每 10 股派 25.60 元" in text


def test_daily_report_adds_holdings_section_only_when_present():
    """每日报告在有持仓时多出「持仓」段，没有持仓时没有这一段。"""
    regime = ve.RegimeState(date=20261225, mult=1.0, level="正常", reasons=[], metrics={})
    base = dict(date=20261225, next_date=20261228, regime=regime, funnel={"eligible": 1},
                candidates=[], compact_list=[], rejects=[])
    rep = SimpleNamespace(date=20261225, source="tx", n_stocks=3000, ex_events=[])
    _, plain = nt.format_daily(rep, ve.ScanResult(**base))
    assert "持仓（holdings.csv）" not in plain
    row = {"code": 600519, "shares": 100, "entry_price": 1500.0, "entry_date": 20261218,
           "stop": 1480.0, "stop0": 1480.0, "status": "ok"}
    _, text = nt.format_daily(rep, ve.ScanResult(**base, holdings=[row]))
    assert "持仓（holdings.csv）" in text and "止损 ≤ **1480.00**" in text

