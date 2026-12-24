"""T09 测试（二）：Features、compute_features、prefilter、R6/R9 与全市场基准。"""

from __future__ import annotations

import dataclasses
import json
import math
import time
from pathlib import Path

import numpy as np
import pytest

import config
import vcp_engine as ve
from tests.helpers import make_panel, poison_panel, random_walk_panel, rss_mb, truncate_panel

SP = config.STRATEGY
ROOT = Path(__file__).resolve().parents[1]

FLOAT_FIELDS = ("close", "ma50", "ma200", "atr_ratio", "atr20_pct", "atr50_pct", "rs_pct", "vol_ratio")
BOOL_FIELDS = ("eligible", "traded_60", "clean", "ma_trend", "range_52w", "liquid")


def _cell_equal(a, b) -> bool:
    """逐位相等（NaN 与 NaN 视为相等）。"""
    a_nan = isinstance(a, (float, np.floating)) and math.isnan(float(a))
    b_nan = isinstance(b, (float, np.floating)) and math.isnan(float(b))
    if a_nan or b_nan:
        return a_nan and b_nan
    return bool(a == b)


def _vcp_like_panel(n_days: int = 300):
    """两只股票：A 为低波动收敛的上升趋势（应通过预筛），B 为下跌趋势（不应通过）。"""
    steps_a = np.full(n_days, 0.006)
    steps_a[-10:] = 0.001  # 最后 10 天波动收缩 → ATR10/ATR50 变小
    close_a = 10.0 * np.exp(np.cumsum(steps_a))
    close_b = 10.0 * np.exp(np.cumsum(np.full(n_days, -0.003)))
    close = np.column_stack([close_a, close_b])
    prev = np.vstack([close[:1], close[:-1]])
    spread = np.full((n_days, 2), 0.008)
    spread[-10:, 0] = 0.0005  # A 最后 10 天振幅同步收缩
    high = np.maximum(prev, close) * (1.0 + spread)
    low = np.minimum(prev, close) * (1.0 - spread)
    volume = np.full((n_days, 2), 5.3e6)
    volume[-5:, 0] = 2.9e6  # A 最后 5 天缩量 → 量比 ≈ 0.58
    return make_panel(close, codes=[600000, 600001], volume=volume, high=high, low=low)


def test_compute_features_on_vcp_like_panel():
    panel = _vcp_like_panel()
    feats = ve.compute_features(panel, SP)
    last = panel.dates.size - 1

    # A：上升趋势、收敛、缩量 → 预筛通过；B：下跌趋势 → 不通过
    mask = ve.prefilter(feats, panel, SP)
    assert mask[last].tolist() == [True, False]
    assert feats.eligible[last].tolist() == [True, True]
    assert feats.ma_trend[last].tolist() == [True, False]
    assert feats.range_52w[last].tolist() == [True, False]
    assert feats.clean[last].all()
    assert feats.traded_60[last].all()
    assert 0.0 < feats.atr_ratio[last, 0] < 0.75
    assert 0.0 < feats.vol_ratio[last, 0] < 0.70
    assert feats.rs_pct[last].tolist() == pytest.approx([100.0, 50.0])
    assert feats.liquid[last].tolist() == [True, False]  # B 价格下跌后成交额不足 5,000 万


def test_feature_values_match_manual_formulas():
    rng = np.random.default_rng(2024)
    n_days = 320
    close = 10.0 * np.exp(np.cumsum(rng.normal(0.001, 0.02, size=(n_days, 1)), axis=0))
    panel = make_panel(close, codes=[600000])
    feats = ve.compute_features(panel, SP)
    t = n_days - 1
    c = panel.close[:, 0].astype(np.float64)
    h = panel.high[:, 0].astype(np.float64)
    l = panel.low[:, 0].astype(np.float64)
    v = panel.volume[:, 0].astype(np.float64)

    assert feats.ma50[t, 0] == pytest.approx(c[t - 49 : t + 1].mean(), rel=1e-5)
    assert feats.ma200[t, 0] == pytest.approx(c[t - 199 : t + 1].mean(), rel=1e-5)

    prev_c = np.r_[np.nan, c[:-1]]
    tr = np.maximum(h, prev_c) - np.minimum(l, prev_c)
    atr10 = tr[t - 9 : t + 1].mean()
    atr50 = tr[t - 49 : t + 1].mean()
    atr20 = tr[t - 19 : t + 1].mean()
    assert feats.atr_ratio[t, 0] == pytest.approx(atr10 / atr50, rel=1e-4)
    assert feats.atr50_pct[t, 0] == pytest.approx(atr50 / c[t], rel=1e-4)
    assert feats.atr20_pct[t, 0] == pytest.approx(atr20 / c[t], rel=1e-4)
    assert feats.vol_ratio[t, 0] == pytest.approx(v[t - 4 : t + 1].mean() / v[t - 49 : t + 1].mean(), rel=1e-4)
    # 单只股票→RS 百分位恒为 100
    assert feats.rs_pct[t, 0] == pytest.approx(100.0)


def test_warmup_rows_are_nan_or_false():
    panel = random_walk_panel(n_codes=3, n_days=320, seed=3)
    feats = ve.compute_features(panel, SP)
    assert np.isnan(feats.ma200[:199]).all()
    assert np.isfinite(feats.ma200[199]).all()
    assert not feats.traded_60[:59].any()  # 窗口不足 → False
    assert not feats.eligible[:250].any()  # 上市 < 250 个交易日
    assert np.isnan(feats.rs_pct[:240]).all()  # RS 需要 240 日窗口


def test_eligible_excludes_st_non_main_board_and_untraded():
    n_days = 260
    close = np.full((n_days, 4), 10.0)
    listed = np.full((n_days, 4), 300, dtype=np.int16)
    listed[:, 2] = 249  # 上市不足 250 个交易日
    panel = make_panel(close, codes=[600000, 300750, 600001, 600002], listed_days=listed)
    traded = panel.traded.copy()
    traded[-1, 3] = False  # 当天停牌
    panel = dataclasses.replace(panel, traded=traded)

    feats = ve.compute_features(panel, SP)

    # 600000 合格；300750 非主板；600001 上市不足；600002 当天无成交
    assert feats.eligible[-1].tolist() == [True, False, False, False]

    # ST 股票也不合格
    st_panel = make_panel(close, codes=[600000, 600001, 600002, 600003], listed_days=listed, is_st=True)
    assert ve.compute_features(st_panel, SP).eligible[-1].tolist() == [False, False, False, False]


def test_clean_flags_yizi_only():
    n_days = 60
    lim = np.zeros((n_days, 3), dtype=np.uint8)
    lim[-1, 0] = 0b00001  # 一字涨停 → 不 clean
    lim[-1, 1] = 0b00100  # 收盘涨停（不是一字）→ 仍 clean
    lim[0, 2] = 0b00010  # 第 0 行一字跌停，超出 20 日窗口 → 仍 clean
    panel = make_panel(np.full((n_days, 3), 10.0), lim=lim)

    feats = ve.compute_features(panel, SP)

    assert feats.clean[-1].tolist() == [False, True, True]
    feats_short = ve.compute_features(panel, dataclasses.replace(SP, YIZI_LOOKBACK=60))
    assert feats_short.clean[-1].tolist() == [False, True, False]


def test_range_52w_and_liquid_thresholds():
    n_days = 250
    rising = np.linspace(10.0, 20.0, n_days)
    close = np.column_stack([rising, rising])
    volume = np.full((n_days, 2), 6e6)
    volume[:, 1] = 1e4  # 第二只成交额不足
    panel = make_panel(close, volume=volume, listed_days=300)

    feats = ve.compute_features(panel, SP)
    # 250 天从 10 元涨到 20 元：C ≥ 1.3·L240 且 C ≥ 0.75·H240
    assert feats.range_52w[-1].tolist() == [True, True]
    assert feats.liquid[-1].tolist() == [True, False]

    # 用参数放大流动性阈值：第一只也不达标
    strict = dataclasses.replace(SP, MIN_AVG_AMOUNT_20=2e8, MIN_DAY_AMOUNT_20=3e7)
    assert ve.compute_features(panel, strict).liquid[-1].tolist() == [False, False]

    # 价格低于 MIN_PRICE（3 元）→ 不达标
    cheap = make_panel(np.full((n_days, 1), 2.9), volume=6e7, listed_days=300)
    assert ve.compute_features(cheap, SP).liquid[-1].tolist() == [False]

    # 涨不到 52 周低点 30% 以上 → range_52w 为 False
    flat = make_panel(np.full((n_days, 1), 10.0), volume=6e7, listed_days=300)
    assert ve.compute_features(flat, SP).range_52w[-1].tolist() == [False]


def _returns_panel(annual_returns: list[float], n_days: int = 260, listed: int = 300):
    """构造终值收益率为给定值的多只股票（恒定日收益），用于测试 RS 排名。"""
    close = np.ones((n_days, len(annual_returns)))
    for j, total in enumerate(annual_returns):
        daily = (1.0 + total) ** (1.0 / 240.0) - 1.0
        grow = np.full(n_days, daily)
        grow[:20] = 0.0  # 前 20 天不动，保证起点一致
        close[:, j] = np.exp(np.cumsum(grow))
    listed_arr = np.full((n_days, len(annual_returns)), listed, dtype=np.int16)
    return make_panel(close, listed_days=listed_arr)


def test_rs_percentile_ranks_only_eligible_ties_average():
    # 4 只股票：收益 100%、50%、50%、0% → 名次 4、2.5、2.5、1 → 百分位 100、62.5、62.5、25
    panel = _returns_panel([1.0, 0.5, 0.5, 0.0])
    feats = ve.compute_features(panel, SP)
    assert feats.rs_pct[-1].tolist() == pytest.approx([100.0, 62.5, 62.5, 25.0], rel=1e-5)

    # 把收益最高的两只标记为 ST：它们不参与排名，剩余两只名次 2、1 → 100、50
    is_st = panel.is_st.copy()
    is_st[-1, 0] = True
    is_st[-1, 1] = True
    st_panel = dataclasses.replace(panel, is_st=is_st)
    st_feats = ve.compute_features(st_panel, SP)
    row = st_feats.rs_pct[-1]
    assert math.isnan(float(row[0])) and math.isnan(float(row[1]))
    assert row[2] == pytest.approx(100.0)
    assert row[3] == pytest.approx(50.0)

    # 全部不合格（停牌）→ 百分位为 NaN
    traded = panel.traded.copy()
    traded[-1] = False
    none_feats = ve.compute_features(dataclasses.replace(panel, traded=traded), SP)
    assert np.isnan(none_feats.rs_pct[-1]).all()


def test_rs_percentile_row_independent_of_other_rows():
    panel = random_walk_panel(n_codes=6, n_days=300, seed=21)
    full = ve.compute_features(panel, SP)
    t = 280
    cut = ve.compute_features(truncate_panel(panel, t), SP)
    assert np.array_equal(full.rs_pct[t], cut.rs_pct[t], equal_nan=True)


# ---------------------------------------------------------------------------
# R6 截断不变性 / R9 未来数据投毒
# ---------------------------------------------------------------------------


def test_r6_truncation_invariance_50_cells():
    panel = random_walk_panel(n_codes=12, n_days=330, seed=5)
    full = ve.compute_features(panel, SP)
    full_mask = ve.prefilter(full, panel, SP)
    rng = np.random.default_rng(20240708)
    checks = 0
    for _ in range(50):
        j = int(rng.integers(0, panel.codes.size))
        t = int(rng.integers(60, panel.dates.size))
        trunc = truncate_panel(panel, t)
        feats = ve.compute_features(trunc, SP)
        mask = ve.prefilter(feats, trunc, SP)
        for name in FLOAT_FIELDS:
            assert _cell_equal(getattr(feats, name)[t, j], getattr(full, name)[t, j]), f"R6 {name} ({t},{j})"
        for name in BOOL_FIELDS:
            assert bool(getattr(feats, name)[t, j]) == bool(getattr(full, name)[t, j]), f"R6 {name} ({t},{j})"
        assert np.array_equal(mask[t], full_mask[t]), f"R6 prefilter row {t}"
        checks += 1
    assert checks == 50


def test_r9_poison_after_d_keeps_prefix():
    panel = random_walk_panel(n_codes=10, n_days=320, seed=9)
    d = 250
    poisoned = poison_panel(panel, d, seed=77)
    assert not np.array_equal(panel.close[d + 1 :], poisoned.close[d + 1 :])  # 投毒确实改变了未来

    full = ve.compute_features(panel, SP)
    feats = ve.compute_features(poisoned, SP)
    prefix = slice(0, d + 1)
    for name in FLOAT_FIELDS:
        assert np.array_equal(getattr(feats, name)[prefix], getattr(full, name)[prefix], equal_nan=True), f"R9 {name}"
    for name in BOOL_FIELDS:
        assert np.array_equal(getattr(feats, name)[prefix], getattr(full, name)[prefix]), f"R9 {name}"
    full_mask = ve.prefilter(full, panel, SP)
    mask = ve.prefilter(feats, poisoned, SP)
    assert np.array_equal(mask[prefix], full_mask[prefix])


# ---------------------------------------------------------------------------
# 全市场基准（默认跳过：pytest -m perf）
# ---------------------------------------------------------------------------


def build_market_panel(n_codes: int = 3400, n_days: int = 1250, seed: int = 20240708):
    """3,400 × 1,250 的 float32 合成面板（几何随机游走，固定种子）。"""
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0004, 0.02, size=(n_days, n_codes)).astype(np.float32)
    drift = np.cumsum(steps, axis=0, dtype=np.float32)
    start = rng.uniform(6.0, 30.0, size=(1, n_codes)).astype(np.float32)
    close = start * np.exp(drift, dtype=np.float32)
    volume = rng.lognormal(15.0, 0.4, size=(n_days, n_codes)).astype(np.float32)
    codes = (600000 + np.arange(n_codes)).astype(np.int32)
    return make_panel(close, codes=codes, volume=volume)


@pytest.mark.perf
def test_perf_compute_features_market_panel():
    """T09 验收：3,400 × 1,250 float32 面板 compute_features 耗时 < 20s，内存增量 < 200MB。"""
    panel = build_market_panel()
    baseline_mb = rss_mb()
    started = time.perf_counter()
    feats = ve.compute_features(panel, SP)
    mask = ve.prefilter(feats, panel, SP)
    elapsed = time.perf_counter() - started
    peak_mb = rss_mb() - baseline_mb

    result = {
        "shape": [int(panel.dates.size), int(panel.codes.size)],
        "seconds": round(elapsed, 2),
        "rss_delta_mb": round(peak_mb, 1),
        "prefilter_true_rows": int(mask.sum()),
    }
    report_dir = ROOT / "reports"
    report_dir.mkdir(exist_ok=True)
    (report_dir / "T09_feature_bench.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    assert elapsed < 20.0, f"compute_features 太慢：{elapsed:.1f}s"
    assert peak_mb < 200.0, f"内存增量过大：{peak_mb:.1f}MB"
    del feats, mask



