"""T05 测试：冷启动建库（fetch_bars_baostock / check_bars_complete / cold_start）、state.json
读写、跨源核对 cross_check 与复权校验 verify_adjustment。

不联网：BaoStock 用 ``_FakeBs`` + ``BarsSource`` 替身，AKShare 用桩函数；
``@pytest.mark.live`` 的测试默认跳过（``pytest -m "not live"``）。
"""

from __future__ import annotations

import dataclasses
import json
import socket
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import config
import data_manager as dm
from tests.helpers import synth_dates

RAW_FIELDS = dm.BS_DAILY_FIELDS.split(",")
DAYS = synth_dates(12)  # 12 个连续交易日（2024-01-02 起，跳过周末）
TODAY = dm._shift_days(int(DAYS[-1]), 1)  # 冷启动的“今天”：最后一个交易日之后
CODES = [600000, 600001, 600004, 600006, 600008]
SUSPENDED_DAY = int(DAYS[5])
DELIST_OUT = int(DAYS[9])  # 600006 的退市日；BaoStock 最后一行应为 DAYS[8]


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _Result:
    """模拟 baostock 的 ResultData（一次性读完全部行）。"""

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
    """可控的 BaoStock 日线替身：``rows_by_code[code]`` 是按请求次数依次弹出的行列表。

    列表只有一项时该项重复使用；用字符串表示“请求失败”（返回非 0 错误码）。
    """

    def __init__(self, rows_by_code: dict[int, list]):
        self.rows_by_code = rows_by_code
        self.calls: list[tuple[int, str]] = []

    def __call__(self, bs_code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        code = dm.parse_bs_code(bs_code)
        self.calls.append((code, str(adjustflag)))
        seq = self.rows_by_code.get(code)
        if seq is None:
            return _Result(RAW_FIELDS, [], error_code="10002007", error_msg="no data")
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, str):
            return _Result(RAW_FIELDS, [], error_code="10002007", error_msg=item)
        return _Result(RAW_FIELDS, item)


class _FakeBs:
    """模拟 baostock 模块：login/logout 计数 + 转发 query_history_k_data_plus。"""

    def __init__(self, source: BarsSource):
        self.source = source
        self.logins = 0
        self.logouts = 0

    def login(self):
        self.logins += 1
        return SimpleNamespace(error_code="0", error_msg="")

    def logout(self):
        self.logouts += 1
        return SimpleNamespace(error_code="0", error_msg="")

    def query_history_k_data_plus(self, code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        return self.source(code, fields, start_date, end_date, frequency, adjustflag)


def make_rows(
    code: int,
    days,
    *,
    suspended=(),
    empty=(),
    drop_last: int = 0,
    start_price_c: int = 1000,
    is_st: int = 0,
    volume: int = 10000,
) -> list[list[str]]:
    """生成 BaoStock 原始字符串行（无除权：preclose = 前收盘）。"""
    bs_code = dm.to_bs_code(code)
    picked = list(days)[: len(days) - drop_last] if drop_last else list(days)
    rows: list[list[str]] = []
    close_c = int(start_price_c)
    for day in picked:
        text = f"{day // 10000}-{day // 100 % 100:02d}-{day % 100:02d}"
        if day in empty:  # 空字符串行（tradestatus=1 但价格缺失）
            rows.append([text, bs_code, "", "", "", "", "", "", "", "1", str(is_st)])
            continue
        if day in suspended:  # 停牌行：tradestatus=0、volume 为空
            price = f"{close_c / 100:.4f}"
            rows.append([text, bs_code, price, price, price, price, price, "", "", "0", str(is_st)])
            continue
        open_c = close_c
        close_c = open_c + 1
        rows.append(
            [
                text,
                bs_code,
                f"{open_c / 100:.4f}",
                f"{(close_c + 5) / 100:.4f}",
                f"{(open_c - 5) / 100:.4f}",
                f"{close_c / 100:.4f}",
                f"{open_c / 100:.4f}",
                str(int(volume)),
                f"{volume * (open_c + close_c) / 200:.4f}",
                "1",
                str(is_st),
            ]
        )
    return rows


def as_frame(rows) -> pd.DataFrame:
    """原始行 → 带字段名的 DataFrame（与 bs_query 的返回一致）。"""
    return pd.DataFrame(rows, columns=RAW_FIELDS)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """去掉所有等待、恢复 socket 默认超时、清空会话统计。"""
    prev_timeout = socket.getdefaulttimeout()
    dm.reset_bs_stats()
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)
    monkeypatch.setattr(config, "BS_MIN_INTERVAL", 0.0)
    yield
    dm.reset_bs_stats()
    socket.setdefaulttimeout(prev_timeout)


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    """把 config.PATHS 指向临时目录。"""
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


@pytest.fixture
def cal():
    """覆盖 DAYS 的交易日历（与数据日期一致）。"""
    return dm.Calendar(dates=DAYS)


@pytest.fixture
def meta():
    """5 只主板股票：600004 在 DAYS[4] 上市；600006 在 DELIST_OUT 退市。"""
    return pd.DataFrame(
        {
            "code": np.array(CODES, dtype=np.int32),
            "name": ["甲", "乙", "丙", "丁", "戊"],
            "ipo_date": np.array([0, 0, int(DAYS[4]), 0, 0], dtype=np.int32),
            "out_date": np.array([0, 0, 0, DELIST_OUT, 0], dtype=np.int32),
            "updated": np.full(len(CODES), 20240101, dtype=np.int32),
        }
    )


def default_rows() -> dict[int, list]:
    """默认的原始日线：600004 从上市日开始；600006 到退市前一日；600008 在 DAYS[5] 停牌。"""
    return {
        600000: [make_rows(600000, DAYS)],
        600001: [make_rows(600001, DAYS, start_price_c=2000)],
        600004: [make_rows(600004, DAYS[4:])],
        600006: [make_rows(600006, DAYS[:9])],
        600008: [make_rows(600008, DAYS, suspended=(SUSPENDED_DAY,))],
    }


@pytest.fixture
def env(monkeypatch, temp_paths, cal, meta):
    """冷启动环境：替换日历 / 元数据 / 时间 / 两个核对步骤，并把 RETENTION_BARS 调到日历长度。"""
    monkeypatch.setattr(config, "STRATEGY", dataclasses.replace(config.STRATEGY, RETENTION_BARS=len(DAYS)))
    monkeypatch.setattr(dm, "get_calendar", lambda refresh=True: cal)
    monkeypatch.setattr(dm, "refresh_meta_safe", lambda: meta)
    monkeypatch.setattr(dm, "_today", lambda: TODAY)
    monkeypatch.setattr(dm, "_now_hhmm", lambda: "10:00")  # 未到 17:30 → end 取上一个交易日
    monkeypatch.setattr(dm, "cross_check", lambda n: {"ok": True, "stub": True, "n_codes": n})
    monkeypatch.setattr(dm, "verify_adjustment", lambda codes=None: {"ok": True, "stub": True})
    return SimpleNamespace(paths=temp_paths, cal=cal, meta=meta)


def use_source(monkeypatch, rows_by_code) -> BarsSource:
    """把 BaoStock 模块替换成 ``_FakeBs`` 并返回数据源（记录请求顺序）。"""
    source = BarsSource(rows_by_code)
    monkeypatch.setattr(dm, "bs", _FakeBs(source))
    return source


def daily_table():
    """从 daily.parquet 读出整张表（测试断言用）。"""
    return pd.read_parquet(config.PATHS.daily_file)


# ---------------------------------------------------------------------------
# fetch_bars_baostock / 原始行过滤
# ---------------------------------------------------------------------------


def test_fetch_bars_baostock_keeps_traded_rows_marked_suspended(monkeypatch):
    """BaoStock 标 tradestatus=0 但当天有成交（volume>0）的行要保留（真实数据 600647 2024-06-13，T04-3）。"""
    rows = make_rows(600000, DAYS)
    # 把 DAYS[3] 那一行改成 tradestatus=0 但保留价格与成交量（BaoStock 的错标）
    idx = [i for i, row in enumerate(rows) if row[0].endswith(f"{int(DAYS[3]) % 100:02d}") and row[0].startswith(f"{int(DAYS[3]) // 10000}-{int(DAYS[3]) // 100 % 100:02d}")]
    assert len(idx) == 1
    rows[idx[0]][9] = "0"
    source = use_source(monkeypatch, {600000: [rows]})
    with dm.bs_session():
        frame = dm.fetch_bars_baostock([600000], int(DAYS[0]), int(DAYS[-1]))
    assert len(source.calls) == 1
    assert int(DAYS[3]) in set(frame["date"].tolist())  # 有成交 → 保留
    assert len(frame) == len(DAYS)


def test_fetch_bars_baostock_filters_suspended_and_empty_rows(monkeypatch):
    """停牌行（tradestatus=0）与空字符串行都被过滤；价格转元、volume 为股，normalize_bars 后是整数分。"""
    rows = make_rows(600000, DAYS, suspended=(int(DAYS[3]),), empty=(int(DAYS[7]),), is_st=1)
    source = use_source(monkeypatch, {600000: [rows]})

    with dm.bs_session():
        frame = dm.fetch_bars_baostock([600000], int(DAYS[0]), int(DAYS[-1]))

    assert len(source.calls) == 1 and source.calls[0] == (600000, "3")  # adjustflag=3 不复权
    assert list(frame.columns) == list(dm._BAR_STANDARD_COLUMNS)
    assert len(frame) == len(DAYS) - 2  # 12 行 - 1 停牌 - 1 空字符串
    assert int(DAYS[3]) not in set(frame["date"].tolist())
    assert int(DAYS[7]) not in set(frame["date"].tolist())
    assert frame["code"].eq(600000).all()
    assert frame["close"].iloc[0] == pytest.approx(10.01)  # 元
    assert frame["volume"].iloc[0] == 10000
    assert frame["is_st"].eq(1).all()

    table = dm.normalize_bars(frame)
    assert table.column("close").to_pylist()[0] == 1001  # 10.01 元 → 1001 分
    assert table.column("open").to_pylist()[0] == 1000
    assert table.schema.equals(dm.SCHEMA)


def test_fetch_bars_baostock_empty_and_failed(monkeypatch):
    """返回 0 行时得到空 DataFrame；请求失败抛 DataSourceError（绝不返回空结果）。"""
    source = use_source(monkeypatch, {600000: [[]], 600001: ["boom"]})
    with dm.bs_session():
        empty = dm.fetch_bars_baostock([600000], int(DAYS[0]), int(DAYS[-1]))
    assert len(empty) == 0 and list(empty.columns) == list(dm._BAR_STANDARD_COLUMNS)

    # 600001 连续失败：bs_query 重试 BS_RETRIES 次后抛 DataSourceError
    with dm.bs_session():
        with pytest.raises(dm.DataSourceError):
            dm.fetch_bars_baostock([600001], int(DAYS[0]), int(DAYS[-1]))
    assert sum(1 for code, _ in source.calls if code == 600001) == int(config.BS_RETRIES) + 1


def test_bs_bars_frame_rejects_missing_columns():
    """原始表缺列时抛 DataIntegrityError（不静默产出错误数据）。"""
    with pytest.raises(dm.DataIntegrityError):
        dm._bs_bars_frame(pd.DataFrame({"date": ["2024-01-02"], "open": ["1.0"]}), 600000)


# ---------------------------------------------------------------------------
# check_bars_complete（§3.4 完整性检查）
# ---------------------------------------------------------------------------


def test_check_bars_complete_and_truncated(meta, cal):
    """完整历史 → True；少了最后 30 天的截断历史 → False。"""
    start, end = int(DAYS[0]), int(DAYS[-1])
    full = as_frame(make_rows(600000, DAYS))
    truncated = as_frame(make_rows(600000, DAYS, drop_last=5))

    assert dm.check_bars_complete(full, 600000, start, end, meta, cal) is True
    assert dm.check_bars_complete(truncated, 600000, start, end, meta, cal) is False
    # 少了开头的行同样不完整（首日不一致）
    assert dm.check_bars_complete(as_frame(make_rows(600000, DAYS[2:])), 600000, start, end, meta, cal) is False


def test_check_bars_complete_empty_rows_and_no_expected_days(meta, cal):
    """期望区间内有交易日但返回 0 行 → False；期望区间内没有交易日 → True。"""
    start, end = int(DAYS[0]), int(DAYS[-1])
    assert dm.check_bars_complete(as_frame([]), 600000, start, end, meta, cal) is False
    assert dm.check_bars_complete(None, 600000, start, end, meta, cal) is False
    # 上市日 DAYS[4] 之后才开始：期望区间是 DAYS[4..11]
    ipo = int(meta.loc[meta["code"] == 600004, "ipo_date"].iloc[0])
    assert dm.check_bars_complete(as_frame(make_rows(600004, DAYS[4:])), 600004, start, end, meta, cal) is True
    # 上市日晚于 end → 期望区间没有交易日 → 视为完整
    assert dm.check_bars_complete(as_frame([]), 600004, start, ipo - 1, meta, cal) is True


def test_check_bars_complete_delisted_window_ends_before_out_date(meta, cal):
    """退市股：最后一行可以是 out_date 前一个交易日，也可以是 out_date 当天的 tradestatus=0 占位行。"""
    start, end = int(DAYS[0]), int(DAYS[-1])
    first_open, last_open, n_expected = dm._expected_window(600006, start, end, meta, cal)
    assert (first_open, last_open, n_expected) == (int(DAYS[0]), int(DAYS[8]), 9)  # DELIST_OUT = DAYS[9]
    assert dm._expected_ranges(600006, start, end, meta, cal) == [
        (int(DAYS[0]), int(DAYS[8]), 9),
        (int(DAYS[0]), int(DAYS[9]), 10),
    ]
    # 2026 年的退市股（实测）：最后一行停在 out_date 前一个交易日
    assert dm.check_bars_complete(as_frame(make_rows(600006, DAYS[:9])), 600006, start, end, meta, cal) is True
    # 2022 年的退市股（实测）：out_date 当天还有一行 tradestatus=0 的占位行
    placeholder = make_rows(600006, DAYS[:9]) + make_rows(600006, [DAYS[9]], suspended=(int(DAYS[9]),))
    assert dm.check_bars_complete(as_frame(placeholder), 600006, start, end, meta, cal) is True
    # 少了 out_date 前的最后一个交易日 → 不完整
    assert dm.check_bars_complete(as_frame(make_rows(600006, DAYS[:8])), 600006, start, end, meta, cal) is False


def test_check_bars_complete_counts_suspended_rows(meta, cal, monkeypatch):
    """停牌行（tradestatus=0）计入过滤前行数；数据源不再返回停牌行时退化为只比较首末日。"""
    start, end = int(DAYS[0]), int(DAYS[-1])
    with_suspend = as_frame(make_rows(600000, DAYS, suspended=(SUSPENDED_DAY,)))
    without_suspend = as_frame(make_rows(600000, [d for d in DAYS if int(d) != SUSPENDED_DAY]))
    assert dm.check_bars_complete(with_suspend, 600000, start, end, meta, cal) is True
    assert dm.check_bars_complete(without_suspend, 600000, start, end, meta, cal) is False

    monkeypatch.setattr(dm, "_BS_RETURNS_SUSPEND_ROWS", False)
    assert dm.check_bars_complete(without_suspend, 600000, start, end, meta, cal) is True


def test_expected_window_without_meta_and_unknown_code(cal):
    """没有 meta 时按 start..end 计算；未知代码不影响检查。"""
    assert dm._expected_window(999999, int(DAYS[0]), int(DAYS[-1]), None, cal)[2] == len(DAYS)
    assert dm._meta_dates(None, 600000) == (0, 0)
    frame = pd.DataFrame({"code": [600000], "ipo_date": [0], "out_date": [0]})
    assert dm._meta_dates(frame, 600001) == (0, 0)
    assert dm._meta_dates(frame, 600000) == (0, 0)


# ---------------------------------------------------------------------------
# state.json 读写
# ---------------------------------------------------------------------------


def test_state_roundtrip_and_defaults(temp_paths, caplog):
    """缺失时返回初始结构；写读一致；损坏时退回初始结构并记录警告；缺键用默认值补齐。"""
    assert dm.load_state() == dm._STATE_DEFAULTS
    state = dm.load_state()
    state["last_update_date"] = 20240110
    state["cold_start"]["codes_done"] = [600000, 600001]
    dm.save_state(state)
    assert dm.load_state()["last_update_date"] == 20240110
    assert dm.load_state()["cold_start"]["codes_done"] == [600000, 600001]
    assert not temp_paths.state_file.with_name("state.json.tmp").exists()

    temp_paths.state_file.write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert dm.load_state() == dm._STATE_DEFAULTS
    assert "state.json" in caplog.text

    temp_paths.state_file.write_text(json.dumps({"last_push_date": 20240111, "cold_start": {"done": True}}), encoding="utf-8")
    partial = dm.load_state()
    assert partial["last_push_date"] == 20240111
    assert partial["cold_start"]["done"] is True
    assert partial["cold_start"]["codes_done"] == []  # 缺失的键用默认值补齐


# ---------------------------------------------------------------------------
# cold_start（端到端，BaoStock 为替身）
# ---------------------------------------------------------------------------

ROWS_TOTAL = 12 + 12 + 8 + 9 + 11  # 5 只股票的有效 K 线：600004 少 4 天、600006 退市前 9 天、600008 停牌 1 天


def test_cold_start_full_builds_daily_gbase_and_state(env, monkeypatch):
    """完整冷启动：批次 → 合并 → g_base 全 1 → 清理批次目录 → state 标记完成。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)  # 每批 2 只，触发多次主动重新登录
    source = use_source(monkeypatch, default_rows())

    report = dm.cold_start()

    assert report["start"] == int(DAYS[0]) and report["end"] == int(DAYS[-1])
    assert report["codes_total"] == 5 and report["codes_processed"] == 5 and report["codes_done"] == 5
    assert report["retry"] == [] and report["failed"] == [] and report["warnings"] == []
    assert report["rows"] == ROWS_TOTAL
    assert report["gbase_codes"] == 5
    assert report["relogins"] == dm.bs_stats()["relogins"] > 0
    assert report["cross_check"] == {"ok": True, "stub": True, "n_codes": int(config.STRATEGY.CROSS_CHECK_N_COLDSTART)}
    assert report["adjust_check"] == {"ok": True, "stub": True}

    daily = daily_table()
    assert len(daily) == ROWS_TOTAL and list(daily.columns) == dm.SCHEMA.names
    assert daily[["code", "date"]].duplicated().sum() == 0
    assert daily.equals(daily.sort_values(["code", "date"]).reset_index(drop=True))
    # 停牌日（600008 在 DAYS[5]）不写入；退市股最后一行是 DAYS[8]
    assert SUSPENDED_DAY not in set(daily.loc[daily["code"] == 600008, "date"].tolist())
    assert int(daily.loc[daily["code"] == 600006, "date"].max()) == int(DAYS[8])
    assert int(daily.loc[daily["code"] == 600004, "date"].min()) == int(DAYS[4])

    gbase = dm.read_gbase()
    assert gbase["code"].tolist() == CODES and gbase["g_base"].eq(1.0).all()
    assert not dm._batch_dir().exists()  # 批次目录已删除
    state = dm.load_state()
    assert state["cold_start"]["done"] is True
    assert state["cold_start"]["codes_done"] == CODES
    assert state["cold_start"]["failed"] == []
    assert len([c for c, _ in source.calls]) == 5  # 每只股票只请求一次（均一次通过完整性检查）


def test_cold_start_refetches_truncated_history(env, monkeypatch):
    """历史被截断（少了最后 5 天）→ 重新请求，第二次拿到完整结果。"""
    rows = default_rows()
    rows[600000] = [make_rows(600000, DAYS, drop_last=5), make_rows(600000, DAYS)]
    source = use_source(monkeypatch, rows)

    report = dm.cold_start()

    assert report["warnings"] == []
    assert [code for code, _ in source.calls].count(600000) == 2
    assert len(daily_table().query("code == 600000")) == 12


def test_cold_start_accepts_identical_incomplete_history_with_warning(env, monkeypatch):
    """连续两次返回完全相同的不完整结果 → 接受并记录警告。"""
    rows = default_rows()
    rows[600000] = [make_rows(600000, DAYS, drop_last=5)]  # 每次都返回同一份不完整历史
    source = use_source(monkeypatch, rows)

    report = dm.cold_start()

    assert any("连续两次返回相同的不完整历史" in text for text in report["warnings"])
    assert [code for code, _ in source.calls].count(600000) == 2
    assert len(daily_table().query("code == 600000")) == 7  # 12 - 5
    assert 600000 in dm.load_state()["cold_start"]["codes_done"]


def test_cold_start_zero_rows_goes_to_retry_and_is_retried_after_all_batches(env, monkeypatch):
    """期望区间内有交易日却返回 0 行 → 不标记完成，进入 retry，全部批次结束后集中重试成功。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)
    rows = default_rows()
    rows[600000] = [[], [], [], make_rows(600000, DAYS)]  # 前三次（本批 3 次尝试）都是 0 行
    source = use_source(monkeypatch, rows)

    report = dm.cold_start()

    assert report["retry"] == [600000] and report["failed"] == []
    called = [code for code, _ in source.calls]
    assert called.count(600000) == 4
    assert called[-1] == 600000  # 集中重试在所有批次之后
    assert called.index(600001) < len(called) - 1
    assert 600000 in dm.load_state()["cold_start"]["codes_done"]
    assert len(daily_table().query("code == 600000")) == 12
    assert report["rows"] == ROWS_TOTAL


def test_cold_start_persistent_failure_reported_and_does_not_abort(env, monkeypatch):
    """始终失败的代码记入 failed，不中断整体流程；报告含 retry / failed / 重新登录次数。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)
    rows = default_rows()
    rows[600001] = ["error_code=10002007"]
    source = use_source(monkeypatch, rows)

    report = dm.cold_start()

    assert report["retry"] == [600001] and report["failed"] == [600001]
    assert report["relogins"] == dm.bs_stats()["relogins"] > 0
    assert report["rows"] == ROWS_TOTAL - 12
    state = dm.load_state()
    assert state["cold_start"]["done"] is True and state["cold_start"]["failed"] == [600001]
    assert 600001 not in state["cold_start"]["codes_done"]
    assert [code for code, _ in source.calls].count(600001) == 2 * (int(config.BS_RETRIES) + 1)
    assert set(daily_table()["code"].unique()) == {600000, 600004, 600006, 600008}
    assert any("代码 600001 请求失败" in text for text in report["warnings"])


def test_cold_start_limit_then_resume_merges_into_existing_daily(env, monkeypatch):
    """``limit=2`` 试跑后再全量续传：只处理剩余代码，新行并入已有 daily.parquet，无重复、无遗漏。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)
    use_source(monkeypatch, default_rows())
    first = dm.cold_start(limit=2)

    assert first["codes_total"] == 2 and first["codes_processed"] == 2 and first["codes_done"] == 2
    assert set(daily_table()["code"].unique()) == {600000, 600001}

    source = use_source(monkeypatch, default_rows())
    second = dm.cold_start()

    assert second["codes_total"] == 5 and second["codes_processed"] == 3 and second["codes_done"] == 5
    assert {code for code, _ in source.calls} == {600004, 600006, 600008}
    daily = daily_table()
    assert len(daily) == ROWS_TOTAL
    assert daily[["code", "date"]].duplicated().sum() == 0
    assert daily.equals(daily.sort_values(["code", "date"]).reset_index(drop=True))
    assert dm.read_gbase()["code"].tolist() == CODES


def test_cold_start_resume_with_nothing_to_do_keeps_daily(env, monkeypatch):
    """已完成后再运行：不发请求、不重写 daily.parquet，报告返回现有行数。"""
    use_source(monkeypatch, default_rows())
    dm.cold_start()
    before = config.PATHS.daily_file.stat().st_mtime_ns

    source = use_source(monkeypatch, default_rows())
    report = dm.cold_start()

    assert source.calls == []
    assert report["codes_processed"] == 0 and report["codes_done"] == 5
    assert report["rows"] == ROWS_TOTAL and report["retry"] == [] and report["failed"] == []
    assert config.PATHS.daily_file.stat().st_mtime_ns == before


def test_cold_start_resume_false_starts_over(env, monkeypatch):
    """``resume=False`` 清空 codes_done 与旧批次，重新拉取全部代码。"""
    use_source(monkeypatch, default_rows())
    dm.cold_start(limit=2)

    source = use_source(monkeypatch, default_rows())
    report = dm.cold_start(resume=False)

    assert report["codes_processed"] == 5 and report["codes_done"] == 5
    assert {code for code, _ in source.calls} == set(CODES)
    assert len(daily_table()) == ROWS_TOTAL
    assert dm.load_state()["cold_start"]["codes_done"] == CODES


def test_cold_start_crash_at_second_batch_resumes_only_remaining(env, monkeypatch):
    """处理第 2 批时中断：批次文件写入前崩溃 → 这一批的代码都未被标记为完成；重跑只处理剩余代码。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)
    original_write = dm._write_batch

    def failing_write(index, table):
        if index == 1:  # 第 2 批（600004、600006）
            raise RuntimeError("simulated crash in batch 2")
        return original_write(index, table)

    monkeypatch.setattr(dm, "_write_batch", failing_write)
    use_source(monkeypatch, default_rows())
    with pytest.raises(RuntimeError, match="simulated crash in batch 2"):
        dm.cold_start()

    state = dm.load_state()["cold_start"]
    assert state["codes_done"] == [600000, 600001]  # 第 2 批未写入 → 未标记完成
    assert [path.name for path in dm._batch_files()] == ["batch_0000.parquet"]
    assert not config.PATHS.daily_file.exists()

    monkeypatch.setattr(dm, "_write_batch", original_write)
    source = use_source(monkeypatch, default_rows())
    report = dm.cold_start()

    assert report["codes_processed"] == 3
    assert {code for code, _ in source.calls} == {600004, 600006, 600008}  # 已完成的不再请求
    daily = daily_table()
    assert len(daily) == ROWS_TOTAL
    assert sorted(daily["code"].unique().tolist()) == CODES
    assert daily[["code", "date"]].duplicated().sum() == 0
    assert dm.load_state()["cold_start"]["codes_done"] == CODES


def test_cold_start_crash_after_batch_file_before_state_update_refetches_once(env, monkeypatch):
    """批次文件已写入、codes_done 未更新时崩溃 → 重跑后这一批重新拉取一次，合并结果无重复。"""
    monkeypatch.setattr(config, "BS_RELOGIN_EVERY", 2)
    original_save = dm.save_state
    counter = {"n": 0}

    def flaky_save(state):
        counter["n"] += 1
        if counter["n"] == 2:  # 第 2 批的 save_state（批次文件已写好之后）
            raise RuntimeError("crash before codes_done persisted")
        return original_save(state)

    monkeypatch.setattr(dm, "save_state", flaky_save)
    first_source = use_source(monkeypatch, default_rows())
    with pytest.raises(RuntimeError, match="crash before codes_done persisted"):
        dm.cold_start()

    files = [path.name for path in dm._batch_files()]
    assert files == ["batch_0000.parquet", "batch_0001.parquet"]  # 第 2 批文件已落盘
    assert dm.load_state()["cold_start"]["codes_done"] == [600000, 600001]  # 但 codes_done 没更新
    assert [code for code, _ in first_source.calls].count(600004) == 1

    monkeypatch.setattr(dm, "save_state", original_save)
    second_source = use_source(monkeypatch, default_rows())
    report = dm.cold_start()

    called = [code for code, _ in second_source.calls]
    assert called.count(600004) == 1 and called.count(600006) == 1  # 这一批重新拉取一次
    assert set(called) == {600004, 600006, 600008}
    assert report["codes_done"] == 5 and report["rows"] == ROWS_TOTAL
    daily = daily_table()
    assert len(daily) == ROWS_TOTAL and daily[["code", "date"]].duplicated().sum() == 0
    assert dm.load_state()["cold_start"]["codes_done"] == CODES


def test_merge_coldstart_prefers_later_duplicate_batch(env):
    """同一只股票出现在两个批次（崩溃后的重拉）时只保留后写入的一份，输出按 (code, date) 升序。"""
    first = dm.normalize_bars(dm._bs_bars_frame(as_frame(make_rows(600006, DAYS[:9])), 600006))
    later = dm.normalize_bars(
        dm._bs_bars_frame(as_frame(make_rows(600006, DAYS[:9], start_price_c=3000)), 600006)
    )
    dm._write_batch(0, first)
    dm._write_batch(1, later)

    rows, size_mb = dm._merge_batches(dm._batch_files())

    merged = daily_table()
    assert rows == len(merged) == len(first) and size_mb > 0
    assert merged["close"].tolist() == later.column("close").to_pylist()  # 新数据优先
    assert merged[["code", "date"]].duplicated().sum() == 0


def test_merge_streams_prefers_new_rows_over_existing_code(env):
    """已有 daily 里同一代码的旧行被新批次覆盖，新代码追加；输出按 (code, date) 升序、主键唯一。"""
    old = dm.normalize_bars(dm._bs_bars_frame(as_frame(make_rows(600006, DAYS[:9])), 600006))
    dm.write_daily(old)
    newer = dm.normalize_bars(
        dm._bs_bars_frame(as_frame(make_rows(600006, DAYS[:9], start_price_c=3000)), 600006)
    )
    extra = dm.normalize_bars(dm._bs_bars_frame(as_frame(make_rows(600008, DAYS[:5])), 600008))
    dm._write_batch(0, newer)
    dm._write_batch(1, extra)

    rows, _ = dm._merge_batches(dm._batch_files())

    merged = daily_table()
    assert rows == len(merged) == 14
    assert merged["code"].tolist() == [600006] * 9 + [600008] * 5
    assert merged.loc[merged["code"] == 600006, "close"].tolist() == newer.column("close").to_pylist()
    assert merged.loc[merged["code"] == 600006, "close"].tolist() != old.column("close").to_pylist()
    assert merged[["code", "date"]].duplicated().sum() == 0


def test_cold_start_finishes_merge_when_only_batch_files_remain(env, monkeypatch):
    """批次已写完、codes_done 也更新了，但在合并前崩溃 → 再次运行不发请求，直接完成合并与收尾。"""
    state = dm.load_state()
    state["cold_start"]["codes_done"] = list(CODES)
    dm.save_state(state)
    for idx, code in enumerate(CODES[:2]):
        dm._write_batch(
            idx, dm.normalize_bars(dm._bs_bars_frame(as_frame(make_rows(code, DAYS)), code))
        )
    source = use_source(monkeypatch, default_rows())

    report = dm.cold_start()

    assert source.calls == []  # 没有要拉的代码
    assert report["codes_processed"] == 0 and report["codes_done"] == 5
    assert report["rows"] == 2 * len(DAYS)
    assert len(daily_table()) == 2 * len(DAYS)
    assert not dm._batch_dir().exists()
    assert dm.load_state()["cold_start"]["done"] is True
    assert dm.read_gbase()["code"].tolist() == CODES[:2]


def test_merge_rewrites_with_delta_when_over_limit(env, monkeypatch):
    """合并后的 tmp 超过 MAX_FILE_MB 时改用 DELTA_BINARY_PACKED 重写，行数不变。"""
    monkeypatch.setattr(config, "STRATEGY", dataclasses.replace(config.STRATEGY, MAX_FILE_MB=1e-6))
    dm._write_batch(0, dm.normalize_bars(dm._bs_bars_frame(as_frame(make_rows(600000, DAYS)), 600000)))

    rows, _ = dm._merge_batches(dm._batch_files())

    meta = pq.ParquetFile(config.PATHS.daily_file).metadata
    assert "DELTA_BINARY_PACKED" in set(meta.row_group(0).column(2).encodings)
    assert rows == len(DAYS) and dm.read_daily().num_rows == len(DAYS)
    assert not config.PATHS.daily_file.with_name("daily.parquet.tmp").exists()


# ---------------------------------------------------------------------------
# 跨源核对 cross_check（§3.6）
# ---------------------------------------------------------------------------


def write_daily_rows(codes, days=DAYS, start_price_c: int = 1000, volume: int = 10000):
    """把合成日线写进临时 daily.parquet 并返回 ``(table, DataFrame)``。"""
    frames = [
        dm._bs_bars_frame(as_frame(make_rows(code, days, start_price_c=start_price_c, volume=volume)), code)
        for code in codes
    ]
    table = dm.normalize_bars(pd.concat(frames, ignore_index=True))
    dm.write_daily(table)
    return table, table.to_pandas()


def stub_hist(monkeypatch, func, source: str = "em"):
    """把 cross_check 的跨源取数替换为 ``func``，并声明数据源名称（em / sina）。"""
    monkeypatch.setattr(dm, "_fetch_hist_source", lambda code, start, end: (func(code, start, end), source))


def ak_hist(daily: pd.DataFrame, code: int) -> pd.DataFrame:
    """把库中行转成 AKShare 标准列（元 / 股），模拟“完全一致”的跨源结果。"""
    sub = daily.loc[daily["code"] == code]
    return pd.DataFrame(
        {
            "date": sub["date"].to_numpy(np.int64),
            "open": sub["open"].to_numpy(np.float64) / 100.0,
            "high": sub["high"].to_numpy(np.float64) / 100.0,
            "low": sub["low"].to_numpy(np.float64) / 100.0,
            "close": sub["close"].to_numpy(np.float64) / 100.0,
            "volume": sub["volume"].to_numpy(np.float64),
            "amount": sub["amount"].to_numpy(np.float64),
        }
    )


def test_cross_check_identical_source_passes(temp_paths, monkeypatch):
    """两源完全一致：不一致行占比 0，ok=True；样本数与比较行数写入结果。"""
    _, daily = write_daily_rows([600000, 600001])
    stub_hist(monkeypatch, lambda code, start, end: ak_hist(daily, code))

    result = dm.cross_check(2)

    assert result["ok"] is True
    assert result["n_codes"] == 2 and result["compared_codes"] == 2
    assert result["rows"] == 24 and result["mismatch_rows"] == 0 and result["mismatch_ratio"] == 0.0
    assert result["details"] == [] and result["errors"] == []
    assert result["sources"] == {"em": 2, "sina": 0}


def test_cross_check_volume_tolerance_is_one_lot(temp_paths, monkeypatch):
    """volume 差 99 股视为一致；差 1,000 股视为不一致（占 1/24 > 0.1% → 告警）。"""
    _, daily = write_daily_rows([600000, 600001])

    def slightly_off(code, start, end):
        frame = ak_hist(daily, code)
        if code == 600000:
            frame.loc[0, "volume"] += 99.0
        return frame

    stub_hist(monkeypatch, slightly_off)
    assert dm.cross_check(2)["mismatch_rows"] == 0

    def off_by_lot(code, start, end):
        frame = ak_hist(daily, code)
        if code == 600000:
            frame.loc[0, "volume"] += 1000.0
        return frame

    stub_hist(monkeypatch, off_by_lot)
    result = dm.cross_check(2)
    assert result["mismatch_rows"] == 1 and result["ok"] is False
    assert result["details"][0]["reason"] == "成交量不一致"
    assert result["details"][0]["code"] == 600000
    assert result["mismatch_ratio"] == pytest.approx(1 / 24, abs=1e-6)


def test_cross_check_reports_ohlc_mismatch_and_missing_dates(temp_paths, monkeypatch, caplog):
    """OHLC 差 1 分、日期缺失都算不一致；占比超阈值时记录 ERROR 并列出明细。"""
    _, daily = write_daily_rows([600000, 600001])

    def altered(code, start, end):
        frame = ak_hist(daily, code)
        if code == 600000:
            frame = frame.drop(index=0).reset_index(drop=True)  # 少一个交易日
            frame.loc[0, "close"] += 0.01  # 差 1 分
        return frame

    stub_hist(monkeypatch, altered)
    with caplog.at_level("ERROR"):
        result = dm.cross_check(2)

    assert result["ok"] is False and result["mismatch_rows"] == 2
    reasons = {item["reason"] for item in result["details"]}
    assert reasons == {"跨源缺少该交易日", "OHLC 不一致"}
    assert result["mismatch_ratio"] > dm._CROSSCHECK_MAX_RATIO
    assert "跨源核对不一致行占比" in caplog.text


def test_cross_check_handles_missing_daily_and_failed_fetches(temp_paths, monkeypatch):
    """没有 daily.parquet → 抛错；所有代码都取不到跨源数据 → ok=False 且 errors 非空。"""
    with pytest.raises(dm.DataSourceError):
        dm.cross_check(5)

    write_daily_rows([600000, 600001])

    def boom(code, start, end):
        raise dm.DataSourceError(f"akshare down: {code}")

    stub_hist(monkeypatch, boom)
    result = dm.cross_check(2)
    assert result["ok"] is False and result["rows"] == 0 and len(result["errors"]) == 2
    assert result["mismatch_ratio"] == 0.0


def test_cross_check_sina_fallback_relaxes_volume_tolerance(temp_paths, monkeypatch):
    """东财源 volume 容差 1 手；回退新浪源放宽到 0.1%（OHLC 仍须完全相等）。"""
    _, daily = write_daily_rows([600000, 600001], volume=1_000_000)

    def plus_half_percent(code, start, end):
        frame = ak_hist(daily, code)
        if code == 600000:
            frame.loc[0, "volume"] *= 1.0005  # 差 500 股
        return frame

    stub_hist(monkeypatch, plus_half_percent, source="em")
    assert dm.cross_check(2)["mismatch_rows"] == 1  # 东财：容差 1 手 → 不一致

    stub_hist(monkeypatch, plus_half_percent, source="sina")
    result = dm.cross_check(2)
    assert result["mismatch_rows"] == 0 and result["ok"] is True  # 新浪：容差 0.1% = 1,000 股
    assert result["sources"] == {"em": 0, "sina": 2}

    def plus_one_percent(code, start, end):
        frame = ak_hist(daily, code)
        if code == 600000:
            frame.loc[0, "volume"] *= 1.01  # 差 10,000 股 > 1,000
        return frame

    stub_hist(monkeypatch, plus_one_percent, source="sina")
    assert dm.cross_check(2)["mismatch_rows"] == 1


class _Ak:
    """模拟 akshare 模块的历史日线接口（可切换东财是否可用）。"""

    def __init__(self, em_raw, sina_raw, em_ok: bool = True):
        self.em_raw = em_raw
        self.sina_raw = sina_raw
        self.em_ok = em_ok
        self.calls: list[str] = []

    def stock_zh_a_hist_em(self, **kwargs):
        self.calls.append(f"em:{kwargs.get('symbol')}")
        if not self.em_ok:
            raise RuntimeError("Push2RateLimitError")
        return self.em_raw

    def stock_zh_a_hist_sina(self, symbol):
        self.calls.append(f"sina:{symbol}")
        return self.sina_raw


def test_fetch_hist_akshare_prefers_em_then_falls_back_to_sina(monkeypatch):
    """东财历史不可用（push2 限流）时回退新浪；东财成交量单位手→股，新浪已经是股。"""
    em_raw = pd.DataFrame(
        {
            "日期": ["2024-01-02", "2024-01-03"],
            "开盘": [10.0, 10.1],
            "收盘": [10.2, 10.3],
            "最高": [10.3, 10.4],
            "最低": [9.9, 10.0],
            "成交量": [100, 200],  # 手
            "成交额": [102000.0, 206000.0],
        }
    )
    sina_raw = pd.DataFrame(
        {
            "date": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "open": [10.0, 10.1, 10.2],
            "high": [10.3, 10.4, 10.5],
            "low": [9.9, 10.0, 10.1],
            "close": [10.2, 10.3, 10.4],
            "volume": [10000.0, 20000.0, 30000.0],  # 股
            "amount": [102000.0, 206000.0, 312000.0],
        }
    )
    ak = _Ak(em_raw, sina_raw, em_ok=True)
    monkeypatch.setattr(dm, "_akshare", lambda: ak)
    out, source = dm._fetch_hist_source(600000, int(DAYS[0]), int(DAYS[1]))
    assert source == "em" and ak.calls == ["em:600000"]
    assert out["volume"].tolist() == [10000.0, 20000.0]  # 手 → 股
    assert out["close"].tolist() == [10.2, 10.3]

    ak = _Ak(em_raw, sina_raw, em_ok=False)
    monkeypatch.setattr(dm, "_akshare", lambda: ak)
    out, source = dm._fetch_hist_source(1, int(DAYS[0]), int(DAYS[1]))
    assert source == "sina" and ak.calls == ["em:000001", "sina:sz000001"]
    assert out["volume"].tolist() == [10000.0, 20000.0]  # 新浪单位已经是股
    assert out["date"].tolist() == [int(DAYS[0]), int(DAYS[1])]  # 已按区间过滤


# ---------------------------------------------------------------------------
# 复权校验 verify_adjustment（§3.3）
# ---------------------------------------------------------------------------


# 6 天日线：第 5 天（下标 4）10 转 10（preclose = 前收盘 / 2 = 5.15 元）
EX_CLOSES = [1000, 1010, 1020, 1030, 520, 530]
EX_PRECLOSES = [1000, 1000, 1010, 1020, 515, 520]
# 手算的前复权收盘价（G = [1, 1, 1, 1, 2, 2]，P^q = close × G / G_last）
EX_FRONT = [5.00, 5.05, 5.10, 5.15, 5.20, 5.30]


class _AdjBs:
    """只回答前复权（adjustflag=2）的 BaoStock 替身：返回给定的 (日期 → 前复权收盘价)。"""

    def __init__(self, close_by_date: dict[int, float]):
        self.close_by_date = close_by_date
        self.adjustflags: list[str] = []

    def login(self):
        return SimpleNamespace(error_code="0", error_msg="")

    def logout(self):
        return SimpleNamespace(error_code="0", error_msg="")

    def query_history_k_data_plus(self, code, fields="", start_date="", end_date="", frequency="d", adjustflag="3"):
        self.adjustflags.append(str(adjustflag))
        rows = []
        for day, value in self.close_by_date.items():
            text = f"{day // 10000}-{day // 100 % 100:02d}-{day % 100:02d}"
            rows.append([text, code, "", "", "", f"{value:.4f}", "", "", "", "1", "0"])
        return _Result(RAW_FIELDS, rows)


def _write_ex_table(code: int = 600519, days=DAYS[:6]) -> pa.Table:
    """写入 6 天含送转的日线（元）到临时 daily.parquet。"""
    rows = [
        {
            "code": code,
            "date": int(day),
            "open": pre_c / 100,
            "high": (close_c + 5) / 100,
            "low": (pre_c - 5) / 100,
            "close": close_c / 100,
            "preclose": pre_c / 100,
            "volume": 10000.0,
            "amount": float(close_c * 100),
            "is_st": 0,
        }
        for day, close_c, pre_c in zip(days, EX_CLOSES, EX_PRECLOSES)
    ]
    table = dm.normalize_bars(pd.DataFrame(rows))
    dm.write_daily(table)
    return table


def test_verify_adjustment_matches_baostock_front_adjusted(temp_paths, monkeypatch, caplog):
    """本库推导的前复权价与 BaoStock adjustflag=2 一致（逐一对比手算值）；偏离 0.5% → 不通过。"""
    _write_ex_table()
    expected = {int(day): value for day, value in zip(DAYS[:6], EX_FRONT)}
    fake = _AdjBs(expected)
    monkeypatch.setattr(dm, "bs", fake)

    result = dm.verify_adjustment(codes=[600519])

    assert fake.adjustflags == ["2"]
    assert result["ok"] is True
    assert len(result["codes"]) == 1
    assert result["codes"][0]["code"] == 600519 and result["codes"][0]["rows"] == 6
    assert result["codes"][0]["max_rel_err"] == pytest.approx(0.0, abs=1e-9)
    assert result["max_rel_err"] == pytest.approx(0.0, abs=1e-9)

    off = dict(expected)
    off[int(DAYS[2])] = round(EX_FRONT[2] * 1.005, 4)  # 偏离 0.5% > 0.2%
    monkeypatch.setattr(dm, "bs", _AdjBs(off))
    with caplog.at_level("ERROR"):
        bad = dm.verify_adjustment(codes=[600519])
    assert bad["ok"] is False and bad["max_rel_err"] == pytest.approx(0.005, abs=1e-4)
    assert "复权校验未通过" in caplog.text


def test_verify_adjustment_reports_missing_code(temp_paths, monkeypatch):
    """库里没有的代码记入错误，整体判定为不通过（不会当成 0 误差）。"""
    _write_ex_table()
    monkeypatch.setattr(dm, "bs", _AdjBs({}))
    result = dm.verify_adjustment(codes=[999999])
    assert result["ok"] is False
    assert result["codes"][0]["code"] == 999999 and result["codes"][0]["error"] == "库中没有该股票"


def test_split_codes_picks_largest_split_ratio(temp_paths):
    """``_split_codes`` 挑出窗口内送转比例最大的股票（r > 1.02）。"""
    rows = []
    for code, ratio in ((600000, 2.0), (600001, 1.5), (600002, 1.0)):
        for i, day in enumerate(DAYS[:4]):
            close_c = 1000
            pre_c = 1000 if i != 2 else int(round(close_c / ratio))
            rows.append(
                {
                    "code": code,
                    "date": int(day),
                    "open": pre_c / 100,
                    "high": (close_c + 5) / 100,
                    "low": (pre_c - 5) / 100,
                    "close": close_c / 100,
                    "preclose": pre_c / 100,
                    "volume": 10000.0,
                    "amount": 1000000.0,
                    "is_st": 0,
                }
            )
    dm.write_daily(dm.normalize_bars(pd.DataFrame(rows)))

    assert dm._split_codes(2) == [600000, 600001]  # 600002 没有送转，不入选


# ---------------------------------------------------------------------------
# live 测试（联网访问 BaoStock，默认跳过：pytest -m live）
# ---------------------------------------------------------------------------


@pytest.mark.live
def test_live_baostock_suspended_rows_and_delisted_boundary(monkeypatch, tmp_path):
    """live：停牌日返回 tradestatus=0 的行；退市股最后一行 = out_date 之前的最后一个交易日（§3.4）。"""
    monkeypatch.setattr(config, "PATHS", config.Paths.under(tmp_path))
    cal = dm.get_calendar()
    meta = dm.refresh_meta_safe()
    with dm.bs_session():
        raw = dm._fetch_raw_bars(16, 20260101, 20261231)  # 000016 *ST康佳A：2026 年有停牌
        assert (raw["tradestatus"] == "0").any()
        raw = dm._fetch_raw_bars(4, 20260601, 20261231)  # 000004 国华退：out_date = 20260714
        _, out = dm._meta_dates(meta, 4)
        assert out > 0
        assert int(dm._raw_dates(raw)[-1]) == cal.prev_open(out)
        assert dm.check_bars_complete(raw, 4, 20260601, 20261231, meta, cal) is True


@pytest.mark.live
def test_live_cold_start_limit_three(monkeypatch, tmp_path):
    """live：``cold_start(limit=3)`` 试跑（跳过两个核对步骤），检查行数、文件大小与批次目录清理。"""
    monkeypatch.setattr(config, "PATHS", config.Paths.under(tmp_path))
    monkeypatch.setattr(dm, "cross_check", lambda n: {"ok": True, "skipped": "live"})
    monkeypatch.setattr(dm, "verify_adjustment", lambda codes=None: {"ok": True, "skipped": "live"})

    report = dm.cold_start(limit=3)

    assert report["codes_processed"] == 3 and report["rows"] > 0
    assert config.PATHS.daily_file.exists()
    assert report["file_mb"] <= config.STRATEGY.MAX_FILE_MB
    assert not dm._batch_dir().exists()
    assert len(dm.load_state()["cold_start"]["codes_done"]) == report["codes_processed"] == 3

