"""T21 测试：扩展数据（换手率 / 估值）与行业分类的装载（不联网）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

import config
import data_manager as dm
import main


def _extras_file(tmp_path, rows):
    table = pa.table(
        {
            "code": pa.array([r[0] for r in rows], type=pa.int32()),
            "date": pa.array([r[1] for r in rows], type=pa.int32()),
            "turn": pa.array([r[2] for r in rows], type=pa.float32()),
            "pe_ttm": pa.array([r[3] for r in rows], type=pa.float32()),
            "pb_mrq": pa.array([r[4] for r in rows], type=pa.float32()),
        }
    )
    path = tmp_path / "data" / "extras.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)
    return path


def _paths(tmp_path, monkeypatch):
    p = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", p)
    return p


def test_load_extras_wide_scatters_values_and_leaves_missing_nan(tmp_path, monkeypatch):
    """(code, date) → 宽表；面板里没有的行留 NaN，不匹配的日期/代码被忽略。"""
    _paths(tmp_path, monkeypatch)
    _extras_file(
        tmp_path,
        [
            (600000, 20250102, 1.5, 12.0, 1.1),
            (600000, 20250103, 2.0, 12.5, 1.2),
            (600001, 20250103, 0.8, 8.0, 0.9),
            (600001, 19990101, 9.9, 9.9, 9.9),  # 不在面板日期轴里 → 忽略
        ],
    )
    dates = np.array([20250102, 20250103], dtype=np.int32)
    codes = np.array([600000, 600001], dtype=np.int32)
    wide = dm._load_extras_wide(dates, codes)
    assert wide is not None
    turn = wide["turn"]
    assert turn.shape == (2, 2)
    assert turn[0, 0] == np.float32(1.5) and turn[1, 0] == np.float32(2.0)
    assert np.isnan(turn[0, 1]) and turn[1, 1] == np.float32(0.8)


def test_load_extras_wide_returns_none_without_file(tmp_path, monkeypatch):
    """没有 extras.parquet 时返回 None（面板不带换手率）。"""
    _paths(tmp_path, monkeypatch)
    assert dm._load_extras_wide(np.array([20250102], dtype=np.int32), np.array([600000], dtype=np.int32)) is None


def test_industry_ids_maps_codes_and_unknown(tmp_path, monkeypatch):
    """行业按名称编号；不在分类表里的代码为 -1；没有文件时返回 None。"""
    _paths(tmp_path, monkeypatch)
    assert dm._industry_ids(np.array([600000], dtype=np.int32)) is None
    frame = pd.DataFrame(
        {"code": [600000, 600001], "industry": ["J66货币金融服务", "C39计算机"], "classification": ["证监会", "证监会"],
         "updated": [20261225, 20261225]}
    )
    pq.write_table(
        pa.Table.from_pandas(frame, schema=dm.INDUSTRY_SCHEMA, preserve_index=False),
        (tmp_path / "data").mkdir(parents=True, exist_ok=True) or (tmp_path / "data" / "industry.parquet"),
    )
    ids = dm._industry_ids(np.array([600001, 600000, 600002], dtype=np.int32))
    assert ids.tolist() == [0, 1, -1]  # 行业名排序：C39 < J66


def test_industry_normalize_filters_main_board_and_parses_dates():
    """``_normalize_industry``：只留主板、日期转 int、空行业保留、去重。"""
    raw = pd.DataFrame(
        {
            "updateDate": ["2026-12-21", "2026-12-21", "2026-12-21"],
            "code": ["sh.600000", "sz.000001", "sz.300750"],
            "code_name": ["浦发银行", "平安银行", "宁德时代"],
            "industry": ["J66货币金融服务", "J66货币金融服务", "C38电气机械"],
            "industryClassification": ["证监会行业分类"] * 3,
        }
    )
    frame = dm._normalize_industry(raw, 20261226)
    assert frame["code"].tolist() == [1, 600000]
    assert int(frame["updated"].iloc[0]) == 20261221
    assert set(frame.columns) == set(dm.INDUSTRY_COLUMNS)


def test_panel_prefix_keeps_turn_and_industry_for_audit():
    """R6 审计的截断视图（``_panel_prefix``）也要带上 turn / industry，否则 T21 策略的判定会不一致。"""
    import vcp_engine as ve
    from tests.helpers import make_panel

    close = np.full((6, 2), 10.0)
    turn = np.arange(12, dtype=np.float32).reshape(6, 2)
    panel = make_panel(close, turn=turn, industry=np.array([0, 1], dtype=np.int16))
    prefix = ve._panel_prefix(panel, 3)
    assert prefix.turn.shape == (4, 2)
    assert np.array_equal(prefix.turn, turn[:4])
    assert prefix.industry.tolist() == [0, 1]


def test_needs_extras_flags_only_strategies_with_extras():
    """``main._needs_extras``：只有声明了 ``extras`` 的策略才需要加载扩展数据。"""
    assert main._needs_extras(["vcp"]) is False
    assert main._needs_extras(["low_turn_trend"]) is True
    assert main._needs_extras(["industry_momentum"]) is True
    assert main._needs_extras(["vcp", "no_such_strategy"]) is False
    assert main._needs_extras([]) is False
