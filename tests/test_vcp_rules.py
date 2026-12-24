"""T09 测试（一）：A 股规则工具（涨跌停价、最小价位、费用）与 N1 滚动函数。"""

from __future__ import annotations

import dataclasses
import math

import numpy as np
import pytest

import config
import vcp_engine as ve

BP = config.BACKTEST


# ---------------------------------------------------------------------------
# 涨跌停价（表驱动）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "preclose_cents,up_cents,down_cents",
    [
        (1005, 1106, 905),  # 10.05 → 11.06 / 9.05
        (999, 1099, 899),  # 9.99 → 10.99 / 8.99
        (101, 111, 91),  # 1.01 → 1.11 / 0.91
        (1000, 1100, 900),
        (1234, 1357, 1111),  # 12.34 × 1.1 = 13.574 → 13.57；× 0.9 = 11.106 → 11.11
    ],
)
def test_limit_price_table(preclose_cents, up_cents, down_cents):
    assert ve.limit_up_cents(preclose_cents) == up_cents
    assert ve.limit_down_cents(preclose_cents) == down_cents


def test_limit_price_matches_spec_formula():
    for cents in (100, 101, 999, 1000, 1005, 2345, 99999):
        assert ve.limit_up_cents(cents) == (cents * 11 + 5) // 10
        assert ve.limit_down_cents(cents) == (cents * 9 + 5) // 10


def test_limit_price_custom_pct_and_validation():
    assert ve.limit_up_cents(1000, 20) == 1200
    assert ve.limit_down_cents(1000, 20) == 800
    with pytest.raises(ValueError):
        ve.limit_up_cents(1000, 0)
    with pytest.raises(ValueError):
        ve.limit_down_cents(1000, 100)


# ---------------------------------------------------------------------------
# floor_tick / ceil_tick（TICK_EPS = 0.0005 元）
# ---------------------------------------------------------------------------


def test_floor_and_ceil_tick_with_float_noise():
    assert ve.floor_tick(12.339999) == 12.34  # float32 存储误差
    assert ve.floor_tick(12.34) == 12.34
    assert ve.floor_tick(12.341) == 12.34
    assert ve.floor_tick(12.3499) == 12.35  # 距离 12.35 仅 0.0001 < TICK_EPS，视为 12.35
    assert ve.floor_tick(12.3494) == 12.34  # 距离 12.35 有 0.0006 > TICK_EPS，不吸附
    assert ve.ceil_tick(11.801) == 11.81
    assert ve.ceil_tick(11.80) == 11.80
    assert ve.ceil_tick(11.799999) == 11.80
    assert ve.ceil_tick(np.float32(12.34).item()) == 12.34


def test_tick_helpers_read_config_eps(monkeypatch):
    assert ve.floor_tick(12.3404) == 12.34  # 0.0004 < TICK_EPS
    monkeypatch.setattr(config, "RISK", dataclasses.replace(config.RISK, TICK_EPS=0.0))
    assert ve.floor_tick(12.3404) == 12.34
    assert ve.floor_tick(12.339999) == 12.33  # 没有容差时 1233.9999 向下取整到 12.33


# ---------------------------------------------------------------------------
# 费用（§4.1）
# ---------------------------------------------------------------------------


def test_commission_minimum_and_rate():
    # 3,000 元：佣金 max(0.54, 5) = 5 元；过户费 3000 × 0.00001 = 0.03
    assert ve.trade_cost(3000.0, "buy", 20240105, BP) == pytest.approx(5.03)
    # 30,000 元：佣金 30000 × 0.00018 = 5.40 元；过户费 0.30
    assert ve.trade_cost(30000.0, "buy", 20240105, BP) == pytest.approx(5.70)


def test_stamp_duty_schedule_boundary():
    before = ve.trade_cost(10000.0, "sell", 20230825, BP) - ve.trade_cost(10000.0, "buy", 20230825, BP)
    after = ve.trade_cost(10000.0, "sell", 20230828, BP) - ve.trade_cost(10000.0, "buy", 20230828, BP)
    assert before == pytest.approx(10.0)
    assert after == pytest.approx(5.0)


def test_transfer_fee_schedule_boundary():
    before = ve.trade_cost(10000.0, "buy", 20220428, BP)
    after = ve.trade_cost(10000.0, "buy", 20220429, BP)
    assert before - after == pytest.approx(0.1)  # 0.002% → 0.001%


def test_trade_cost_rejects_bad_input_and_zero():
    assert ve.trade_cost(0.0, "buy", 20240105, BP) == 0.0
    with pytest.raises(ValueError):
        ve.trade_cost(-1.0, "buy", 20240105, BP)
    with pytest.raises(ValueError):
        ve.trade_cost(1000.0, "hold", 20240105, BP)


def test_trade_cost_without_minimum_commission():
    bp = dataclasses.replace(BP, MIN_COMMISSION=0.0)
    assert ve.trade_cost(3000.0, "buy", 20240105, bp) == pytest.approx(0.54 + 0.03)


def test_roundtrip_cost_2024_one_lot_at_15():
    # 15 元买入、15 元卖出 100 股：买 5 + 0.015；卖 5 + 0.015 + 0.75 → 10.78 元
    assert ve.roundtrip_cost(15.0, 15.0, 100, 20240105, BP) == pytest.approx(10.78)
    assert ve.roundtrip_cost(15.0, 15.0, 0, 20240105, BP) == 0.0


# ---------------------------------------------------------------------------
# N1 滚动函数
# ---------------------------------------------------------------------------


def naive_rolling_sum(x: np.ndarray, w: int) -> np.ndarray:
    """朴素循环：按 N1 的加法顺序（从最新一根开始往回累加）。"""
    out = np.full(x.shape, np.nan)
    for t in range(w - 1, x.size):
        total = float(x[t])
        for k in range(1, w):
            total += float(x[t - k])
        out[t] = total
    return out


def test_rolling_sum_matches_naive_loop():
    rng = np.random.default_rng(42)
    x = rng.normal(0.0, 10.0, size=200)
    for w in (1, 2, 5, 20, 60):
        got = ve.rolling_sum(x, w)
        want = naive_rolling_sum(x, w)
        assert np.array_equal(got, want, equal_nan=True)
        assert got[w - 1 :].dtype == np.float64


def test_rolling_sum_bitwise_equal_across_lengths():
    rng = np.random.default_rng(7)
    x = rng.normal(0.0, 3.0, size=120).astype(np.float32)
    full = ve.rolling_sum(x, 7)
    for cut in (7, 8, 40, 119):
        part = ve.rolling_sum(x[:cut], 7)
        assert np.array_equal(full[:cut], part, equal_nan=True)


def test_rolling_sum_two_dims_columns_independent():
    rng = np.random.default_rng(11)
    data = rng.normal(0.0, 1.0, size=(50, 3))
    got = ve.rolling_sum(data, 5)
    for j in range(3):
        assert np.array_equal(got[:, j], ve.rolling_sum(data[:, j], 5), equal_nan=True)


def test_rolling_max_min_match_naive():
    rng = np.random.default_rng(3)
    x = rng.normal(0.0, 5.0, size=80)
    w = 9
    hi = ve.rolling_max(x, w)
    lo = ve.rolling_min(x, w)
    for t in range(x.size):
        if t < w - 1:
            assert math.isnan(hi[t]) and math.isnan(lo[t])
        else:
            window = x[t - w + 1 : t + 1]
            assert hi[t] == window.max()
            assert lo[t] == window.min()


def test_rolling_propagates_nan():
    x = np.array([1.0, 2.0, np.nan, 4.0, 5.0, 6.0])
    assert math.isnan(ve.rolling_sum(x, 2)[2])
    assert math.isnan(ve.rolling_max(x, 2)[2])
    assert math.isnan(ve.rolling_min(x, 3)[3])
    assert ve.rolling_max(x, 2)[4] == 5.0


def test_rolling_short_input_and_bad_window():
    x = np.arange(3.0)
    assert np.isnan(ve.rolling_sum(x, 5)).all()
    assert np.isnan(ve.rolling_max(x, 5)).all()
    with pytest.raises(ValueError):
        ve.rolling_sum(x, 0)
    with pytest.raises(ValueError):
        ve.rolling_min(np.zeros((2, 2, 2)), 1)
