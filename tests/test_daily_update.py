"""T07 测试：每日增量更新 ``daily_update``（mock 东财快照 / BaoStock，使用临时目录）。

覆盖：追加 1 天与幂等、全市场缺口回补、单只缺口（复牌）回补、除权检测与复权面板连续性、
r 越界进 pending_verify 并用 BaoStock 重拉校正、删除过期数据后 G 不变、快照校验失败不写库、
``source="bs"`` 补跑、pending_verify 上限 50。
"""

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

RAW_FIELDS = dm.BS_DAILY_FIELDS.split(",")
DAYS = synth_dates(20)  # 20 个连续交易日（2024-01-02 起）
BASE_DAYS = DAYS[:16]  # 库中已有 16 个交易日（最后一个 = PREV）
TODAY = int(DAYS[16])
PREV = int(DAYS[15])
CODES = [600000, 600001, 600002]


# ---------------------------------------------------------------------------
# 测试替身（BaoStock / 快照 / 基础库）
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, fields, rows, error_code="0", error_msg=""):
        self.fields = list(fields)
        self._rows = [list(row) for row in rows]
        self.error_code = error_code
        self.error_msg = error_msg
        self._idx = 0

    def next(self) -> bool:
        return self._idx < len(self._rows)

    def get_row_data(self):
        row = self._rows[self._idx]
        self._idx += 1
        return row


class BarsSource:
    """按代码返回 BaoStock 原始字符串行，并记录每次请求的 (code, adjustflag, start, end)。"""

    def __init__(self, rows_by_code: dict[int, list]):
        self.rows_by_code = rows_by_code
        self.calls: list[tuple[int, str, str, str]] = []

    def __call__(self, bs_code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        code = dm.parse_bs_code(bs_code)
        self.calls.append((code, str(adjustflag), str(start_date), str(end_date)))
        return _Result(RAW_FIELDS, self.rows_by_code.get(code, []))


class _FakeBs:
    def __init__(self, source: BarsSource):
        self.source = source

    def login(self):
        return SimpleNamespace(error_code="0", error_msg="")

    def logout(self):
        return SimpleNamespace(error_code="0", error_msg="")

    def query_history_k_data_plus(self, code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        return self.source(code, fields, start_date, end_date, frequency, adjustflag)


def make_rows(code: int, days, start_price_c: int = 1000, is_st: int = 0) -> list[list[str]]:
    """生成 BaoStock 原始字符串行（无除权：preclose = 前收盘，价格每根 +0.10 元）。"""
    bs_code = dm.to_bs_code(code)
    rows: list[list[str]] = []
    close_c = int(start_price_c)
    for day in days:
        text = f"{int(day) // 10000}-{int(day) // 100 % 100:02d}-{int(day) % 100:02d}"
        open_c = close_c
        close_c = open_c + 10
        rows.append(
            [
                text, bs_code, f"{open_c / 100:.4f}", f"{(close_c + 5) / 100:.4f}", f"{(open_c - 5) / 100:.4f}",
                f"{close_c / 100:.4f}", f"{open_c / 100:.4f}", "10000", f"{10000 * (open_c + close_c) / 200:.4f}",
                "1", str(is_st),
            ]
        )
    return rows


def bar_frame(code: int, days, start_c: int = 1000, ex_at: int | None = None, ratio: float = 2.0) -> pd.DataFrame:
    """标准列（元）的日线 DataFrame；``ex_at``（下标）处按 ``ratio`` 除权（preclose = 前收盘 / ratio）。"""
    rows = []
    close_c = int(start_c)
    for i, day in enumerate(days):
        pre_c = close_c
        if ex_at is not None and i == ex_at:
            pre_c = int(round(close_c / ratio))
        close_c = pre_c + 10
        rows.append(
            {
                "code": code, "date": int(day), "open": pre_c / 100, "high": (close_c + 5) / 100,
                "low": (pre_c - 5) / 100, "close": close_c / 100, "preclose": pre_c / 100,
                "volume": 10000.0, "amount": 100000.0, "is_st": 0,
            }
        )
    return pd.DataFrame(rows)


def write_base_db(codes=CODES, days=BASE_DAYS, start_c: int = 1000, ex_at: int | None = None, skip=None):
    """写入基础库（daily + g_base 全 1）；``skip`` 为 ``{code: 少写的天数}``。"""
    tables = []
    for code in codes:
        skip_days = int((skip or {}).get(code, 0))
        picked = list(days)[: len(days) - skip_days] if skip_days else list(days)
        tables.append(dm.normalize_bars(bar_frame(code, picked, start_c, ex_at=ex_at)))
    table = dm._concat_daily_tables(tables)
    dm.write_daily(table)
    dm.write_gbase(pd.DataFrame({"code": np.array(codes, np.int32), "g_base": np.ones(len(codes))}))
    return table


def snapshot(rows) -> pd.DataFrame:
    """把若干字典组成快照 DataFrame（标准列 + name）。"""
    frame = pd.DataFrame(rows)
    frame["date"] = frame["date"].astype("int32")
    return frame


def snap_row(code: int, day: int, close: float, preclose: float, volume: float = 20000.0, name: str = "测试") -> dict:
    return {
        "code": code, "date": int(day), "name": name, "open": close, "high": close + 0.05, "low": close - 0.05,
        "close": close, "preclose": preclose, "volume": volume, "amount": volume * close, "is_st": 0,
    }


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


@pytest.fixture
def meta():
    return pd.DataFrame(
        {
            "code": np.array(CODES, dtype=np.int32),
            "name": ["甲", "乙", "丙"],
            "ipo_date": np.zeros(len(CODES), dtype=np.int32),
            "out_date": np.zeros(len(CODES), dtype=np.int32),
            "updated": np.full(len(CODES), 20240101, dtype=np.int32),
        }
    )


@pytest.fixture
def env(monkeypatch, temp_paths, cal, meta):
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: cal)
    monkeypatch.setattr(dm, "_load_meta", lambda: meta)
    return SimpleNamespace(paths=temp_paths, cal=cal, meta=meta)


def use_bs(monkeypatch, rows_by_code) -> BarsSource:
    source = BarsSource(rows_by_code)
    monkeypatch.setattr(dm, "bs", _FakeBs(source))
    return source


def use_snapshot(monkeypatch, rows):
    frame = snapshot(rows)
    monkeypatch.setattr(dm, "fetch_snapshot_em", lambda today: frame.copy())
    return frame


def daily_frame() -> pd.DataFrame:
    return pd.read_parquet(config.PATHS.daily_file)


def daily_count(code: int | None = None, day: int | None = None) -> int:
    frame = daily_frame()
    if code is not None:
        frame = frame.loc[frame["code"] == code]
    if day is not None:
        frame = frame.loc[frame["date"] == day]
    return int(len(frame))


def today_snapshot(close: float = 11.65, preclose: float = 11.60, codes=CODES, volume: float = 20000.0) -> list[dict]:
    """今日快照：3 只代码，价格延续基础库（基础库最后收盘 11.60）。"""
    return [snap_row(code, TODAY, close, preclose, volume=volume) for code in codes]


# ---------------------------------------------------------------------------
# 追加 1 天与幂等
# ---------------------------------------------------------------------------


def test_daily_update_appends_one_day_and_is_idempotent(env, monkeypatch):
    """正常追加 1 天；同一天重复运行行数不变，报告显示“已更新”且不再请求数据源。"""
    write_base_db()
    use_snapshot(monkeypatch, today_snapshot())
    source = use_bs(monkeypatch, {})

    report = dm.daily_update(TODAY, source="em")

    assert report.date == TODAY and report.source == "em"
    assert report.rows_added == 3 and report.n_stocks == 3
    assert report.ex_events == [] and report.resumed == [] and report.repaired == []
    assert daily_count(day=TODAY) == 3 and len(daily_frame()) == 16 * 3 + 3
    assert source.calls == []  # 没有缺口 → 不调用 BaoStock
    assert dm.load_state()["last_update_date"] == TODAY

    again = dm.daily_update(TODAY, source="em")
    assert again.rows_added == 0 and again.n_stocks == 3
    assert again.warnings and "已更新" in again.warnings[0]
    assert len(daily_frame()) == 16 * 3 + 3


def test_daily_update_force_rerun_keeps_single_row_per_key(env, monkeypatch):
    """``force=True`` 重跑同一天：按主键覆盖，不产生重复行。"""
    write_base_db()
    use_snapshot(monkeypatch, today_snapshot(close=11.65))
    dm.daily_update(TODAY, source="em")
    use_snapshot(monkeypatch, today_snapshot(close=11.70, volume=25000.0))

    report = dm.daily_update(TODAY, source="em", force=True)

    frame = daily_frame()
    assert report.rows_added == 3
    assert len(frame) == 16 * 3 + 3
    assert frame.loc[frame["date"] == TODAY, "close"].eq(1170).all()
    assert report.ex_events == []


def test_last_rows_before_excludes_today(temp_paths):
    """``last_rows(before=)`` 只看今天之前的行（重跑时不把今天当成“最后一行”）。"""
    tables = [dm.normalize_bars(bar_frame(code, BASE_DAYS)) for code in CODES]
    tables.append(dm.normalize_bars(bar_frame(600000, [TODAY])))
    dm.write_daily(dm._concat_daily_tables(tables))

    assert int(dm.last_rows()["date"].max()) == TODAY
    before = dm.last_rows(before=TODAY)
    assert int(before["date"].max()) == PREV
    assert int(before.loc[before["code"] == 600000, "date"].iloc[0]) == PREV


# ---------------------------------------------------------------------------
# 缺口回补
# ---------------------------------------------------------------------------


def test_daily_update_backfills_market_gap_then_appends_today(env, monkeypatch):
    """库中缺 3 个交易日 → 先用 BaoStock 回补 [最大日期+1, 上一交易日]，再追加今天。"""
    write_base_db(days=DAYS[:13])  # 库中最后一天 = DAYS[12]，缺 DAYS[13..15]
    use_snapshot(monkeypatch, today_snapshot())
    gap_days = [int(day) for day in DAYS[13:16]]
    source = use_bs(monkeypatch, {code: make_rows(code, gap_days, start_price_c=1130) for code in CODES})

    report = dm.daily_update(TODAY, source="em")

    assert report.repaired == CODES
    assert report.ex_events == []  # 回补后再做除权检测（回补的价格与快照 preclose 连续）
    frame = daily_frame()
    assert len(frame) == 13 * 3 + 3 * 3 + 3
    assert set(frame.loc[frame["code"] == 600000, "date"]) >= set(gap_days)
    assert source.calls[0][2] == dm._fmt_date(gap_days[0]) and source.calls[0][3] == dm._fmt_date(PREV)


def test_daily_update_refills_single_stock_gap(env, monkeypatch):
    """单只股票复牌（库中最后日期 < 上一交易日）→ 只对该股票调用 BaoStock 回补。"""
    write_base_db(skip={600002: 1})  # 600002 缺 PREV 一天
    use_snapshot(monkeypatch, today_snapshot())
    source = use_bs(monkeypatch, {600002: make_rows(600002, [PREV], start_price_c=1150)})

    report = dm.daily_update(TODAY, source="em")

    assert report.resumed == [600002] and report.repaired == []
    assert [call[0] for call in source.calls] == [600002]  # 只对该股票调用回补
    assert source.calls[0][2] == dm._fmt_date(PREV) and source.calls[0][3] == dm._fmt_date(PREV)
    frame = daily_frame()
    assert len(frame.loc[(frame["code"] == 600002) & (frame["date"] == PREV)]) == 1
    assert report.ex_events == []


def test_daily_update_ignores_suspended_stock_without_filling(env, monkeypatch):
    """回补只返回停牌记录（过滤后为空）→ 视为正常停牌：不写入、不进 resumed。"""
    write_base_db(skip={600002: 1})
    use_snapshot(monkeypatch, today_snapshot())
    source = use_bs(monkeypatch, {600002: []})

    report = dm.daily_update(TODAY, source="em")

    assert report.resumed == [] and report.repaired == []
    gap_calls = [call for call in source.calls if call[2] == dm._fmt_date(PREV) and call[3] == dm._fmt_date(PREV)]
    assert [call[0] for call in gap_calls] == [600002]
    frame = daily_frame()
    assert len(frame.loc[(frame["code"] == 600002) & (frame["date"] == PREV)]) == 0
    # 停牌期间没有 PREV 的收盘价，快照 preclose 与库中最后收盘价不一致（r = 0.99）→ 进 pending_verify
    assert dm.load_state()["pending_verify"] == [600002]
    assert any("pending_verify 校验无数据（600002）" in text for text in report.warnings)


# ---------------------------------------------------------------------------
# 除权检测与复权面板 / pending_verify
# ---------------------------------------------------------------------------


def test_daily_update_detects_ex_event_and_panel_stays_continuous(env, monkeypatch):
    """600000 今天 10 转 10（preclose = 前收盘 / 2）→ 进 ex_events，load_panel 的后复权价连续。"""
    write_base_db()
    rows = [snap_row(600000, TODAY, 5.85, 5.80)] + [snap_row(code, TODAY, 11.65, 11.60) for code in (600001, 600002)]
    use_snapshot(monkeypatch, rows)
    use_bs(monkeypatch, {})

    report = dm.daily_update(TODAY, source="em")

    assert len(report.ex_events) == 1
    assert report.ex_events[0][0] == 600000 and report.ex_events[0][1] == pytest.approx(2.0, abs=1e-6)
    assert report.resumed == [] and report.repaired == []
    panel = dm.load_panel(n_bars=None)
    j = int(np.searchsorted(panel.codes, 600000))
    t = int(np.searchsorted(panel.dates, TODAY))
    assert panel.g[t, j] == pytest.approx(2.0)
    assert int(panel.close_raw[t, j]) == 585
    assert float(panel.close[t, j]) == pytest.approx(5.85 * 2.0, rel=1e-6)  # 后复权 ≈ 11.70（前一日 11.60）
    assert float(panel.close[t, j] / panel.g[t, j]) == pytest.approx(5.85, rel=1e-6)


def test_daily_update_ratio_out_of_range_goes_to_pending_verify(env, monkeypatch):
    """r 不在 [0.999, 11] 内 → 加入 pending_verify，并用 BaoStock 重拉最近 30 根 K 线校正。"""
    write_base_db()
    rows = [snap_row(600000, TODAY, 12.89, 12.888)] + today_snapshot()[1:]  # r = 11.60 / 12.888 ≈ 0.90
    use_snapshot(monkeypatch, rows)
    source = use_bs(monkeypatch, {600000: make_rows(600000, DAYS, start_price_c=1100)})

    report = dm.daily_update(TODAY, source="em")

    assert [code for code, _ in report.ex_events] == [600000]
    assert report.ex_events[0][1] == pytest.approx(0.9, abs=1e-3)
    assert [call[0] for call in source.calls] == [600000]  # 只对越界的那只重拉
    assert source.calls[0][3] == dm._fmt_date(TODAY)
    state = dm.load_state()
    assert state["pending_verify"] == [] and state["last_update_date"] == TODAY


def test_daily_update_pending_verify_keeps_failed_codes(env, monkeypatch):
    """pending_verify 里取不到数据的代码保留在列表中，并记录警告。"""
    write_base_db()
    state = dm.load_state()
    state["pending_verify"] = [600001]
    dm.save_state(state)
    use_snapshot(monkeypatch, today_snapshot())
    use_bs(monkeypatch, {600001: []})

    report = dm.daily_update(TODAY, source="em")

    assert dm.load_state()["pending_verify"] == [600001]
    assert any("pending_verify 校验无数据（600001）" in text for text in report.warnings)


def test_pending_verify_caps_at_50_per_run(env, monkeypatch):
    """pending_verify 每次最多用 BaoStock 校验 50 只，剩下的留到下次。"""
    write_base_db()
    codes = list(range(600000, 600060))
    state = dm.load_state()
    state["pending_verify"] = codes
    dm.save_state(state)
    use_snapshot(monkeypatch, today_snapshot())
    source = use_bs(monkeypatch, {code: make_rows(code, [TODAY]) for code in codes})

    dm.daily_update(TODAY, source="em")

    assert len(source.calls) == 50
    assert [call[0] for call in source.calls] == codes[:50]
    assert dm.load_state()["pending_verify"] == codes[50:]


# ---------------------------------------------------------------------------
# 删除过期数据 / 校验失败 / bs 补跑
# ---------------------------------------------------------------------------


def test_daily_update_prunes_old_rows_and_keeps_g_bitwise(env, monkeypatch):
    """超过 1,250 天（测试用 RETENTION_BARS=10）的数据被删除，删除后剩余行的 G 与删除前逐位相等。"""
    monkeypatch.setattr(config, "STRATEGY", dataclasses.replace(config.STRATEGY, RETENTION_BARS=10))
    write_base_db(ex_at=5)  # DAYS[5] 10 转 10（r = 2），位于删除边界之后
    before = dm.load_panel(n_bars=None)
    use_snapshot(monkeypatch, today_snapshot())
    use_bs(monkeypatch, {})

    dm.daily_update(TODAY, source="em")

    min_keep = int(DAYS[7])  # nth_back(TODAY=DAYS[16], 9) = DAYS[7]
    frame = daily_frame()
    assert int(frame["date"].min()) == min_keep
    assert len(frame) == (17 - 7) * 3
    after = dm.load_panel(n_bars=None)
    shared = np.intersect1d(before.dates, after.dates)
    mask_before = np.isin(before.dates, shared)
    mask_after = np.isin(after.dates, shared)
    for name in ("g", "open", "high", "low", "close", "close_raw", "preclose_raw", "lim", "traded"):
        assert np.array_equal(getattr(after, name)[mask_after], getattr(before, name)[mask_before]), name
    gbase = dm.read_gbase().set_index("code")["g_base"].to_dict()
    assert gbase == {600000: 2.0, 600001: 2.0, 600002: 2.0}


def test_daily_update_snapshot_integrity_error_does_not_write(env, monkeypatch):
    """快照校验失败（行数不足）→ 抛 DataIntegrityError，库与 state 都不变。"""
    write_base_db()
    before = len(daily_frame())
    use_snapshot(monkeypatch, [snap_row(600000, TODAY, 11.65, 11.60)])  # 1 行 < 0.9 × 3

    with pytest.raises(dm.DataIntegrityError):
        dm.daily_update(TODAY, source="em")

    assert len(daily_frame()) == before
    state = dm.load_state()
    assert state["last_update_date"] == 0 and state["pending_verify"] == []


def test_daily_update_bs_source_fills_today(env, monkeypatch):
    """``source="bs"``：用 BaoStock 逐只补跑今天，不调用东财快照。"""
    write_base_db()
    source = use_bs(monkeypatch, {code: make_rows(code, [TODAY], start_price_c=1160) for code in CODES})

    def _no_em(today):
        raise AssertionError("source=bs 不应调用东财快照")

    monkeypatch.setattr(dm, "fetch_snapshot_em", _no_em)

    report = dm.daily_update(TODAY, source="bs")

    assert report.source == "bs" and report.rows_added == 3 and report.ex_events == []
    assert any("BaoStock 补跑" in text for text in report.warnings)
    assert daily_count(day=TODAY) == 3
    assert [call[0] for call in source.calls] == CODES
    assert all(call[2] == dm._fmt_date(TODAY) and call[3] == dm._fmt_date(TODAY) for call in source.calls)


# ---------------------------------------------------------------------------
# T07A / D0：全市场缺口回补与 BaoStock 补跑的完整性校验（DATA_PLAN §4）
# ---------------------------------------------------------------------------


def _file_bytes(path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def test_market_gap_empty_backfill_raises_and_keeps_db(env, monkeypatch):
    """缺 2 个交易日、BaoStock 返回空 → DataIntegrityError；库与 state 都不变。"""
    write_base_db(days=DAYS[:14])  # 缺 DAYS[14] 与 PREV=DAYS[15]
    use_snapshot(monkeypatch, today_snapshot())
    use_bs(monkeypatch, {})
    before_db = _file_bytes(config.PATHS.daily_file)
    before_state = _file_bytes(config.PATHS.state_file)

    with pytest.raises(dm.DataIntegrityError):
        dm.daily_update(TODAY, source="em")

    assert _file_bytes(config.PATHS.daily_file) == before_db
    assert _file_bytes(config.PATHS.state_file) == before_state


def test_market_gap_partial_backfill_raises(env, monkeypatch):
    """缺 2 个交易日、BaoStock 只返回其中 1 天 → DataIntegrityError；库与 state 都不变。"""
    write_base_db(days=DAYS[:14])
    use_snapshot(monkeypatch, today_snapshot())
    only_prev = {code: make_rows(code, [PREV], start_price_c=1140) for code in CODES}
    use_bs(monkeypatch, only_prev)
    before_db = _file_bytes(config.PATHS.daily_file)
    before_state = _file_bytes(config.PATHS.state_file)

    with pytest.raises(dm.DataIntegrityError, match="缺少交易日"):
        dm.daily_update(TODAY, source="em")

    assert _file_bytes(config.PATHS.daily_file) == before_db
    assert _file_bytes(config.PATHS.state_file) == before_state


def test_bs_source_with_too_few_stocks_raises(env, monkeypatch):
    """``source="bs"`` 时 BaoStock 只返回 1/3 只股票（< 90%）→ DataIntegrityError，库不变。"""
    write_base_db()
    use_bs(monkeypatch, {600000: make_rows(600000, [TODAY], start_price_c=1160)})
    before_db = _file_bytes(config.PATHS.daily_file)

    with pytest.raises(dm.DataIntegrityError, match="不足"):
        dm.daily_update(TODAY, source="bs")

    assert _file_bytes(config.PATHS.daily_file) == before_db
    assert dm.load_state()["last_update_date"] == 0


def test_gap_days_lists_missing_trading_days(env):
    """``_gap_days`` 只列出缺失区间内的交易日（非交易日不算）。"""
    calendar = dm.Calendar(dates=np.array([20240102, 20240103, 20240104, 20240105, 20240108], dtype=np.int32))
    assert dm._gap_days(calendar, 20240102, 20240108) == [20240103, 20240104, 20240105, 20240108]
    assert dm._gap_days(calendar, 20240105, 20240108) == [20240108]
    assert dm._gap_days(calendar, 20240108, 20240108) == []


def test_daily_update_auto_source_uses_chain_and_records_actual_source(env, monkeypatch):
    """``source="auto"`` 按数据源链取快照：可用的第一个源被使用，UpdateReport/state 记录实际数据源。"""
    write_base_db()
    frame = snapshot(today_snapshot())
    use_bs(monkeypatch, {})
    monkeypatch.setattr(dm, "fetch_snapshot_tx", lambda today: frame.copy())
    monkeypatch.setattr(dm, "fetch_snapshot_em", _fail_source)

    report = dm.daily_update(TODAY, source="auto")

    assert report.source == "tx" and report.rows_added == 3
    assert dm.load_state()["last_source"] == "tx"
    assert any("数据源：tx" in text for text in report.warnings)
    assert daily_count(day=TODAY) == 3

    # 第一个源失败 → 换下一个（东财）
    monkeypatch.setattr(config, "SNAPSHOT_SOURCES", ("tx", "em", "sina", "bs"))
    monkeypatch.setattr(dm, "fetch_snapshot_tx", _fail_source)
    monkeypatch.setattr(dm, "fetch_snapshot_em", lambda today: frame.copy())
    again = dm.daily_update(TODAY, source="auto", force=True)
    assert again.source == "em" and dm.load_state()["last_source"] == "em"


def _fail_source(today):
    raise dm.DataSourceError("该数据源不可用")


def test_daily_update_rejects_unknown_source(env, monkeypatch):
    """未知数据源抛 ValueError。"""
    write_base_db()
    with pytest.raises(ValueError, match="未知数据源"):
        dm.daily_update(TODAY, source="sina")



