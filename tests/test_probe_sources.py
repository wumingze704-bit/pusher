"""T07A 测试：``tools/probe_sources.py`` 的解析、统计、重试、异常隔离与决策（离线、用 fixture）。

fixture 说明：
- ``tests/fixtures/probe/tx_sample.txt``：东京服务器上抓到的腾讯真实响应（3 只股票，与 BaoStock 逐项核对过字段位置）；
- 新浪的解析用按“常见字段位置”构造的合成样本（东京服务器对新浪接口返回 403，没有真实样本）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import probe_sources as probe  # noqa: E402

import data_manager as dm  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "probe"
DAY = 20261225


def tx_text() -> str:
    return (FIXTURES / "tx_sample.txt").read_text(encoding="utf-8")


def sina_text(codes=("sh600000", "sz000001")) -> str:
    """按常见位置拼出的新浪响应（0 名称、1 今开、2 昨收、3 现价、4 最高、5 最低、8 量、9 额、30 日期、31 时间）。"""
    parts = ["浦发银行", "10.83", "10.81", "10.90", "11.00", "10.81", "10.90", "10.89", "40113771", "438503616.56"]
    parts += ["0"] * 20
    parts += ["2026-12-25", "15:00:00", "00"]
    row = ",".join(parts)
    return "\n".join(f'var hq_str_{code}="{row}";' for code in codes)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_tx_real_sample_fields_and_units():
    rows, stale = probe.parse_tx_text(tx_text(), DAY)
    assert stale == 0
    by_code = {row["code"]: row for row in rows}
    assert set(by_code) == {600000, 1, 600519}
    row = by_code[600000]
    # 与 BaoStock 的 2026-12-25 数据一致（10.83 / 11.00 / 10.81 / 10.90、成交量 401138 手、成交额 43850 万元）
    assert row["open"] == pytest.approx(10.83) and row["high"] == pytest.approx(11.00)
    assert row["low"] == pytest.approx(10.81) and row["close"] == pytest.approx(10.90)
    assert row["preclose"] == pytest.approx(10.81)
    assert row["volume"] == pytest.approx(401138 * 100.0)  # 手 → 股
    assert row["amount"] == pytest.approx(43850 * 10000.0)  # 万元 → 元
    assert row["ts"] == "20261225161455"
    assert by_code[600519]["close"] == pytest.approx(1531.49)


def test_bs_symbol_pads_code_before_choosing_exchange():
    """000681 / 000600 等深市代码补足 6 位后仍是 sz（缺陷修复的回归测试）。"""
    assert probe.bs_symbol(681) == "sz000681"
    assert probe.bs_symbol(600) == "sz000600"
    assert probe.bs_symbol(1) == "sz000001"
    assert probe.bs_symbol(600519) == "sh600519"


def test_parse_tx_rejects_stale_timestamp_and_non_main_board():
    rows, stale = probe.parse_tx_text(tx_text(), 20261224)  # 时间戳是 20261225 → 全部过期
    assert rows == [] and stale == 3
    text = tx_text() + '\nv_sz300001="1~特锐德~300001~20.00~19.00~19.50~1000~0~0~' + "~".join(["0"] * 20)
    text += "~20261225150001~0~0~20.50~18.90~20.00/1000/20000000~1000~2000~1~1~0~20.5~18.9~1~1~1"
    rows, _ = probe.parse_tx_text(text, DAY)
    assert all(row["code"] != 300001 for row in rows)  # 创业板不入池


def test_parse_sina_synthetic_sample():
    rows, stale = probe.parse_sina_text(sina_text(), DAY)
    assert stale == 0 and len(rows) == 2
    row = rows[0]
    assert row["code"] == 600000 and row["open"] == pytest.approx(10.83)
    assert row["preclose"] == pytest.approx(10.81) and row["close"] == pytest.approx(10.90)
    assert row["high"] == pytest.approx(11.00) and row["low"] == pytest.approx(10.81)
    assert row["volume"] == pytest.approx(40113771) and row["amount"] == pytest.approx(438503616.56)
    rows_old, stale_old = probe.parse_sina_text(sina_text(), 20261224)
    assert rows_old == [] and stale_old == 2


def test_frame_from_rows_matches_snapshot_columns_and_sorts():
    rows, _ = probe.parse_tx_text(tx_text(), DAY)
    frame = probe.frame_from_rows(rows, DAY)
    assert list(frame.columns) == list(dm.SNAPSHOT_COLUMNS)
    assert frame["code"].tolist() == sorted(frame["code"].tolist())
    assert frame["date"].eq(DAY).all() and frame["is_st"].eq(0).all()


# ---------------------------------------------------------------------------
# 统计与推算
# ---------------------------------------------------------------------------


def test_summarize_times_and_extrapolate():
    summary = probe.summarize_times([0.1] * 8 + [0.2, 0.5])
    assert summary["n"] == 10 and summary["median"] == pytest.approx(0.1)
    assert summary["p90"] == pytest.approx(0.23) and summary["max"] == pytest.approx(0.5)
    assert probe.summarize_times([])["median"] is None
    t = probe.extrapolate(0.15)
    assert t["per_code_s"] == pytest.approx(0.2)
    assert t["seconds"] == pytest.approx(3300 * 0.2) and t["minutes"] == pytest.approx(3300 * 0.2 / 60)


def test_web_source_available_thresholds():
    good = {
        "ok": True, "seconds": 30.0, "main_board_rows": 3200, "stale_rows": 0,
        "compare": {"ohlc_equal_ratio": 0.999},
    }
    assert probe.web_source_available(good)
    assert not probe.web_source_available({**good, "seconds": 121.0})
    assert not probe.web_source_available({**good, "main_board_rows": 2999})
    assert not probe.web_source_available({**good, "stale_rows": 5})
    assert not probe.web_source_available({**good, "compare": {"ohlc_equal_ratio": 0.998}})
    assert not probe.web_source_available({**good, "ok": False})
    assert not probe.web_source_available({"error": "boom"})
    assert not probe.web_source_available(None)


# ---------------------------------------------------------------------------
# pick_day：D 的确定与允许的时段
# ---------------------------------------------------------------------------


def _cal() -> dm.Calendar:
    return dm.Calendar(dates=np.array([20261224, 20261225, 20261228], dtype=np.int32))


def test_pick_day_rules():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Shanghai")
    cal = _cal()
    assert probe.pick_day(cal, datetime(2026, 12, 25, 18, 0, tzinfo=tz)) == 20261225  # 交易日 17:30 之后
    assert probe.pick_day(cal, datetime(2026, 12, 25, 9, 0, tzinfo=tz)) == 20261224  # 交易日 9:15 之前
    assert probe.pick_day(cal, datetime(2026, 12, 25, 10, 0, tzinfo=tz)) is None  # 盘中：不允许
    assert probe.pick_day(cal, datetime(2026, 12, 26, 12, 0, tzinfo=tz)) == 20261225  # 周六 → 上一个交易日
    tokyo = ZoneInfo("Asia/Tokyo")
    # 东京时间 00:30（北京时间 23:30）仍按北京时间的日期判断
    assert probe.pick_day(cal, datetime(2026, 12, 29, 0, 30, tzinfo=tokyo)) == 20261228


# ---------------------------------------------------------------------------
# 运行：重试（不真等）、异常隔离、SUMMARY.md
# ---------------------------------------------------------------------------


def _web_ok(seconds=20.0, rows=3200) -> dict:
    return {
        "ok": True, "seconds": seconds, "rows": rows, "main_board_rows": rows,
        "requests": 56, "n_failures": 0, "failures": [], "stale_rows": 0,
    }


def _bs_day(median=0.15, codes=50, failures=0) -> dict:
    return {
        "day": DAY, "codes": codes, "single": {"n": codes, "median": median, "p90": median, "max": median},
        "ten_day": {"n": codes, "median": median * 2, "p90": median * 2, "max": median * 2},
        "single_rows": codes, "ten_day_rows": codes * 10, "n_failures": failures, "failures": [],
        "relogins": 0, "requests": codes * 2, "seconds": 10.0,
        "extrapolate_day": probe.extrapolate(median), "extrapolate_reconcile": probe.extrapolate(median * 2),
    }


def test_web_retry_waits_five_minutes_and_records_both_attempts(monkeypatch):
    calls = {"n": 0}

    def fake(day, ctx, sample):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "error": "HTTP 403", "seconds": 0.5}
        return _web_ok(seconds=12.0)

    monkeypatch.setitem(probe.WEB_TESTS, "sina", fake)
    waits: list[float] = []
    out = probe.run_probe(["sina"], day=DAY, wait_fn=waits.append)
    result = out["sources"]["sina"]
    assert calls["n"] == 2 and waits == [probe.RETRY_WAIT_SECONDS] == [300.0]
    assert result["retried"] is True and len(result["attempts"]) == 2
    assert result["attempts"][0]["ok"] is False and result["ok"] is True
    assert result["seconds"] == 12.0  # 以最后一次为准


def test_one_failing_test_does_not_block_others(monkeypatch):
    def boom(day, ctx, sample):
        raise RuntimeError("东财挂了")

    monkeypatch.setitem(probe.WEB_TESTS, "em", boom)
    monkeypatch.setitem(probe.WEB_TESTS, "tx", lambda day, ctx, sample: _web_ok())
    out = probe.run_probe(["em", "tx"], day=DAY, retry=False)
    assert out["sources"]["em"]["ok"] is False and "东财挂了" in out["sources"]["em"]["error"]
    assert out["sources"]["tx"]["ok"] is True
    assert out["tests"] == ["em", "tx"]


def test_summary_md_and_save_probe(tmp_path):
    probe_data = {
        "started": "2026-12-25 20:30:00", "day": DAY, "sample": 50,
        "sources": {
            "em": {"ok": False, "error": "Push2RateLimitError", "seconds": 3.0, "requests": 1, "n_failures": 1, "rows": 0},
            "tx": {**_web_ok(seconds=25.0), "compare": {"n": 50, "ohlc_equal_ratio": 1.0, "volume_diff_median": 20.0,
                                                         "amount_rel_err_median": 0.00001}},
            "sina": {"ok": False, "error": "HTTP 403", "seconds": 0.4, "requests": 1, "n_failures": 1, "rows": 0},
        },
        "compare": {"sources": {"tx": {"n": 50, "ohlc_equal_ratio": 1.0}}},
        "bs_day": _bs_day(),
        "bs_parallel": {
            "single": {"seconds": 30.0, "n_failures": 0, "rows": 60},
            "by_workers": {"2": {"seconds": 16.0, "speedup": 1.88, "n_failures": 0},
                           "3": {"seconds": 11.0, "speedup": 2.73, "n_failures": 0}},
        },
    }
    paths = probe.save_probe(probe_data, out_dir=tmp_path, stamp="20261225_203000")
    assert paths["json"].name == "probe_20261225_203000.json"
    assert json.loads(paths["json"].read_text(encoding="utf-8"))["day"] == DAY
    summary = paths["summary"].read_text(encoding="utf-8")
    assert "| tx |" in summary and "bs_parallel" in summary and "§7 决策所需的数字" in summary
    assert json.loads(paths["json"].read_text(encoding="utf-8")) == json.loads(
        paths["json"].read_text(encoding="utf-8")
    )
    assert probe.load_latest_probe(tmp_path)["day"] == DAY



# ---------------------------------------------------------------------------
# decide：§7 两张表的每一行各有一个用例
# ---------------------------------------------------------------------------


def _probe_web(em=None, tx=None, sina=None, *, bs=None, parallel=None, compare=None) -> dict:
    sources = {}
    for name, item in (("em", em), ("tx", tx), ("sina", sina)):
        metrics = item if item is not None else {"ok": False, "error": "失败", "seconds": 1.0}
        if metrics.get("ok") and "compare" not in metrics:
            metrics = {**metrics, "compare": {"ohlc_equal_ratio": 1.0, "n": 50}}
        sources[name] = metrics
    return {
        "day": DAY, "sample": 50, "started": "2026-12-25 20:30:00", "sources": sources,
        "compare": {"sources": compare if compare is not None else {"tx": {"n": 50, "ohlc_equal_ratio": 1.0}}},
        "bs_day": bs if bs is not None else _bs_day(),
        "bs_parallel": parallel if parallel is not None else {
            "single": {"seconds": 30.0, "n_failures": 0, "rows": 60},
            "by_workers": {"2": {"seconds": 16.0, "speedup": 1.88, "n_failures": 0},
                           "3": {"seconds": 15.0, "speedup": 2.0, "n_failures": 0}},
        },
    }


def test_decide_at_least_one_web_source_available_sorts_chain_and_keeps_1630():
    d = probe.decide(_probe_web(em=_web_ok(), tx=_web_ok()))
    assert d["available_web"] == ["em", "tx"] and d["unavailable_web"] == ["sina"]
    assert d["snapshot_sources"] == ["em", "tx", "sina", "bs"]
    assert d["daily_hhmm"] == "16:30" and d["tokyo_hhmm"] == "17:30" and d["run_not_before"] == "15:30"
    assert "D5" not in d["steps"] and d["fatal"] is False


def test_decide_only_tx_available_puts_available_first_and_keeps_unavailable_after():
    d = probe.decide(_probe_web(tx=_web_ok()))
    assert d["snapshot_sources"] == ["tx", "em", "sina", "bs"]
    assert d["daily_hhmm"] == "16:30" and d["steps"] == ["D4", "D6"]


def test_decide_no_web_source_available_moves_daily_to_1815_and_step_d5():
    d = probe.decide(_probe_web())
    assert d["available_web"] == []
    assert d["snapshot_sources"] == ["em", "tx", "sina", "bs"]
    assert d["daily_hhmm"] == "18:15" and d["tokyo_hhmm"] == "19:15" and d["run_not_before"] == "18:15"
    assert d["steps"] == ["D4", "D5", "D6"]


def test_decide_bao_stock_all_failed_stops_implementation():
    d = probe.decide(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.1, codes=50, failures=50)))
    assert d["fatal"] is True and d["steps"] == [] and "停止实施" in d["message"]


def test_decide_table2_t_le_40_minutes_keeps_original_schedule():
    d = probe.decide(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.15)))  # T = 3,300 × 0.2 = 11 分钟
    assert d["T_minutes"] == pytest.approx(11.0, abs=0.1)
    assert (d["bs_workers"], d["reconcile_groups"], d["push_estimate"]) == (1, 1, False)
    assert d["tier"] == "T<=40min" and d["bs_sec_per_code"] == pytest.approx(0.2)


def test_decide_table2_boundary_at_40_minutes():
    inner = probe.decide(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.677)))  # 39.99 分钟
    outer = probe.decide(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.678)))  # 40.04 分钟
    assert inner["tier"] == "T<=40min" and inner["reconcile_groups"] == 1 and inner["push_estimate"] is False
    assert outer["tier"] == "40min<T<=3h" and outer["reconcile_groups"] == 5 and outer["push_estimate"] is True


def test_decide_table2_40min_to_3h_groups_5_and_push_estimate():
    d = probe.decide(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.7)))  # T = 41.25 分钟
    assert d["tier"] == "40min<T<=3h"
    assert (d["bs_workers"], d["reconcile_groups"], d["push_estimate"]) == (1, 5, True)


def test_decide_table2_over_3h_uses_3_workers_only_when_parallel_is_fast_enough():
    bs = _bs_day(median=4.0)  # T = 3300 × 4.05 = 222.75 分钟
    fast = {"single": {"seconds": 30.0, "n_failures": 0, "rows": 60},
            "by_workers": {"3": {"seconds": 11.0, "speedup": 2.73, "n_failures": 0}}}
    slow = {"single": {"seconds": 30.0, "n_failures": 0, "rows": 60},
            "by_workers": {"3": {"seconds": 14.0, "speedup": 2.1, "n_failures": 0}}}
    with_failures = {"single": {"seconds": 30.0, "n_failures": 0, "rows": 60},
                     "by_workers": {"3": {"seconds": 11.0, "speedup": 2.73, "n_failures": 1}}}
    assert probe.decide(_probe_web(tx=_web_ok(), bs=bs, parallel=fast))["bs_workers"] == 3
    assert probe.decide(_probe_web(tx=_web_ok(), bs=bs, parallel=slow))["bs_workers"] == 1
    assert probe.decide(_probe_web(tx=_web_ok(), bs=bs, parallel=with_failures))["bs_workers"] == 1
    d = probe.decide(_probe_web(tx=_web_ok(), bs=bs, parallel=slow))
    assert d["tier"] == "T>3h" and d["reconcile_groups"] == 5 and d["push_estimate"] is True


def test_decision_md_contains_tables_steps_and_parameters():
    probe_data = _probe_web(tx=_web_ok(seconds=25.0), bs=_bs_day(median=0.7))
    md = probe.decision_md(probe_data)
    assert "表 1：每日快照数据源链" in md and "表 2：BaoStock 调度" in md
    assert '`SNAPSHOT_SOURCES = ["tx", "em", "sina", "bs"]`' in md
    assert "北京时间 16:30" in md
    assert "`BS_SEC_PER_CODE` | 0.75" in md and "`RECONCILE_GROUPS` | 5" in md
    assert "D4, D6" in md
    fatal = probe.decision_md(_probe_web(tx=_web_ok(), bs=_bs_day(median=0.1, codes=50, failures=50)))
    assert "停止实施" in fatal and "无（停止实施）" in fatal

