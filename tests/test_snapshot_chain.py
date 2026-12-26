"""T07A 测试：快照数据源链、腾讯适配器、BaoStock 就绪检查与分组对账（离线，mock）。

对应 DATA_PLAN D§4 / D§8 / D§10 的验收项。
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "probe"
DAY = 20261225


def tx_text() -> str:
    return (FIXTURES / "tx_sample.txt").read_text(encoding="utf-8")


def snapshot_frame(codes=(600000, 600001, 600002), day: int = DAY) -> pd.DataFrame:
    rows = []
    for code in codes:
        rows.append(
            {
                "code": code, "date": day, "name": "测试", "open": 10.0, "high": 10.3, "low": 9.9,
                "close": 10.2, "preclose": 10.0, "volume": 2000000.0, "amount": 20000000.0, "is_st": 0,
            }
        )
    frame = pd.DataFrame(rows)
    frame["date"] = frame["date"].astype("int32")
    return frame


# ---------------------------------------------------------------------------
# 腾讯适配器
# ---------------------------------------------------------------------------


def test_parse_tx_quotes_real_sample_fields_and_units():
    snap = dm.parse_tx_quotes(tx_text(), DAY)
    assert list(snap.columns) == list(dm.SNAPSHOT_COLUMNS)
    assert snap["code"].tolist() == [1, 600000, 600519]
    row = snap.loc[snap["code"] == 600000].iloc[0]
    assert (row["open"], row["high"], row["low"], row["close"]) == pytest.approx((10.83, 11.00, 10.81, 10.90))
    assert row["preclose"] == pytest.approx(10.81)
    assert row["volume"] == pytest.approx(401138 * 100.0)  # 手 → 股
    assert row["amount"] == pytest.approx(43850 * 10000.0)  # 万元 → 元
    assert int(row["date"]) == DAY and int(row["is_st"]) == 0


def test_parse_tx_quotes_stale_timestamp_raises():
    with pytest.raises(dm.DataIntegrityError, match="时间戳"):
        dm.parse_tx_quotes(tx_text(), 20261224)


def test_parse_tx_quotes_skips_non_main_board_and_suspended():
    lines = tx_text().splitlines()
    chi_next = (
        'v_sz300001="1~特锐德~300001~20.00~19.00~19.50~1000~0~0~' + "~".join(["0"] * 20)
        + '~20261225150001~0~0~20.50~18.90~20.00/1000/20000000~1000~2000~1~1~0~20.5~18.9~1~1~1";'
    )
    suspended = (
        'v_sh600010="1~包钢股份~600010~1.50~1.50~1.50~0~0~0~' + "~".join(["0"] * 20)
        + '~20261225150000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0";'
    )
    snap = dm.parse_tx_quotes("\n".join(lines + [chi_next, suspended]), DAY)
    assert 300001 not in snap["code"].tolist() and 600010 not in snap["code"].tolist()
    assert snap["code"].tolist() == [1, 600000, 600519]


def test_parse_tx_quotes_marks_st_by_name():
    text = tx_text().replace("浦发银行", "*ST测试")
    snap = dm.parse_tx_quotes(text, DAY)
    assert int(snap.loc[snap["code"] == 600000, "is_st"].iloc[0]) == 1


def test_quote_symbol_pads_code_before_choosing_exchange():
    """000681 等深市代码必须以 6 位补足后再判断交易所（否则被误当成 sh000681 指数）。"""
    assert dm._quote_symbol(681) == "sz000681"
    assert dm._quote_symbol(600) == "sz000600"
    assert dm._quote_symbol(1) == "sz000001"
    assert dm._quote_symbol(2019) == "sz002019"
    assert dm._quote_symbol(600519) == "sh600519"
    assert dm._quote_symbol(688981) == "sh688981"


def test_fetch_snapshot_tx_requests_batches_with_interval(monkeypatch):
    calls: list[str] = []
    sleeps: list[float] = []

    def fake_get(url, headers=None):
        calls.append(url)
        return SimpleNamespace(text=tx_text(), status_code=200, encoding=None)

    monkeypatch.setattr(dm, "_http_get_checked", fake_get)
    monkeypatch.setattr(dm, "_sleep", sleeps.append)
    monkeypatch.setattr(dm, "_active_codes", lambda meta, start, end: [600000, 1, 600519, 300001])
    monkeypatch.setattr(config, "TX_BATCH", 2)
    monkeypatch.setattr(config, "TX_INTERVAL", 0.5)

    snap = dm.fetch_snapshot_tx(DAY)

    assert len(calls) == 2 and all(url.startswith("https://qt.gtimg.cn/q=") for url in calls)
    assert "sh600000" in calls[0] and "sz000001" in calls[0]
    assert sleeps == [0.5]  # 批次之间只等一次
    assert snap["code"].tolist() == [1, 600000, 600519]  # 300001 不在腾讯响应里


def test_http_get_checked_retries_then_raises(monkeypatch):
    attempts: list[int] = []

    def boom(url, headers=None, timeout=None):
        attempts.append(1)
        raise TimeoutError("timeout")

    monkeypatch.setattr(dm.requests, "get", boom)
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)
    with pytest.raises(dm.DataSourceError, match="HTTP 请求失败"):
        dm._http_get_checked("https://example.invalid/x")
    assert len(attempts) == int(config.RETRIES) + 1


# ---------------------------------------------------------------------------
# 数据源链 fallback（D§8 验收）
# ---------------------------------------------------------------------------


def _fail(today):
    raise dm.DataSourceError("没有配置")


def _chain(monkeypatch, sources, *, em=None, tx=None, sina=None, bs=None):
    """把数据源链设为 ``sources``，并用给定替身替换各适配器/校验。"""
    monkeypatch.setattr(config, "SNAPSHOT_SOURCES", tuple(sources))
    monkeypatch.setattr(dm, "validate_snapshot", lambda snap, last: [])
    for name, func in (("em", em), ("tx", tx), ("sina", sina)):
        monkeypatch.setattr(dm, f"fetch_snapshot_{name}", func if func is not None else _fail, raising=False)
    if bs is not None:
        monkeypatch.setattr(dm, "_bs_snapshot_rows", lambda day, warnings: bs)
    else:
        monkeypatch.setattr(dm, "_bs_snapshot_rows", lambda day, warnings: _fail(day))


def test_fetch_snapshot_uses_second_source_when_first_fails(monkeypatch):
    def em_fail(today):
        raise dm.DataSourceError("东财限流")

    _chain(monkeypatch, ["em", "tx", "sina", "bs"], em=em_fail, tx=lambda today: snapshot_frame())
    warnings: list[str] = []
    frame, source = dm.fetch_snapshot(DAY, warnings)
    assert source == "tx" and len(frame) == 3
    assert any("数据源：tx" in text for text in warnings)


def test_fetch_snapshot_skips_source_returning_stale_data(monkeypatch):
    """第二个源返回旧数据（validate_snapshot 抛 DataIntegrityError）→ 使用第三个源。"""

    def validate(snap, last):
        if len(snap) == 3:
            raise dm.DataIntegrityError("快照疑似旧数据")
        return []

    _chain(monkeypatch, ["tx", "em", "bs"], tx=lambda today: snapshot_frame(),
           em=lambda today: snapshot_frame(codes=(600000, 600001)))
    monkeypatch.setattr(dm, "validate_snapshot", validate)
    frame, source = dm.fetch_snapshot(DAY)
    assert source == "em" and frame["code"].tolist() == [600000, 600001]


def test_fetch_snapshot_falls_back_to_baostock(monkeypatch):
    """网页源全部失败 → 使用 BaoStock。"""
    _chain(monkeypatch, ["tx", "em", "sina", "bs"], bs=snapshot_frame())
    frame, source = dm.fetch_snapshot(DAY)
    assert source == "bs" and len(frame) == 3


def test_fetch_snapshot_raises_when_all_sources_fail(monkeypatch):
    _chain(monkeypatch, ["em", "tx", "sina", "bs"])
    with pytest.raises(dm.DataSourceError, match="所有快照数据源都失败"):
        dm.fetch_snapshot(DAY)


def test_fetch_snapshot_skips_source_without_adapter(monkeypatch):
    _chain(monkeypatch, ["sina", "tx", "bs"], tx=lambda today: snapshot_frame())
    frame, source = dm.fetch_snapshot(DAY)
    assert source == "tx"


# ---------------------------------------------------------------------------
# BaoStock 就绪检查与耗时估算（D§10）
# ---------------------------------------------------------------------------


def test_bs_wait_ready_waits_then_returns_true(monkeypatch):
    ratios = iter([0.5, 0.9, 0.99])
    sleeps: list[float] = []
    monkeypatch.setattr(dm, "_bs_ready_codes", lambda day, n: [600000] * n)
    monkeypatch.setattr(dm, "_bs_ready_ratio", lambda codes, day: next(ratios))
    monkeypatch.setattr(dm, "_sleep", sleeps.append)
    monkeypatch.setattr(dm, "_now_hhmm", lambda: "18:30")

    assert dm.bs_wait_ready(DAY) is True
    assert sleeps == [float(config.BS_READY_RETRY_MIN) * 60.0] * 2


def test_bs_wait_ready_returns_false_at_deadline(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(dm, "_bs_ready_codes", lambda day, n: [600000] * n)
    monkeypatch.setattr(dm, "_bs_ready_ratio", lambda codes, day: 0.5)
    monkeypatch.setattr(dm, "_sleep", sleeps.append)
    monkeypatch.setattr(dm, "_now_hhmm", lambda: str(config.BS_READY_DEADLINE))

    assert dm.bs_wait_ready(DAY) is False
    assert sleeps == []


def test_bs_wait_ready_returns_immediately_when_ready(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(dm, "_bs_ready_codes", lambda day, n: [600000] * n)
    monkeypatch.setattr(dm, "_bs_ready_ratio", lambda codes, day: 1.0)
    monkeypatch.setattr(dm, "_sleep", sleeps.append)
    monkeypatch.setattr(dm, "_now_hhmm", lambda: "18:30")

    assert dm.bs_wait_ready(DAY) is True and sleeps == []


def test_estimate_bs_minutes_matches_bs_sec_per_code():
    assert dm.estimate_bs_minutes(3300) == pytest.approx(3300 * config.BS_SEC_PER_CODE / 60.0)


def test_bs_snapshot_rows_pushes_estimate_only_when_over_threshold(monkeypatch):
    notified: list[float] = []
    monkeypatch.setattr(dm, "bs_wait_ready", lambda day: True)
    monkeypatch.setattr(dm, "_active_codes", lambda meta, start, end: [600000] * 4000)
    monkeypatch.setattr(dm, "_notify_bs_estimate", notified.append)
    monkeypatch.setattr(dm, "_today_rows", lambda today, source, warnings: snapshot_frame())
    monkeypatch.setattr(config, "BS_PUSH_MINUTES", 0.001)

    dm._bs_snapshot_rows(DAY, [])
    assert len(notified) == 1 and notified[0] == pytest.approx(dm.estimate_bs_minutes(4000))

    notified.clear()
    monkeypatch.setattr(config, "BS_PUSH_MINUTES", 1e9)
    dm._bs_snapshot_rows(DAY, [])
    assert notified == []


def test_bs_snapshot_rows_raises_when_not_ready(monkeypatch):
    monkeypatch.setattr(dm, "bs_wait_ready", lambda day: False)
    with pytest.raises(dm.DataSourceError, match="仍未就绪"):
        dm._bs_snapshot_rows(DAY, [])


# ---------------------------------------------------------------------------
# 分组对账（D§10）
# ---------------------------------------------------------------------------


def test_group_codes_covers_all_without_overlap(monkeypatch):
    codes = list(range(600000, 600050)) + list(range(1, 40))
    monkeypatch.setattr(config, "RECONCILE_GROUPS", 5)
    groups = [dm.group_codes(codes, g, 5) for g in range(5)]
    flat = [code for group in groups for code in group]
    assert sorted(flat) == sorted(codes) and len(flat) == len(set(flat))
    assert all(all(code % 5 == g for code in group) for g, group in enumerate(groups))
    monkeypatch.setattr(config, "RECONCILE_GROUPS", 1)
    assert dm.group_codes(codes, 0, 1) == codes


def test_reconcile_group_rotates_by_day(monkeypatch):
    monkeypatch.setattr(config, "RECONCILE_GROUPS", 5)
    assert dm.reconcile_group(20261225) == (20261225 % 5, 5)
    assert {dm.reconcile_group(20261222 + i)[0] for i in range(5)} == {0, 1, 2, 3, 4}
    monkeypatch.setattr(config, "RECONCILE_GROUPS", 1)
    assert dm.reconcile_group(20261225) == (0, 1)
