"""T02 测试：BaoStock 会话、交易日历、股票元数据（不联网；live 测试默认跳过）。"""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import baostock
import baostock.common.contants as bs_cons

import config
import data_manager as dm


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeResult:
    """模拟 baostock 的 ResultData：分页读取 + 中途报错。"""

    def __init__(self, fields, rows, error_code="0", error_msg="", fail_after=None, mid_error="10002007"):
        self.fields = list(fields)
        self._rows = [list(r) for r in rows]
        self.error_code = error_code
        self.error_msg = error_msg
        self._fail_after = fail_after
        self._mid_error = mid_error
        self._idx = 0

    def next(self) -> bool:
        if self._fail_after is not None and self._idx >= self._fail_after:
            self.error_code = self._mid_error
            self.error_msg = "read interrupted"
            return False
        return self._idx < len(self._rows)

    def get_row_data(self):
        row = self._rows[self._idx]
        self._idx += 1
        return row


def queue(*items):
    """返回一个 handler：按顺序弹出结果，最后一项重复使用；异常实例直接抛出。"""
    items = list(items)

    def _handler(*args, **kwargs):
        item = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(*args, **kwargs)
        return item

    return _handler


class FakeBs:
    """模拟 baostock 模块：记录 login/logout 与查询调用。"""

    def __init__(self, handlers: dict | None = None, login_error: str = "0"):
        self.handlers = dict(handlers or {})
        self.login_error = login_error
        self.login_count = 0
        self.logout_count = 0
        self.calls: list[tuple[str, tuple, dict]] = []

    def login(self):
        self.login_count += 1
        msg = "" if self.login_error == "0" else "login failed"
        return SimpleNamespace(error_code=self.login_error, error_msg=msg)

    def logout(self):
        self.logout_count += 1
        return SimpleNamespace(error_code="0")

    def __getattr__(self, name):
        if name not in self.handlers:
            raise AttributeError(name)

        def _call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            handler = self.handlers[name]
            return handler(*args, **kwargs) if callable(handler) else handler

        return _call


@pytest.fixture(autouse=True)
def _reset_bs():
    """每个用例前后都清空会话状态并恢复 socket 默认超时。"""
    dm.reset_bs_stats()
    prev_timeout = socket.getdefaulttimeout()
    yield
    dm.reset_bs_stats()
    socket.setdefaulttimeout(prev_timeout)


@pytest.fixture
def fast_bs(monkeypatch):
    """去掉请求间隔与退避等待，让重试测试瞬间完成。"""
    monkeypatch.setattr(config, "BS_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    """把 config.PATHS 指向临时目录。"""
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


TRADE_DATE_FIELDS = ["calendar_date", "is_trading_day"]
TRADE_DATE_ROWS = [
    ["2025-09-29", "1"],
    ["2025-09-30", "1"],
    ["2025-10-01", "0"],
    ["2025-10-02", "0"],
]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code,expected",
    [
        (600000, True),
        (601398, True),
        (603288, True),
        (605001, True),
        (1, True),  # 000001
        (2001, True),  # 002001
        (300750, False),
        (301001, False),
        (688981, False),
        (689009, False),
        (830799, False),
        (430047, False),
        (920001, False),
        (900901, False),
        (200002, False),
    ],
)
def test_is_main_board(code, expected):
    assert dm.is_main_board(code) is expected


def test_bs_code_roundtrip():
    assert dm.parse_bs_code("sh.600000") == 600000
    assert dm.parse_bs_code("SZ.000001") == 1
    assert dm.to_bs_code(600000) == "sh.600000"
    assert dm.to_bs_code(1) == "sz.000001"
    assert dm.to_bs_code(300750) == "sz.300750"
    with pytest.raises(ValueError):
        dm.parse_bs_code("600000")


# ---------------------------------------------------------------------------
# bs_query（§2.4 B1–B6）
# ---------------------------------------------------------------------------


def test_bs_query_relogin_on_error_code(monkeypatch, fast_bs):
    bad = FakeResult(TRADE_DATE_FIELDS, [], error_code="10002007", error_msg="recv sock fail")
    good = FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS)
    fake = FakeBs({"query_trade_dates": queue(bad, good)})
    monkeypatch.setattr(dm, "bs", fake)

    frame = dm.bs_query("query_trade_dates", start_date="2025-09-29", end_date="2025-10-02")

    assert frame.shape == (4, 2)
    assert frame["calendar_date"].tolist()[0] == "2025-09-29"
    assert fake.login_count == 2  # 初始登录 + 失败后重新登录
    assert dm.bs_stats()["relogins"] == 1
    assert any("重试" in reason for reason in dm.bs_stats()["reasons"])


def test_bs_query_mid_read_error_discards_partial(monkeypatch, fast_bs):
    broken = FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS, fail_after=2)
    good = FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS)
    fake = FakeBs({"query_trade_dates": queue(broken, good)})
    monkeypatch.setattr(dm, "bs", fake)

    frame = dm.bs_query("query_trade_dates")

    # 第一次只读到前 2 行就报错，已读部分全部丢弃；返回的是重试后的完整结果
    assert frame.shape == (4, 2)
    assert len(fake.calls) == 2


def test_bs_query_socket_timeout_relogin(monkeypatch, fast_bs):
    timeout = socket.timeout("timed out")
    fake = FakeBs({"query_trade_dates": queue(timeout, FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS))})
    monkeypatch.setattr(dm, "bs", fake)

    frame = dm.bs_query("query_trade_dates")

    assert frame.shape == (4, 2)
    assert dm.bs_stats()["relogins"] == 1
    assert dm.bs_stats()["reasons"][0].startswith("query_trade_dates 重试")


def test_bs_query_raises_after_retries_never_empty(monkeypatch, fast_bs):
    monkeypatch.setattr(config, "BS_RETRIES", 2)
    fake = FakeBs({"query_trade_dates": queue(socket.timeout("timed out"))})
    monkeypatch.setattr(dm, "bs", fake)

    with pytest.raises(dm.DataSourceError) as excinfo:
        dm.bs_query("query_trade_dates")

    assert len(fake.calls) == 3  # 1 次 + 2 次重试
    assert fake.login_count == 3
    assert dm.bs_stats()["relogins"] == 2
    assert "连续 3 次失败" in str(excinfo.value)


def test_bs_query_unknown_method(monkeypatch):
    monkeypatch.setattr(dm, "bs", FakeBs({}))
    with pytest.raises(dm.DataSourceError):
        dm.bs_query("query_not_exists")


def test_bs_query_relogin_every_200_requests(monkeypatch, fast_bs):
    fake = FakeBs({"query_trade_dates": queue(lambda *a, **k: FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS))})
    monkeypatch.setattr(dm, "bs", fake)

    for _ in range(200):
        dm.bs_query("query_trade_dates")

    stats = dm.bs_stats()
    assert stats["requests"] == 200
    assert stats["logins"] == 2  # 初始登录 + 第 200 次后的主动重新登录
    assert stats["relogins"] == 1
    assert "200" in stats["reasons"][0]


def test_bs_query_error_code_result_is_not_data(monkeypatch, fast_bs):
    monkeypatch.setattr(config, "BS_RETRIES", 0)
    bad = FakeResult(TRADE_DATE_FIELDS, [["2025-09-29", "1"]], error_code="10001001", error_msg="no login")
    fake = FakeBs({"query_trade_dates": queue(bad)})
    monkeypatch.setattr(dm, "bs", fake)
    with pytest.raises(dm.DataSourceError):
        dm.bs_query("query_trade_dates")
    assert fake.logout_count == 1


def test_bs_session_logs_in_and_out(monkeypatch, fast_bs):
    fake = FakeBs({"query_trade_dates": queue(lambda *a, **k: FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS))})
    monkeypatch.setattr(dm, "bs", fake)
    prev = socket.getdefaulttimeout()

    with dm.bs_session() as stats:
        dm.bs_query("query_trade_dates")
        with dm.bs_session():  # 嵌套复用同一连接，不重复登录
            dm.bs_query("query_trade_dates")
        assert stats.logins == 1

    assert fake.login_count == 1
    assert fake.logout_count == 1
    assert socket.getdefaulttimeout() == prev


def test_bs_login_failure_raises(monkeypatch, fast_bs):
    monkeypatch.setattr(config, "BS_RETRIES", 0)
    good = lambda *a, **k: FakeResult(TRADE_DATE_FIELDS, TRADE_DATE_ROWS)  # noqa: E731
    fake = FakeBs({"query_trade_dates": queue(good)}, login_error="10002007")
    monkeypatch.setattr(dm, "bs", fake)
    with pytest.raises(dm.DataSourceError):
        dm.bs_query("query_trade_dates")
    assert fake.calls == []


def test_bs_query_timeout_with_silent_local_socket(monkeypatch, fast_bs):
    """B2：本地哑 socket 只接受连接不回复；bs_query 应在 BS_TIMEOUT 后按超时失败而不是卡死。"""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    port = server.getsockname()[1]
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def _accept_loop():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
                accepted.append(conn)  # 保持连接但永不回复
            except (socket.timeout, OSError):
                continue

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    monkeypatch.setattr(bs_cons, "BAOSTOCK_SERVER_IP", "127.0.0.1")
    monkeypatch.setattr(bs_cons, "BAOSTOCK_VIP_SERVER_IP", "127.0.0.1")
    monkeypatch.setattr(bs_cons, "BAOSTOCK_SERVER_PORT", port)
    monkeypatch.setattr(config, "BS_TIMEOUT", 2.0)
    monkeypatch.setattr(config, "BS_RETRIES", 0)
    try:
        started = time.monotonic()
        with pytest.raises(dm.DataSourceError):
            dm.bs_query("query_trade_dates", start_date="2025-01-01", end_date="2025-01-10")
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        thread.join(timeout=2)
        for conn in accepted:
            conn.close()
        server.close()
    assert 1.5 <= elapsed < 8.0, f"超时应在约 2 秒后触发，实际 {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# 交易日历（§2.3）
# ---------------------------------------------------------------------------

FIXTURE_DAYS = [20250925, 20250926, 20250929, 20250930, 20251009, 20251010]


def _fixture_calendar(source: str = "fixture", covers_until: int = 20251031):
    all_days = FIXTURE_DAYS + [20250927, 20250928, 20251001, 20251008]
    return dm.Calendar(dates=np.array(FIXTURE_DAYS), covers_until=covers_until, source=source, all_dates=all_days)


def test_calendar_prev_next_open_across_weekend_and_holiday():
    cal = _fixture_calendar()
    assert cal.is_open(20250930) is True
    assert cal.is_open(20251001) is False  # 国庆休市
    assert cal.is_open(20250928) is False  # 周日
    assert cal.prev_open(20250929) == 20250926  # 跨周末
    assert cal.prev_open(20251009) == 20250930  # 跨国庆长假
    assert cal.next_open(20250926) == 20250929
    assert cal.next_open(20250930) == 20251009
    assert cal.next_open(20250927) == 20250929  # 非交易日输入
    with pytest.raises(dm.DataSourceError):
        cal.prev_open(20250925)
    with pytest.raises(dm.DataSourceError):
        cal.next_open(20251010)


def test_calendar_nth_back():
    cal = _fixture_calendar()
    assert cal.nth_back(20251009, 0) == 20251009
    assert cal.nth_back(20251009, 1) == 20250930
    assert cal.nth_back(20251009, 2) == 20250929
    assert cal.nth_back(20251009, 3) == 20250926
    assert cal.nth_back(20251009, 4) == 20250925
    assert cal.nth_back(20251001, 0) == 20250930  # 非交易日输入：取此前最近交易日
    assert cal.nth_back(20251001, 1) == 20250929
    with pytest.raises(dm.DataSourceError):
        cal.nth_back(20251009, 5)
    with pytest.raises(ValueError):
        cal.nth_back(20251009, -1)


def test_extend_calendar_forward_covers_30_days_and_skips_fixed_holidays():
    """数据源只到 20261231 时，向后外推到今天 + 30 个自然日；元旦（固定节假日）与周末不算交易日。"""
    dates = np.array([20261230, 20261231], dtype=np.int32)
    flags = np.array([1, 1])
    all_dates, open_flags, assumed_from = dm._extend_calendar_forward(20261225, dates, flags)
    assert assumed_from == 20270101
    assert int(all_dates.max()) == 20270124  # 20261225 + 30 个自然日
    mapping = dict(zip(all_dates.tolist(), open_flags.tolist()))
    assert mapping[20261230] == 1 and mapping[20261231] == 1
    assert mapping[20270101] == 0  # 元旦：固定节假日
    assert mapping[20270102] == 0 and mapping[20270103] == 0  # 周末
    assert mapping[20270104] == 1  # 周一：暂定交易日


def test_extend_calendar_forward_noop_when_source_covers_target():
    """数据源已覆盖到今天 + 30 天时不做外推（assumed_from=0）。"""
    dates = np.array([20261230, 20270124], dtype=np.int32)
    all_dates, open_flags, assumed_from = dm._extend_calendar_forward(20261225, dates, np.array([1, 1]))
    assert assumed_from == 0
    assert all_dates.tolist() == [20261230, 20270124]
    assert open_flags.tolist() == [1, 1]


def test_calendar_assumed_from_roundtrip(monkeypatch, temp_paths):
    """外推信息（assumed_from / covers_until / source）随 calendar.parquet 元数据持久化并读回。"""
    all_dates = np.array([20261224, 20261225, 20261228, 20270101, 20270104], dtype=np.int32)
    cal = dm.Calendar(
        dates=np.array([20261224, 20261225, 20261228, 20270104], dtype=np.int32),
        covers_until=20270124, source="baostock+assumed", all_dates=all_dates, assumed_from=20270101,
    )
    dm._save_calendar(cal)
    loaded = dm._load_calendar()
    assert loaded is not None
    assert loaded.assumed_from == 20270101 and loaded.covers_until == 20270124
    assert loaded.source == "baostock+assumed"
    assert dm.is_assumed_trading_day(loaded, 20270104) is True
    assert dm.is_assumed_trading_day(loaded, 20261228) is False
    assert dm.is_assumed_trading_day(cal, 20261225) is False


def test_is_no_market_today_reads_snapshot_error_text():
    assert dm.is_no_market_today(dm.DataIntegrityError("腾讯行情有 3 只股票的时间戳不是 20261225 日 15:00 之后"))
    assert dm.is_no_market_today(dm.DataSourceError("所有快照数据源都失败：tx：DataIntegrityError: 快照疑似旧数据"))
    assert not dm.is_no_market_today(dm.DataIntegrityError("快照行数不足"))
    assert not dm.is_no_market_today(None)


def test_get_calendar_prefers_baostock(monkeypatch, temp_paths):
    monkeypatch.setattr(dm, "_today", lambda: 20251015)
    cal = _fixture_calendar("baostock")
    called: list[str] = []
    monkeypatch.setattr(dm, "_fetch_calendar_baostock", lambda today: (called.append("bs"), cal)[1])
    monkeypatch.setattr(dm, "_fetch_calendar_sina", lambda today: (called.append("sina"), cal)[1])

    got = dm.get_calendar()

    assert got.source == "baostock"
    assert called == ["bs"]
    assert temp_paths.calendar_file.exists()
    cached = dm._load_calendar()
    assert cached is not None and cached.source == "baostock" and cached.covers_until == 20251031
    assert cached.dates.tolist() == FIXTURE_DAYS


def test_get_calendar_falls_back_to_sina(monkeypatch, temp_paths, caplog):
    monkeypatch.setattr(dm, "_today", lambda: 20251015)
    cal = _fixture_calendar("sina")

    def _fail(today):
        raise dm.DataSourceError("baostock down")

    monkeypatch.setattr(dm, "_fetch_calendar_baostock", _fail)
    monkeypatch.setattr(dm, "_fetch_calendar_sina", lambda today: cal)

    with caplog.at_level("WARNING", logger="data_manager"):
        got = dm.get_calendar()

    assert got.source == "sina"
    assert any("baostock" in rec.message for rec in caplog.records)


def test_get_calendar_uses_cache_and_warns(monkeypatch, temp_paths, caplog):
    monkeypatch.setattr(dm, "_today", lambda: 20251015)
    dm._save_calendar(_fixture_calendar("sina"))  # 有效缓存（覆盖到 20251031）

    def _fail(today):
        raise dm.DataSourceError("down")

    monkeypatch.setattr(dm, "_fetch_calendar_baostock", _fail)
    monkeypatch.setattr(dm, "_fetch_calendar_sina", _fail)

    with caplog.at_level("WARNING", logger="data_manager"):
        got = dm.get_calendar()

    assert got.source == "sina"
    assert got.dates.tolist() == FIXTURE_DAYS
    assert any("本地缓存" in rec.message for rec in caplog.records)


def test_get_calendar_stale_cache_raises(monkeypatch, temp_paths):
    monkeypatch.setattr(dm, "_today", lambda: 20251115)
    dm._save_calendar(_fixture_calendar("sina", covers_until=20251031))

    def _fail(today):
        raise dm.DataSourceError("down")

    monkeypatch.setattr(dm, "_fetch_calendar_baostock", _fail)
    monkeypatch.setattr(dm, "_fetch_calendar_sina", _fail)

    with pytest.raises(dm.DataSourceError) as excinfo:
        dm.get_calendar()
    assert "未覆盖今天" in str(excinfo.value)


def test_get_calendar_no_cache_no_source_raises(monkeypatch, temp_paths):
    monkeypatch.setattr(dm, "_today", lambda: 20251015)

    def _fail(today):
        raise dm.DataSourceError("down")

    monkeypatch.setattr(dm, "_fetch_calendar_baostock", _fail)
    monkeypatch.setattr(dm, "_fetch_calendar_sina", _fail)
    with pytest.raises(dm.DataSourceError):
        dm.get_calendar()


def test_get_calendar_refresh_false_skips_sources(monkeypatch, temp_paths):
    monkeypatch.setattr(dm, "_today", lambda: 20251015)
    dm._save_calendar(_fixture_calendar("cache"))

    def _boom(today):
        raise AssertionError("refresh=False 时不应访问数据源")

    monkeypatch.setattr(dm, "_fetch_calendar_baostock", _boom)
    monkeypatch.setattr(dm, "_fetch_calendar_sina", _boom)

    got = dm.get_calendar(refresh=False)
    assert got.source == "cache"


# ---------------------------------------------------------------------------
# 股票元数据（§2.3、§3.2）
# ---------------------------------------------------------------------------

META_FIELDS = ["code", "code_name", "ipoDate", "outDate", "type", "status"]
META_ROWS = [
    ["sh.600000", "浦发银行", "1999-11-10", "", "1", "1"],
    ["sz.000001", "平安银行", "1991-04-03", "", "1", "1"],
    ["sh.600001", "邯郸钢铁", "1998-01-22", "2010-02-10", "1", "0"],  # 已退市
    ["sh.688981", "中芯国际", "2020-07-16", "", "1", "1"],  # 科创板，排除
    ["sz.300750", "宁德时代", "2018-06-11", "", "1", "1"],  # 创业板，排除
    ["sh.510300", "沪深300ETF", "2012-05-28", "", "2", "1"],  # 基金，排除
]


def _meta_result():
    return FakeResult(META_FIELDS, META_ROWS)


def test_normalize_meta_filters_main_board_and_keeps_delisted():
    raw = pd.DataFrame(META_ROWS, columns=META_FIELDS)
    meta = dm._normalize_meta(raw, 20251224)

    assert meta["code"].tolist() == [1, 600000, 600001]
    assert set(meta.columns) == {"code", "name", "ipo_date", "out_date", "updated"}
    row = meta.set_index("code").loc[600001]
    assert row["out_date"] == 20100210
    assert row["ipo_date"] == 19980122
    assert meta["updated"].tolist() == [20251224, 20251224, 20251224]
    assert meta.loc[meta["code"] == 600000, "out_date"].item() == 0


def test_normalize_meta_missing_columns_raises():
    raw = pd.DataFrame([["sh.600000", "浦发银行"]], columns=["code", "code_name"])
    with pytest.raises(dm.DataSourceError):
        dm._normalize_meta(raw, 20251224)


def test_refresh_meta_safe_writes_and_falls_back_to_cache(monkeypatch, temp_paths, caplog):
    monkeypatch.setattr(dm, "_today", lambda: 20251224)
    fake = FakeBs({"query_stock_basic": queue(_meta_result())})
    monkeypatch.setattr(dm, "bs", fake)
    monkeypatch.setattr(config, "BS_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)

    meta = dm.refresh_meta_safe()

    assert meta["code"].tolist() == [1, 600000, 600001]
    assert temp_paths.meta_file.exists()
    assert int((meta["out_date"] > 0).sum()) == 1

    # 第二次刷新失败 → 返回缓存并记录警告
    fake.handlers["query_stock_basic"] = queue(socket.timeout("timed out"))
    monkeypatch.setattr(config, "BS_RETRIES", 0)
    with caplog.at_level("WARNING", logger="data_manager"):
        cached = dm.refresh_meta_safe()
    assert cached["code"].tolist() == [1, 600000, 600001]
    assert any("本地缓存" in rec.message for rec in caplog.records)


def test_refresh_meta_safe_without_cache_raises(monkeypatch, temp_paths):
    monkeypatch.setattr(dm, "_today", lambda: 20251224)
    monkeypatch.setattr(config, "BS_RETRIES", 0)
    monkeypatch.setattr(config, "BS_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)
    fake = FakeBs({"query_stock_basic": queue(socket.timeout("timed out"))})
    monkeypatch.setattr(dm, "bs", fake)
    with pytest.raises(dm.DataSourceError):
        dm.refresh_meta_safe()


# ---------------------------------------------------------------------------
# live 测试（需要联网，默认跳过：pytest -m live）
# ---------------------------------------------------------------------------


@pytest.mark.live
def test_live_calendar_2025_october():
    cal = dm.get_calendar(refresh=True)
    assert cal.is_open(20250930) is True
    assert cal.is_open(20251001) is False
    assert cal.covers_until >= dm._today()


@pytest.mark.live
def test_live_refresh_meta_safe(monkeypatch, temp_paths):
    meta = dm.refresh_meta_safe()
    assert 3000 <= len(meta) <= 3600
    assert set(meta.columns) == {"code", "name", "ipo_date", "out_date", "updated"}
    assert int((meta["out_date"] > 0).sum()) > 0  # 含已退市股票
    assert meta["code"].map(dm.is_main_board).all()
