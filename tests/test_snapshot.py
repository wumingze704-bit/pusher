"""T06 测试：东财快照适配（fetch_snapshot_em / normalize_snapshot_em）与快照校验 validate_snapshot。

fixture ``tests/fixtures/snapshot_em.parquet``：全市场盘后快照（5,583 行），列布局与东财
``stock_zh_a_spot_em`` 一致，成交量单位为「手」。生成 fixture 时本机 IP 被东财 push2 限流，
因此数据取自同时段的新浪全市场快照（同一交易日盘后）并按东财列布局重建：代码去掉 sh/sz/bj
前缀、成交量由股换算为手（÷100 向下取整）、振幅 = (最高 − 最低) / 昨收。适配层只按东财列名
实现；``@pytest.mark.live`` 的 live 测试用于在东京服务器上直接验证东财接口，默认跳过。
"""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm
from tests.helpers import synth_dates

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "snapshot_em.parquet"
TODAY = 20261224


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    """把 config.PATHS 指向临时目录。"""
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


@pytest.fixture
def fast_retry(monkeypatch):
    """去掉重试等待，让重试测试瞬间完成。"""
    monkeypatch.setattr(dm, "_sleep", lambda seconds: None)
    return monkeypatch


# ---------------------------------------------------------------------------
# 适配层：真实快照 fixture
# ---------------------------------------------------------------------------


def test_normalize_snapshot_fixture_columns_units_and_filters():
    raw = pd.read_parquet(FIXTURE)
    assert len(raw) > 4000  # 全市场（含创业板/科创板/北交所/B 股）

    snap = dm.normalize_snapshot_em(raw, TODAY)

    assert list(snap.columns) == list(dm.SNAPSHOT_COLUMNS)
    assert snap["date"].eq(TODAY).all()
    assert len(snap) > 2000 and len(snap) < len(raw)
    # 只保留主板：没有 300/301/688/689/8xx/920/900/200
    assert snap["code"].map(dm.is_main_board).all()
    zfilled = snap["code"].astype(str).str.zfill(6)
    assert not zfilled.str.startswith(("300", "301", "688", "689", "920", "900", "200")).any()
    # 停牌股（成交量 0 或最新价 ≤ 0）被剔除
    assert (snap["volume"] > 0).all() and (snap["close"] > 0).all()
    assert snap["volume"].mod(100).eq(0).all()  # 手 → 股
    # 与原始表逐只对照：单位换算、列映射、ST 标记
    raw_main = raw.copy()
    raw_main["代码"] = pd.to_numeric(raw_main["代码"], errors="coerce")
    raw_main = raw_main[
        raw_main["代码"].notna()
        & raw_main["代码"].astype("int64").map(dm.is_main_board)
        & (pd.to_numeric(raw_main["成交量"], errors="coerce") > 0)
        & (pd.to_numeric(raw_main["最新价"], errors="coerce") > 0)
    ]
    assert len(snap) == len(raw_main)
    merged = snap.merge(raw_main, left_on="code", right_on="代码", suffixes=("", "_raw"))
    assert len(merged) == len(snap)
    assert merged["volume"].to_numpy() == pytest.approx(merged["成交量"].to_numpy() * 100.0)
    assert merged["close"].to_numpy() == pytest.approx(merged["最新价"].to_numpy())
    assert merged["open"].to_numpy() == pytest.approx(merged["今开"].to_numpy())
    assert merged["high"].to_numpy() == pytest.approx(merged["最高"].to_numpy())
    assert merged["low"].to_numpy() == pytest.approx(merged["最低"].to_numpy())
    assert merged["preclose"].to_numpy() == pytest.approx(merged["昨收"].to_numpy())
    assert merged["amount"].to_numpy() == pytest.approx(merged["成交额"].to_numpy())
    # is_st 按名称判断（包含 ST 或 退）
    expected_st = snap["name"].str.upper().str.replace(" ", "").str.contains("ST|退").astype(int)
    assert snap["is_st"].tolist() == expected_st.tolist()
    assert int(snap["is_st"].sum()) > 50  # 真实快照里确实有 ST / 退市整理股票
    assert snap["code"].is_monotonic_increasing
    assert snap.dtypes["code"] == np.int32 and snap.dtypes["date"] == np.int32 and snap.dtypes["is_st"] == np.int8
    # normalize_bars 可以直接吃下（多余的 name 列被忽略）
    table = dm.normalize_bars(snap.drop(columns=["name"]))
    assert table.num_rows == len(snap)


def test_normalize_snapshot_em_synthetic_filters_and_st_flag():
    raw = pd.DataFrame(
        [
            {"代码": "600000", "名称": "浦发银行", "今开": 10.0, "最高": 10.2, "最低": 9.9, "最新价": 10.1, "昨收": 10.0, "成交量": 100, "成交额": 101000.0},
            {"代码": "300750", "名称": "宁德时代", "今开": 200.0, "最高": 205.0, "最低": 198.0, "最新价": 203.0, "昨收": 200.0, "成交量": 500, "成交额": 1e7},
            {"代码": "688981", "名称": "中芯国际", "今开": 50.0, "最高": 51.0, "最低": 49.0, "最新价": 50.5, "昨收": 50.0, "成交量": 300, "成交额": 1e6},
            {"代码": "830799", "名称": "北交所股", "今开": 8.0, "最高": 8.2, "最低": 7.9, "最新价": 8.1, "昨收": 8.0, "成交量": 10, "成交额": 8100.0},
            {"代码": "920001", "名称": "北交所二", "今开": 8.0, "最高": 8.2, "最低": 7.9, "最新价": 8.1, "昨收": 8.0, "成交量": 10, "成交额": 8100.0},
            {"代码": "600001", "名称": "*ST某某", "今开": 3.0, "最高": 3.1, "最低": 2.9, "最新价": 3.0, "昨收": 3.0, "成交量": 50, "成交额": 15000.0},
            {"代码": "000002", "名称": "万科退", "今开": 2.0, "最高": 2.1, "最低": 1.9, "最新价": 2.0, "昨收": 2.0, "成交量": 80, "成交额": 16000.0},
            {"代码": "600003", "名称": "停牌股", "今开": 10.0, "最高": 10.0, "最低": 10.0, "最新价": 10.0, "昨收": 10.0, "成交量": 0, "成交额": 0.0},
            {"代码": "600004", "名称": "停牌缺价", "今开": "-", "最高": "-", "最低": "-", "最新价": "-", "昨收": 10.0, "成交量": 10, "成交额": 0.0},
            {"代码": "600005", "名称": "零价股", "今开": 0.0, "最高": 0.0, "最低": 0.0, "最新价": 0.0, "昨收": 1.0, "成交量": 100, "成交额": 0.0},
        ]
    )

    snap = dm.normalize_snapshot_em(raw, TODAY)

    assert snap["code"].tolist() == [2, 600000, 600001]
    assert snap["is_st"].tolist() == [1, 0, 1]
    by_code = snap.set_index("code")
    assert by_code.loc[600000, "volume"] == 10000.0  # 100 手 → 10,000 股
    assert by_code.loc[600000, "close"] == 10.1
    assert by_code.loc[600000, "name"] == "浦发银行"
    assert by_code.loc[2, "date"] == TODAY

    with pytest.raises(dm.DataIntegrityError):
        dm.normalize_snapshot_em(raw.drop(columns=["最新价"]), TODAY)
    empty = dm.normalize_snapshot_em(raw.iloc[0:0], TODAY)
    assert list(empty.columns) == list(dm.SNAPSHOT_COLUMNS) and len(empty) == 0


# ---------------------------------------------------------------------------
# fetch_snapshot_em：重试与异常
# ---------------------------------------------------------------------------


class FakeAkshare:
    """模拟 akshare 模块：按顺序返回结果或抛出异常，并记录调用次数。"""

    def __init__(self, results: list):
        self.results = list(results)
        self.calls = 0

    def stock_zh_a_spot_em(self):
        self.calls += 1
        item = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(item, BaseException):
            raise item
        return item


def test_fetch_snapshot_em_retries_then_succeeds(fast_retry):
    all_rows = pd.read_parquet(FIXTURE)
    main_board = all_rows[all_rows["代码"].astype(str).str.startswith(("600", "000"))]
    raw = main_board.head(200)
    fake = FakeAkshare([RuntimeError("connection reset"), raw])
    fast_retry.setattr(dm, "_akshare", lambda: fake)

    snap = dm.fetch_snapshot_em(TODAY)

    assert fake.calls == 2
    assert list(snap.columns) == list(dm.SNAPSHOT_COLUMNS)
    assert len(snap) > 0 and snap["date"].eq(TODAY).all()


def test_fetch_snapshot_em_raises_after_all_retries(fast_retry):
    fake = FakeAkshare([RuntimeError("blocked")])
    fast_retry.setattr(dm, "_akshare", lambda: fake)
    with pytest.raises(dm.DataSourceError):
        dm.fetch_snapshot_em(TODAY)
    assert fake.calls == int(config.RETRIES) + 1

    empty = FakeAkshare([pd.DataFrame()])  # 空结果同样按失败重试
    fast_retry.setattr(dm, "_akshare", lambda: empty)
    with pytest.raises(dm.DataSourceError):
        dm.fetch_snapshot_em(TODAY)
    assert empty.calls == int(config.RETRIES) + 1


# ---------------------------------------------------------------------------
# validate_snapshot
# ---------------------------------------------------------------------------

HIST_CODES = [600000 + i for i in range(100)]
VALIDATE_DAY = 20240109


def _write_history() -> None:
    """写入 5 个交易日 × 100 只股票的历史成交（收盘 10.00 起、成交量 1,000,000 股）。"""
    dates = synth_dates(5)
    rows = []
    for j, code in enumerate(HIST_CODES):
        close = round(10.0 + j * 0.01, 2)
        for day in dates:
            rows.append(
                {
                    "code": code,
                    "date": int(day),
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "preclose": close,
                    "volume": 1_000_000.0,
                    "amount": 1_000_000.0 * close,
                    "is_st": 0,
                }
            )
    dm.write_daily(dm.normalize_bars(pd.DataFrame(rows)))


def _snap_rows(codes: list[int], close: float = 10.50, volume: float = 2_000_000.0) -> pd.DataFrame:
    """构造标准列快照：价格/成交量与历史不同（避免被判为旧数据）。"""
    return pd.DataFrame(
        [
            {
                "code": int(code),
                "date": VALIDATE_DAY,
                "name": f"测试{code}",
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "preclose": round(close - 0.05, 2),
                "volume": volume,
                "amount": volume * close,
                "is_st": 0,
            }
            for code in codes
        ]
    )


def test_validate_snapshot_accepts_valid_snapshot(temp_paths):
    _write_history()
    snap = _snap_rows(HIST_CODES)

    warnings = dm.validate_snapshot(snap, dm.last_rows())

    assert warnings == []
    assert len(snap) == 100


def test_validate_snapshot_rejects_stale_data(temp_paths):
    _write_history()
    rows = []
    for j, code in enumerate(HIST_CODES):
        same = j < 60  # 60% 的股票与库中最后一行完全相同
        close = round(10.0 + j * 0.01, 2) if same else round(11.0 + j * 0.01, 2)
        rows.append(
            {
                "code": code,
                "date": VALIDATE_DAY,
                "name": f"测试{code}",
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "preclose": close,
                "volume": 1_000_000.0 if same else 2_000_000.0,
                "amount": 1_000_000.0 * close,
                "is_st": 0,
            }
        )
    snap = pd.DataFrame(rows)

    with pytest.raises(dm.DataIntegrityError, match="旧数据"):
        dm.validate_snapshot(snap, dm.last_rows())


def test_validate_snapshot_rejects_insufficient_rows(temp_paths):
    _write_history()
    snap = _snap_rows(HIST_CODES[:50])  # 只有 50% 的股票

    with pytest.raises(dm.DataIntegrityError, match="行数不足"):
        dm.validate_snapshot(snap, dm.last_rows())



def test_validate_snapshot_drops_bad_row_with_warning(temp_paths):
    _write_history()
    snap = _snap_rows(HIST_CODES)
    snap.loc[snap["code"] == 600007, "low"] = 10.90  # low > high

    warnings = dm.validate_snapshot(snap, dm.last_rows())

    assert len(snap) == 99
    assert 600007 not in set(snap["code"].tolist())
    assert len(warnings) == 1
    assert "600007" in warnings[0] and "不合理" in warnings[0]
    assert snap.index.tolist() == list(range(99))


def test_validate_snapshot_rejects_too_many_bad_rows(temp_paths):
    _write_history()
    snap = _snap_rows(HIST_CODES)
    snap.loc[snap["code"].isin([600001, 600002]), "low"] = 10.90  # 2% 不合理 → 超过 1%

    with pytest.raises(dm.DataIntegrityError, match="1%"):
        dm.validate_snapshot(snap, dm.last_rows())


def test_validate_snapshot_limit_check_skips_st_and_new_stocks(temp_paths):
    _write_history()
    meta = pd.DataFrame(
        [
            {"code": 600000, "name": "老股", "ipo_date": 20000101, "out_date": 0, "updated": VALIDATE_DAY},
            {"code": 600003, "name": "新股", "ipo_date": 20240105, "out_date": 0, "updated": VALIDATE_DAY},
        ]
    )
    dm._write_atomic(dm._meta_to_table(meta), config.PATHS.meta_file)
    snap = _snap_rows(HIST_CODES)
    cols = ["preclose", "open", "high", "low", "close"]
    # 600000：非 ST、非新股，涨 12% → 不合理，剔除
    snap.loc[snap["code"] == 600000, cols] = [10.0, 10.2, 11.2, 10.1, 11.2]
    # 600001：ST，涨 12% → 不检查涨跌幅，保留
    snap.loc[snap["code"] == 600001, cols + ["is_st"]] = [10.0, 10.2, 11.2, 10.1, 11.2, 1]
    # 600003：新股（4 天前上市），涨 20% → 保留
    snap.loc[snap["code"] == 600003, cols] = [10.0, 10.1, 12.0, 10.0, 12.0]

    warnings = dm.validate_snapshot(snap, dm.last_rows())

    assert 600000 not in set(snap["code"].tolist())
    assert {600001, 600003} <= set(snap["code"].tolist())
    assert len(snap) == 99
    assert any("涨跌幅" in w for w in warnings)


def test_validate_snapshot_requires_columns_and_nonempty(temp_paths):
    snap = _snap_rows(HIST_CODES[:5])
    with pytest.raises(dm.DataIntegrityError):
        dm.validate_snapshot(snap.drop(columns=["preclose"]), None)
    with pytest.raises(dm.DataIntegrityError):
        dm.validate_snapshot(snap.iloc[0:0], None)


def test_validate_snapshot_without_history_skips_row_count_check(temp_paths):
    snap = _snap_rows(HIST_CODES[:10])  # daily.parquet 不存在

    warnings = dm.validate_snapshot(snap, None)

    assert any("跳过快照行数检查" in w for w in warnings)
    assert len(snap) == 10


@pytest.mark.live
def test_live_fetch_snapshot_em():
    """live：实际调用东财快照（需要联网；在东京服务器上执行，默认跳过）。"""
    started = time.perf_counter()
    snap = dm.fetch_snapshot_em(dm._today())
    elapsed = time.perf_counter() - started
    assert len(snap) > 2000
    assert snap["code"].map(dm.is_main_board).all()
    assert (snap["volume"] > 0).all() and (snap["close"] > 0).all()
    assert elapsed < 120.0

