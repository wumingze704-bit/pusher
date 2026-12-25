"""T08 测试：每日抽检 ``daily_sample_check`` 与周六全量对账 ``reconcile``（§3.6，mock BaoStock）。"""

from __future__ import annotations

import dataclasses
import socket
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm
from tests.helpers import synth_dates
from tests.test_daily_update import RAW_FIELDS, BarsSource, _FakeBs, _Result, bar_frame, use_bs

DAYS = synth_dates(20)  # 2024-01-02 起 20 个交易日
PREV = int(DAYS[15])
TODAY = int(DAYS[16])
CODES = list(range(600000, 600060))  # 60 只，方便把不一致比例控制在 5% 以内
SMALL = CODES[:3]
FIRST_SATURDAY = 20240106  # 2024-01 的第一个周六
SECOND_SATURDAY = 20240113


def bs_rows(frame: pd.DataFrame, code: int) -> list[list[str]]:
    """标准列（元 / 股）→ BaoStock 原始字符串行（用于 mock ``query_history_k_data_plus``）。"""
    bs_code = dm.to_bs_code(code)
    rows = []
    for row in frame.itertuples(index=False):
        day = int(row.date)
        text = f"{day // 10000}-{day // 100 % 100:02d}-{day % 100:02d}"
        rows.append(
            [
                text, bs_code, f"{row.open:.4f}", f"{row.high:.4f}", f"{row.low:.4f}", f"{row.close:.4f}",
                f"{row.preclose:.4f}", str(int(row.volume)), f"{row.amount:.4f}", "1", str(int(row.is_st)),
            ]
        )
    return rows


def write_db(codes, days, modify=None) -> dict[int, pd.DataFrame]:
    """写入基础库并返回每只股票的标准列 DataFrame；``modify(frame, code)`` 可改动行。"""
    frames = {}
    tables = []
    for code in codes:
        frame = bar_frame(code, days)
        if modify is not None:
            frame = modify(frame, code)
        frames[code] = frame
        tables.append(dm.normalize_bars(frame))
    dm.write_daily(dm._concat_daily_tables(tables))
    dm.write_gbase(pd.DataFrame({"code": np.array(list(codes), np.int32), "g_base": np.ones(len(codes))}))
    return frames


def rows_for(frames: dict[int, pd.DataFrame], codes=None, edit=None) -> dict[int, list]:
    """把库中行转成 BaoStock 原始行；``edit(frame, code) -> frame`` 可注入不一致。"""
    out = {}
    for code in (codes or list(frames)):
        frame = frames[code].copy()
        if edit is not None:
            frame = edit(frame, code)
        out[code] = bs_rows(frame, code)
    return out


class _FilterSource(BarsSource):
    """按请求的 ``start_date .. end_date`` 过滤原始行（真实 BaoStock 只返回区间内的行）。"""

    def __call__(self, bs_code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        code = dm.parse_bs_code(bs_code)
        self.calls.append((code, str(adjustflag), str(start_date), str(end_date)))
        start = str(start_date)
        end = str(end_date or start_date)
        rows = self.rows_by_code.get(code, [])
        return _Result(RAW_FIELDS, [row for row in rows if start <= str(row[0]) <= end])


def use_filtered(monkeypatch, rows_by_code) -> _FilterSource:
    """把 BaoStock 换成按区间过滤的替身（记录每次请求）。"""
    source = _FilterSource(rows_by_code)
    monkeypatch.setattr(dm, "bs", _FakeBs(source))
    return source


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    prev_timeout = socket.getdefaulttimeout()
    dm.reset_bs_stats()
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)
    monkeypatch.setattr(config, "BS_MIN_INTERVAL", 0.0)
    yield
    dm.reset_bs_stats()
    socket.setdefaulttimeout(prev_timeout)


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


@pytest.fixture
def cal(temp_paths):
    calendar = dm.Calendar(dates=DAYS)
    dm._save_calendar(calendar)
    return calendar


def make_meta(codes):
    return pd.DataFrame(
        {
            "code": np.array(list(codes), dtype=np.int32),
            "name": ["测试"] * len(codes),
            "ipo_date": np.zeros(len(codes), dtype=np.int32),
            "out_date": np.zeros(len(codes), dtype=np.int32),
            "updated": np.full(len(codes), 20240101, dtype=np.int32),
        }
    )


@pytest.fixture
def env(monkeypatch, temp_paths, cal):
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: cal)
    monkeypatch.setattr(dm, "_load_meta", lambda: make_meta(CODES))
    monkeypatch.setattr(config, "STRATEGY", dataclasses.replace(config.STRATEGY, SAMPLE_CHECK_N=200))
    return SimpleNamespace(paths=temp_paths, cal=cal)


# ---------------------------------------------------------------------------
# 抽样
# ---------------------------------------------------------------------------


def test_sample_codes_deterministic_and_includes_ex_and_resumed(env, monkeypatch):
    """抽样 = 当天除权 + 当天复牌 + 随机 N 只；同一天多次运行抽到相同的股票。"""
    monkeypatch.setattr(config, "STRATEGY", dataclasses.replace(config.STRATEGY, SAMPLE_CHECK_N=5))
    meta = make_meta(CODES)
    first = dm._sample_codes(TODAY, [600051], [600050], meta, env.cal)
    again = dm._sample_codes(TODAY, [600051], [600050], meta, env.cal)
    assert first == again
    assert {600050, 600051} <= set(first)
    assert len(first) <= 7  # 随机 5 只 + 除权/复牌各 1 只（可能重叠）
    other_day = dm._sample_codes(TODAY + 1, [600051], [600050], meta, env.cal)
    assert other_day != first  # 种子随日期变化


# ---------------------------------------------------------------------------
# 每日抽检
# ---------------------------------------------------------------------------


def test_sample_check_ok_without_mismatch(env, monkeypatch):
    """库中数据与 BaoStock 一致 → 不一致 0 行、不覆盖、不触发系统性问题。"""
    frames = write_db(CODES, [PREV, TODAY])
    source = use_filtered(monkeypatch, rows_for(frames))

    result = dm.daily_sample_check(TODAY, None)

    assert result["check_date"] == TODAY and result["codes"] == 60
    assert result["rows"] == 60 and result["mismatch_rows"] == 0 and result["ratio"] == 0.0
    assert result["systemic"] is False and result["replaced"] == 0 and result["details"] == []
    assert [call[0] for call in source.calls] == CODES
    assert all(call[2] == dm._fmt_date(TODAY) and call[3] == dm._fmt_date(TODAY) for call in source.calls)


def test_sample_check_overwrites_mismatched_close_with_baostock(env, monkeypatch):
    """2 只股票 close 不一致（2/60 = 3.3% ≤ 5%）→ 以 BaoStock 为准覆盖，返回修正明细。"""
    frames = write_db(CODES, [PREV, TODAY])
    truth = {}
    for code in (600000, 600001):
        frame = frames[code].copy()
        frame.loc[frame.index[-1], "close"] += 0.01
        truth[code] = frame
    rows = rows_for(frames)
    for code, frame in truth.items():
        rows[code] = bs_rows(frame, code)
    use_filtered(monkeypatch, rows)

    result = dm.daily_sample_check(TODAY, None)

    assert result["mismatch_rows"] == 2 and result["systemic"] is False
    assert result["ratio"] == pytest.approx(2 / 60, abs=1e-6)
    assert {item["code"] for item in result["details"]} == {600000, 600001}
    assert all(item["reason"] == "close 不一致" for item in result["details"])
    assert result["replaced"] == 60  # 以 BaoStock 为准覆盖入库
    stored = pd.read_parquet(config.PATHS.daily_file)
    fixed = int(stored.loc[(stored["code"] == 600000) & (stored["date"] == TODAY), "close"].iloc[0])
    assert fixed == int(dm._to_cents(np.array([float(truth[600000]["close"].iloc[-1])]))[0])


def test_sample_check_volume_and_amount_tolerances(env, monkeypatch):
    """volume 差 99 股视为一致、差 1,000 股且超过 0.1% 视为不一致；amount 相对误差 > 0.5% 不一致。"""
    frames = write_db(CODES, [PREV, TODAY])
    rows = rows_for(frames)
    rows[600000] = bs_rows(frames[600000].assign(volume=frames[600000]["volume"] + 99), 600000)
    rows[600001] = bs_rows(frames[600001].assign(volume=frames[600001]["volume"] + 1000), 600001)
    rows[600002] = bs_rows(frames[600002].assign(amount=frames[600002]["amount"] * 1.01), 600002)
    use_filtered(monkeypatch, rows)

    result = dm.daily_sample_check(TODAY, None)

    assert result["mismatch_rows"] == 2
    assert {item["code"]: item["reason"] for item in result["details"]} == {
        600001: "volume 不一致",
        600002: "amount 不一致",
    }


def test_sample_check_falls_back_to_prev_day_when_today_not_ready(env, monkeypatch):
    """BaoStock 当天数据未就绪（返回 0 行）→ 改查上一个交易日并记录警告。"""
    frames = write_db(CODES, [PREV, TODAY])
    only_prev = rows_for(frames, edit=lambda frame, code: frame.loc[frame["date"] == PREV])
    source = use_filtered(monkeypatch, only_prev)

    result = dm.daily_sample_check(TODAY, None)

    assert result["check_date"] == PREV
    assert result["mismatch_rows"] == 0 and result["systemic"] is False
    assert any("未就绪" in item and str(PREV) in item for item in result["warnings"])
    # 每只股票请求两次：先今天（0 行），再上一个交易日
    assert len(source.calls) == 2 * len(CODES)
    assert [call[2] for call in source.calls[: len(CODES)]] == [dm._fmt_date(TODAY)] * len(CODES)
    assert [call[2] for call in source.calls[len(CODES) :]] == [dm._fmt_date(PREV)] * len(CODES)


def test_sample_check_systemic_mismatch_refetches_market_day(env, monkeypatch):
    """库中 4/60 只股票的 close 被改错（6.7% > 5%）→ 系统性问题，重拉全市场当天数据。"""
    broken = {600000, 600001, 600002, 600004}

    def corrupt(frame, code):
        if code not in broken:
            return frame
        out = frame.copy()
        out.loc[out.index[-1], "close"] += 0.05
        return out

    write_db(CODES, [PREV, TODAY], modify=corrupt)
    truth = {code: bar_frame(code, [PREV, TODAY]) for code in CODES}
    use_filtered(monkeypatch, rows_for(truth))

    result = dm.daily_sample_check(TODAY, None)

    assert result["mismatch_rows"] == 4 and result["systemic"] is True
    assert result["ratio"] > 0.05
    assert any("重拉全市场" in item for item in result["warnings"])
    stored = pd.read_parquet(config.PATHS.daily_file)
    today_rows = stored.loc[stored["date"] == TODAY]
    for code in broken:
        got = int(today_rows.loc[today_rows["code"] == code, "close"].iloc[0])
        want = int(dm._to_cents(np.array([float(truth[code]["close"].iloc[-1])]))[0])
        assert got == want


# ---------------------------------------------------------------------------
# 周六全量对账
# ---------------------------------------------------------------------------


def _db_with_gaps(codes, days) -> dict[int, pd.DataFrame]:
    """写库：600000/600001 缺对账窗口最后一天，600002 该日 close 错 0.05 元，其余一致。"""

    def edit(frame, code):
        out = frame.copy()
        if code in (600000, 600001):
            out = out.loc[out["date"] != DAYS[3]]
        elif code == 600002:
            out.loc[out["date"] == DAYS[3], "close"] += 0.05
        return out

    return write_db(codes, days, modify=edit)


def test_reconcile_fills_fixes_and_runs_crosscheck_only_first_saturday(env, monkeypatch):
    """reconcile 补齐缺失行、修正不一致行；每月第一个周六才执行跨源核对。"""
    days = list(DAYS)
    truth = {code: bar_frame(code, days) for code in CODES}
    _db_with_gaps(CODES, days)
    use_filtered(monkeypatch, rows_for(truth))
    cross_calls: list[int] = []
    monkeypatch.setattr(dm, "cross_check", lambda n: cross_calls.append(int(n)) or {"ok": True, "n_codes": int(n)})
    monkeypatch.setattr(dm, "_today", lambda: FIRST_SATURDAY)

    result = dm.reconcile(days=3)

    assert result["fixed"] == 1 and result["filled"] == 2 and result["ours_only"] == 0
    assert cross_calls == [int(config.STRATEGY.CROSS_CHECK_N)]
    assert result["cross_check"] == {"ok": True, "n_codes": int(config.STRATEGY.CROSS_CHECK_N)}
    state = dm.load_state()
    assert state["last_reconcile_date"] == FIRST_SATURDAY
    assert state["last_crosscheck_month"] == str(FIRST_SATURDAY // 100)
    stored = pd.read_parquet(config.PATHS.daily_file)
    for code in CODES:
        want = len(truth[code])
        assert int((stored["code"] == code).sum()) == want
    got = int(stored.loc[(stored["code"] == 600002) & (stored["date"] == DAYS[3]), "close"].iloc[0])
    want = int(dm._to_cents(np.array([float(truth[600002].loc[truth[600002]["date"] == DAYS[3], "close"].iloc[0])]))[0])
    assert got == want


def test_reconcile_skips_crosscheck_on_other_saturdays(env, monkeypatch):
    """不是每月第一个周六时不执行跨源核对，last_crosscheck_month 不变。"""
    days = list(DAYS)
    write_db(CODES, days)
    use_filtered(monkeypatch, rows_for({code: bar_frame(code, days) for code in CODES}))
    cross_calls: list[int] = []
    monkeypatch.setattr(dm, "cross_check", lambda n: cross_calls.append(int(n)) or {"ok": True})
    state = dm.load_state()
    state["last_crosscheck_month"] = "202312"
    dm.save_state(state)
    monkeypatch.setattr(dm, "_today", lambda: SECOND_SATURDAY)

    result = dm.reconcile(days=3)

    assert cross_calls == [] and result["cross_check"] is None
    assert result["fixed"] == 0 and result["filled"] == 0
    state = dm.load_state()
    assert state["last_reconcile_date"] == SECOND_SATURDAY
    assert state["last_crosscheck_month"] == "202312"
