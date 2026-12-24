"""T03 测试：Parquet 存储层（SCHEMA、写入/读取、upsert、prune、last_rows、normalize_bars、g_base）。"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import config
import data_manager as dm

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    """把 config.PATHS 指向临时目录。"""
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


def bar_frame(rows: list[dict]) -> pd.DataFrame:
    """构造以元为单位的标准列 DataFrame。"""
    base = {
        "code": 600000,
        "date": 20250102,
        "open": 10.0,
        "high": 10.2,
        "low": 9.8,
        "close": 10.1,
        "preclose": 10.0,
        "volume": 100000.0,
        "amount": 1010000.0,
        "is_st": 0,
    }
    frames = []
    for row in rows:
        merged = dict(base)
        merged.update(row)
        frames.append(merged)
    return pd.DataFrame(frames)


def test_write_read_schema_dtypes_exact(temp_paths):
    table = dm.normalize_bars(
        bar_frame(
            [
                {"code": 600000, "date": 20250102, "open": 10.005, "close": 10.1},
                {"code": 1, "date": 20250103, "open": 5.0, "close": 5.05, "is_st": 1},
            ]
        )
    )
    dm.write_daily(table)

    got = dm.read_daily()

    assert got.schema.equals(dm.SCHEMA)
    assert [f.name for f in dm.SCHEMA] == [
        "code",
        "date",
        "open",
        "high",
        "low",
        "close",
        "preclose",
        "volume",
        "amount",
        "is_st",
    ]
    assert got.column("code").type == pa.int32()
    assert got.column("date").type == pa.int32()
    for col in dm.PRICE_COLUMNS:
        assert got.column(col).type == pa.int32()
    assert got.column("volume").type == pa.int64()
    assert got.column("amount").type == pa.int64()
    assert got.column("is_st").type == pa.int8()
    # 10.005 元 → 1001 分（不受浮点误差影响），且按 (code, date) 排序
    by_code = dict(zip(got.column("code").to_pylist(), got.column("open").to_pylist()))
    assert by_code[600000] == 1001
    assert got.column("code").to_pylist() == [1, 600000]


def test_normalize_bars_half_up_rounding():
    table = dm.normalize_bars(
        bar_frame(
            [
                {"open": 10.005, "high": 9.994, "low": 0.125, "close": 8.235, "preclose": 100.0},
                {"open": -0.0, "high": 0.0, "low": 0.0, "close": 0.0, "preclose": 0.0},
            ]
        )
    )
    row0 = {name: table.column(name).to_pylist()[0] for name in dm.SCHEMA.names}
    assert row0["open"] == 1001
    assert row0["high"] == 999
    assert row0["low"] == 13
    assert row0["close"] == 824
    assert row0["preclose"] == 10000


def test_normalize_bars_rounds_volume_and_amount():
    table = dm.normalize_bars(bar_frame([{"volume": 1234.6, "amount": 1010000.5, "is_st": True}]))
    assert table.column("volume").to_pylist() == [1235]
    assert table.column("amount").to_pylist() == [1010001]
    assert table.column("is_st").to_pylist() == [1]


def test_normalize_bars_rejects_missing_or_nan():
    with pytest.raises(dm.DataIntegrityError):
        dm.normalize_bars(bar_frame([{}]).drop(columns=["preclose"]))
    with pytest.raises(dm.DataIntegrityError):
        dm.normalize_bars(bar_frame([{"close": float("nan")}]))
    with pytest.raises(dm.DataIntegrityError):
        dm.normalize_bars(bar_frame([{"open": ""}]))
    with pytest.raises(dm.DataIntegrityError):
        dm.normalize_bars(bar_frame([{"volume": None}]))


def test_normalize_bars_empty_and_missing_is_st():
    empty = dm.normalize_bars(bar_frame([{}]).iloc[0:0])
    assert empty.num_rows == 0
    assert empty.schema.equals(dm.SCHEMA)

    table = dm.normalize_bars(bar_frame([{}]).drop(columns=["is_st"]))
    assert table.column("is_st").to_pylist() == [0]


def test_upsert_dedupes_and_prefers_new(temp_paths):
    base = dm.normalize_bars(
        bar_frame(
            [
                {"code": 600000, "date": 20250102, "close": 10.1},
                {"code": 600000, "date": 20250103, "close": 10.2},
                {"code": 1, "date": 20250102, "close": 5.0},
            ]
        )
    )
    new = dm.normalize_bars(
        bar_frame(
            [
                {"code": 600000, "date": 20250103, "close": 10.9},  # 覆盖
                {"code": 1, "date": 20250102, "close": 5.5},  # 覆盖
                {"code": 1, "date": 20250106, "close": 5.6},  # 新增
            ]
        )
    )

    merged = dm.upsert(base, new)

    assert merged.num_rows == 4
    assert merged.column("code").to_pylist() == [1, 1, 600000, 600000]
    assert merged.column("date").to_pylist() == [20250102, 20250106, 20250102, 20250103]
    keys = zip(merged.column("code").to_pylist(), merged.column("date").to_pylist())
    closes = dict(zip(keys, merged.column("close").to_pylist()))
    assert closes[(600000, 20250103)] == 1090
    assert closes[(1, 20250102)] == 550
    assert closes[(600000, 20250102)] == 1010

    # 重复 upsert 同一份数据，行数不变
    again = dm.upsert(merged, new)
    assert again.num_rows == 4

    # 空表边界
    empty = dm.normalize_bars(bar_frame([{}]).iloc[0:0])
    assert dm.upsert(empty, new).num_rows == 3
    assert dm.upsert(merged, empty).num_rows == 4


def test_upsert_rejects_wrong_schema():
    with pytest.raises(ValueError):
        dm.upsert(pa.table({"code": [1], "date": [20250102]}), pa.table({"code": [1], "date": [20250102]}))


def test_prune_keeps_recent_rows(temp_paths):
    table = dm.normalize_bars(
        bar_frame(
            [
                {"date": 20250102},
                {"date": 20250103},
                {"date": 20250106},
            ]
        )
    )
    kept = dm.prune(table, 20250103)
    assert kept.column("date").to_pylist() == [20250103, 20250106]
    assert dm.prune(table, 20991231).num_rows == 0


def test_write_daily_failure_keeps_old_file_and_backup(temp_paths, monkeypatch):
    _real_write_table = dm.pq.write_table
    v1 = dm.normalize_bars(bar_frame([{"date": 20250102, "close": 10.1}]))
    v2 = dm.normalize_bars(bar_frame([{"date": 20250102, "close": 10.2}, {"date": 20250103, "close": 10.3}]))
    dm.write_daily(v1)
    dm.write_daily(v2)
    bak = temp_paths.daily_file.with_name("daily.parquet.bak")
    assert bak.exists()

    def _boom(table, path, **kwargs):
        Path(path).write_bytes(b"partial")
        raise RuntimeError("disk full")

    monkeypatch.setattr(dm.pq, "write_table", _boom)
    with pytest.raises(RuntimeError):
        dm.write_daily(dm.normalize_bars(bar_frame([{"date": 20250106, "close": 99.0}])))
    monkeypatch.setattr(dm.pq, "write_table", _real_write_table)

    # 原文件不受影响，.bak 仍在，tmp 已清理
    assert dm.read_daily().column("close").to_pylist() == [1020, 1030]
    assert bak.exists()
    assert not temp_paths.daily_file.with_name("daily.parquet.tmp").exists()
    assert pq.read_table(bak).column("close").to_pylist() == [1010]


def test_read_daily_columns_and_date_range(temp_paths):
    dm.write_daily(
        dm.normalize_bars(
            bar_frame(
                [
                    {"code": 600000, "date": 20250102},
                    {"code": 600000, "date": 20250103},
                    {"code": 600000, "date": 20250106},
                    {"code": 1, "date": 20250103},
                ]
            )
        )
    )

    got = dm.read_daily(columns=["code", "close"], date_from=20250103, date_to=20250103)
    assert got.column_names == ["code", "close"]
    assert got.num_rows == 2

    only_from = dm.read_daily(columns=["date", "close"], date_from=20250106)
    assert only_from.num_rows == 1
    assert only_from.column("date").to_pylist() == [20250106]

    with pytest.raises(ValueError):
        dm.read_daily(columns=["nope"])


def test_read_daily_missing_file_raises(temp_paths):
    with pytest.raises(dm.DataSourceError):
        dm.read_daily()


def test_last_rows(temp_paths):
    dm.write_daily(
        dm.normalize_bars(
            bar_frame(
                [
                    {"code": 600000, "date": 20250103, "close": 10.3, "volume": 300.0},
                    {"code": 600000, "date": 20250102, "close": 10.2, "volume": 200.0},
                    {"code": 1, "date": 20250102, "close": 5.0, "volume": 100.0},
                ]
            )
        )
    )

    rows = dm.last_rows()

    assert rows.columns.tolist() == ["code", "date", "close", "volume"]
    assert rows["code"].tolist() == [1, 600000]
    assert rows["date"].tolist() == [20250102, 20250103]
    assert rows["close"].tolist() == [500, 1030]
    assert rows["volume"].tolist() == [100, 300]
    assert rows.dtypes.tolist() == [np.dtype("int32"), np.dtype("int32"), np.dtype("int32"), np.dtype("int64")]


def test_gbase_roundtrip(temp_paths):
    assert dm.read_gbase().empty
    dm.write_gbase(pd.DataFrame({"code": [600000, 1], "g_base": [1.0, 2.5]}))
    got = dm.read_gbase()
    assert got["code"].tolist() == [1, 600000]
    assert got["g_base"].tolist() == [2.5, 1.0]
    with pytest.raises(ValueError):
        dm.write_gbase(pd.DataFrame({"code": [1]}))


def test_write_daily_auto_delta_when_over_limit(temp_paths, monkeypatch):
    rows = [{"code": 600000 + i, "date": 20250102 + (i % 20), "close": 10.0 + i * 0.01} for i in range(400)]
    table = dm.normalize_bars(bar_frame(rows))
    dm.write_daily(table, delta=False)
    plain = pq.ParquetFile(temp_paths.daily_file).metadata
    assert "DELTA_BINARY_PACKED" not in set(plain.row_group(0).column(2).encodings)

    tiny = dataclasses.replace(config.STRATEGY, MAX_FILE_MB=1e-6)
    monkeypatch.setattr(config, "STRATEGY", tiny)
    dm.write_daily(table)  # delta=None：超过上限后自动改用 DELTA 编码重写
    auto = pq.ParquetFile(temp_paths.daily_file).metadata
    assert "DELTA_BINARY_PACKED" in set(auto.row_group(0).column(2).encodings)
    assert dm.read_daily().num_rows == 400


# ---------------------------------------------------------------------------
# 全市场基准（默认跳过：pytest -m perf）
# ---------------------------------------------------------------------------


def build_market_table(n_codes: int = 3400, n_days: int = 1250, seed: int = 20240708) -> pa.Table:
    """构造 (code, date) 排序的随机游走合成日线表（价格 10 元附近，单位分）。"""
    rng = np.random.default_rng(seed)
    days = np.arange(n_days, dtype=np.int64) + 20200101
    steps = rng.normal(0.0, 25.0, size=(n_codes, n_days))
    close = np.clip(1000.0 + np.cumsum(steps, axis=1), 100.0, 100000.0)
    close = np.rint(close).astype(np.int64)
    open_ = np.rint(close + rng.normal(0.0, 8.0, size=close.shape)).astype(np.int64)
    high = np.maximum(open_, close) + rng.integers(0, 30, size=close.shape)
    low = np.maximum(1, np.minimum(open_, close) - rng.integers(0, 30, size=close.shape))
    preclose = np.roll(close, 1, axis=1)  # 不复权前收盘
    preclose[:, 0] = close[:, 0]
    volume = rng.integers(10000, 5000000, size=close.shape).astype(np.int64) * 100
    amount = volume * close // 100
    codes = np.repeat(np.arange(600000, 600000 + n_codes, dtype=np.int32), n_days)
    tiled_days = np.tile(days.astype(np.int32), n_codes)
    flat = lambda arr: arr.reshape(-1)  # noqa: E731
    return pa.table(
        {
            "code": pa.array(codes, pa.int32()),
            "date": pa.array(tiled_days, pa.int32()),
            "open": pa.array(flat(open_), pa.int32()),
            "high": pa.array(flat(high), pa.int32()),
            "low": pa.array(flat(low), pa.int32()),
            "close": pa.array(flat(close), pa.int32()),
            "preclose": pa.array(flat(preclose), pa.int32()),
            "volume": pa.array(flat(volume), pa.int64()),
            "amount": pa.array(flat(amount), pa.int64()),
            "is_st": pa.array(np.zeros(n_codes * n_days, dtype=np.int8), pa.int8()),
        }
    ).cast(dm.SCHEMA)


@pytest.mark.perf
def test_perf_write_market_and_compare_delta(temp_paths):
    """T03 验收：3,400 × 1,250 随机游走合成数据的写入耗时、文件大小与 DELTA 对比。"""
    table = build_market_table()
    assert table.num_rows == 3400 * 1250

    started = time.perf_counter()
    dm.write_daily(table, delta=False)
    plain_seconds = time.perf_counter() - started
    plain_bytes = temp_paths.daily_file.stat().st_size

    started = time.perf_counter()
    dm.write_daily(table, delta=True)
    delta_seconds = time.perf_counter() - started
    delta_bytes = temp_paths.daily_file.stat().st_size

    started = time.perf_counter()
    roundtrip = dm.read_daily(columns=["code", "date", "close"])
    read_seconds = time.perf_counter() - started

    result = {
        "rows": table.num_rows,
        "plain_mb": round(plain_bytes / 1024 / 1024, 2),
        "delta_mb": round(delta_bytes / 1024 / 1024, 2),
        "plain_write_seconds": round(plain_seconds, 2),
        "delta_write_seconds": round(delta_seconds, 2),
        "read_three_columns_seconds": round(read_seconds, 2),
    }
    report_dir = ROOT / "reports"
    report_dir.mkdir(exist_ok=True)
    (report_dir / "T03_write_bench.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    assert roundtrip.num_rows == table.num_rows
    assert plain_bytes / 1024 / 1024 <= config.STRATEGY.MAX_FILE_MB
    assert delta_bytes / 1024 / 1024 <= config.STRATEGY.MAX_FILE_MB

