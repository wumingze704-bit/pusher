"""T14 测试：回测稳健性检验（检验组完整性、可复现、标记、特征只算一次、markdown）。"""

from __future__ import annotations

import json

import numpy as np
import pytest

import config
import vcp_engine as ve
from tests.helpers import staggered_vcp_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0


@pytest.fixture(scope="module")
def syn_panel():
    panel, _ = staggered_vcp_panel(n_vcp=3, n_dummy=3)
    dates = np.asarray(panel.dates)
    return panel, int(dates[0]), int(dates[-1]) + 1


@pytest.fixture(scope="module")
def syn_result(syn_panel):
    panel, start, end = syn_panel
    fast_bp = config.BacktestParams(BOOTSTRAP_N=200, RANDOM_SEEDS=4)
    return ve.robustness(panel, start, end, SP, RP, fast_bp, CAP)


def test_robustness_contains_all_groups(syn_result):
    """包含成本与滑点 9 组、止损下限 3 组、1 手风险 2 组、敏感性 8×2、样本内外、Bootstrap、随机入场、基准、闸门对比。"""
    assert len(syn_result["cost_slippage"]) == 9
    assert {g["fee"] for g in syn_result["cost_slippage"]} == {"实际费率", "免五", "实际费率×2"}
    assert sorted({g["slippage"] for g in syn_result["cost_slippage"]}) == [0.002, 0.005, 0.01]
    assert [g["MIN_STOP_PCT"] for g in syn_result["stop_floor"]] == [0.03, 0.04, 0.05]
    assert [g["ONE_LOT_RISK_CAP"] for g in syn_result["one_lot_cap"]] == [0.025, 0.03]
    rows = syn_result["sensitivity"]["rows"]
    assert len(rows) == 16
    assert sorted({r["param"] for r in rows}) == sorted(
        ["D1_MAX", "DLAST_MAX", "DECAY_MAX", "ATR_RATIO_MAX", "VOL_RATIO_MAX", "RS_MIN_PCT", "ATR_STOP_MULT", "TRAIL_MA"]
    )
    assert set(syn_result["sample_split"]) == {"in_sample", "out_sample"}
    assert syn_result["sample_split"]["in_sample"]["start"] == syn_result["start"]
    assert syn_result["sample_split"]["out_sample"]["end"] == syn_result["end"]
    assert set(syn_result["bootstrap"]) >= {"n", "win_rate", "expectancy_r", "profit_factor", "flag"}
    assert syn_result["random_entry"]["seeds"] == 4
    assert set(syn_result["benchmark"]) == {"total_return", "max_drawdown", "n_days"}
    assert "expectancy_r" in syn_result["regime_off"] and "expectancy_r" in syn_result["holiday_on"]
    assert syn_result["base"]["n_trades"] > 0
    assert syn_result["conclusions"] and isinstance(syn_result["conclusions"][0], str)


def test_robustness_is_deterministic(syn_panel):
    """相同输入运行两次，结果完全相同。"""
    panel, start, end = syn_panel
    fast_bp = config.BacktestParams(BOOTSTRAP_N=50, RANDOM_SEEDS=2)
    first = ve.robustness(panel, start, end, SP, RP, fast_bp, CAP)
    second = ve.robustness(panel, start, end, SP, RP, fast_bp, CAP)
    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(second, sort_keys=True, default=str)


def test_features_computed_only_once(syn_panel, monkeypatch):
    """特征只计算一次（用计数器断言）。"""
    panel, start, end = syn_panel
    calls = {"n": 0}
    real = ve.compute_features

    def counted(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(ve, "compute_features", counted)
    fast_bp = config.BacktestParams(BOOTSTRAP_N=20, RANDOM_SEEDS=1)
    ve.robustness(panel, start, end, SP, RP, fast_bp, CAP)
    assert calls["n"] == 1


def test_bootstrap_flags_insufficient_sample_at_ten_trades():
    """只有 10 笔交易时标记「样本不足」；≥ 30 笔时不标记。"""
    ten = [1.0, -1.0, 2.0, -1.0, 0.5, -1.0, 1.5, -1.0, 2.5, -1.0]
    group = ve._bootstrap_group(ten, 200)
    assert group["n"] == 10 and group["flag"] == "样本不足"
    assert group["expectancy_r"][0] <= group["expectancy_r"][1]
    thirty = ten * 3
    assert ve._bootstrap_group(thirty, 100)["flag"] == ""


def test_sensitivity_flags_possible_overfit_when_expectancy_flips(syn_panel, monkeypatch):
    """人为构造对参数敏感的场景：调整 D1_MAX 后期望 R 变号 → 标记「可能过拟合」。"""
    panel, start, end = syn_panel
    real = ve._backtest_core

    def fake(panel_, feats, i0, i1, run_sp, run_rp, run_bp, capital, regime_on=True, regime_states=None):
        res = real(panel_, feats, i0, i1, run_sp, run_rp, run_bp, capital, regime_on, regime_states)
        if float(run_sp.D1_MAX) != float(SP.D1_MAX):
            res.summary = {**res.summary, "expectancy_r": -abs(float(res.summary["expectancy_r"])) - 1.0}
        return res

    monkeypatch.setattr(ve, "_backtest_core", fake)
    fast_bp = config.BacktestParams(BOOTSTRAP_N=20, RANDOM_SEEDS=1)
    result = ve.robustness(panel, start, end, SP, RP, fast_bp, CAP)
    assert result["sensitivity"]["flag"] == "可能过拟合"
    flagged = [r for r in result["sensitivity"]["rows"] if r["flag"]]
    assert {r["param"] for r in flagged} == {"D1_MAX"}
    assert any("可能过拟合" in text for text in result["conclusions"])


def test_robustness_md_contains_all_sections(syn_result):
    """``robustness_md`` 输出全部检验组、结论与已知偏差。"""
    md = ve.robustness_md(syn_result)
    for title in (
        "## 1. 成本与滑点",
        "## 2. 止损下限",
        "## 3. 1 手风险上限",
        "## 4. 参数敏感性",
        "## 5. 样本内外",
        "## 6. Bootstrap",
        "## 7. 随机入场对照",
        "## 8. 基准",
        "## 9. 闸门对比",
        "## 结论",
        "## 已知偏差",
    ):
        assert title in md
    assert "样本不足" in md  # 合成面板只有 3 笔交易
