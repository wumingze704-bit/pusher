"""S2–S7 的合成样本测试（STRATEGIES §3.2、§9 X4–X9）。

每个策略：1 个合成正样本（detect 命中 + 条件单通过 check_plan）+ 3 个合成负样本（detect 不命中）；
另有 S2 的「首板 / 烂板 / 一字板」、S3 的「一字跌停当天低吸成交」与 S6 的闸门豁免用例。
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

import config
import strategies
import vcp_engine as ve
from strategies.base import ENTRY_DIP_BELOW, ExitSpec
from tests import strategy_fixtures as F

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0

# 负样本：策略 → 3 个负样本夹具名字
NEGATIVES: dict[str, tuple[str, str, str]] = {
    "breakout20": ("low_rs", "far_from_high", "not_elastic"),
    "box_breakout": ("wide_box", "not_near_top", "no_volume_shrink"),
    "momentum_pullback": ("low_rs", "deep_pullback", "no_volume_shrink"),
    "fb_relay": ("yizi", "not_first_board", "bad_board"),
    "zt_pullback": ("few_zt", "shallow_pullback", "no_volume_shrink"),
    "panic_rebound": ("no_panic", "weak_before", "small_drop"),
    "oversold_bounce": ("no_uptrend", "shallow_drop", "no_volume_shrink"),
    "industry_momentum": ("weak_industry", "wide_pullback", "low_rs"),
    "low_turn_trend": ("high_turn", "no_trend", "low_ret20"),
}


@pytest.mark.parametrize("name", sorted(NEGATIVES))
def test_positive_sample_is_detected(name):
    """合成正样本：``detect`` 命中、``plan`` 给出满足不变量的条件单、评分是有限数。"""
    builder, t_of = F.PANELS[name]
    panel, _names = builder("positive")
    t = int(t_of(panel))
    strat = strategies.get_strategy(name)
    stub = ve.FeatureStub(panel)
    setup = strat.detect(panel, stub, 0, t)
    assert setup is not None
    plan = strat.plan(setup, panel, stub, 0, t, RP, BP, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.stop_pct >= RP.MIN_STOP_PCT - 1e-6 and plan.stop_pct <= RP.MAX_STOP_PCT + 1e-6
    assert np.isfinite(strat.score(setup, stub, 0, t))


@pytest.mark.parametrize("name,kind", [(n, k) for n, kinds in sorted(NEGATIVES.items()) for k in kinds])
def test_negative_samples_are_rejected(name, kind):
    """3 个合成负样本各自不满足一个条件：``detect`` 返回 None（不产生信号）。"""
    builder, t_of = F.PANELS[name]
    panel, _names = builder(kind)
    t = int(t_of(panel))
    strat = strategies.get_strategy(name)
    stub = ve.FeatureStub(panel)
    assert strat.detect(panel, stub, 0, t) is None


def test_fb_relay_first_board_bad_board_and_yizi_cases():
    """S2 的三个关键规则：一字板不买、非首板不买、烂板（L/C < 0.95）不买（§9 X7）。"""
    for kind in ("yizi", "not_first_board", "bad_board"):
        builder, t_of = F.PANELS["fb_relay"]
        panel, _names = builder(kind)
        t = int(t_of(panel))
        strat = strategies.get_strategy("fb_relay")
        mask = strat.prefilter(ve.FeatureStub(panel), panel)
        assert not bool(mask[t, 0]), f"fb_relay 的 {kind} 负样本不应通过预筛"
    panel, _names = F.PANELS["fb_relay"][0]("positive")
    t = int(F.PANELS["fb_relay"][1](panel))
    assert strategies.get_strategy("fb_relay").detect(panel, ve.FeatureStub(panel), 0, t) is not None


def test_zt_pullback_dip_below_fills_on_yizi_limit_down_day():
    """S3 的一字跌停当天也会成交（按跌停价）：dip_below 在开盘即低于触发价时按开盘价成交（§9 X8）。"""
    from tests.helpers import make_panel

    close = np.array([10.00, 9.20, 9.20], dtype=np.float64)
    panel = make_panel(
        close,
        open=np.array([10.00, 9.20, 9.20]),
        high=np.array([10.05, 9.20, 9.25]),
        low=np.array([9.95, 9.20, 9.15]),
        lim=np.array([0, 0b00010, 0], dtype=np.uint8),
        volume=np.full(3, 4e6),
        listed_days=300,
    )
    plan = ve._PlanView(
        9.50, 9.55, 8.78, 100, ExitSpec(time_stop_days=8, breakeven_r=1.0), 0.0, ENTRY_DIP_BELOW, "zt_pullback"
    )
    res = ve.simulate_exit(panel, 0, 0, plan, BP, SP)
    assert res is not None
    assert res.entry_idx == 1 and res.entry_price == pytest.approx(9.20)  # 一字跌停价买入
    assert res.exit_idx == 2 and res.reason == ve.REASON_FORCE


def test_momentum_pullback_uses_five_bar_low_window():
    """§5 S4：回调深度与止损使用 ``L[t−4..t]``（5 根 K 线）。

    只把 ``t−4`` 的最低价压到回踩低点，深度就变成 20% > 15%，应被判为回调过深；
    如果错误地只取 ``L[t−3..t]``，这个样本仍会被判定为信号。
    """
    panel, _names = F.PANELS["momentum_pullback"][0]("positive")
    t = int(F.PANELS["momentum_pullback"][1](panel))
    strat = strategies.get_strategy("momentum_pullback")
    assert strat.detect(panel, ve.FeatureStub(panel), 0, t) is not None
    low = np.array(panel.low, dtype=np.float32, copy=True)
    top = float(np.asarray(panel.high)[t - 9 : t + 1, 0].max())
    low[t - 4, 0] = np.float32(top * 0.80)
    deep = dataclasses.replace(panel, low=low)
    assert strat.detect(deep, ve.FeatureStub(deep), 0, t) is None


def test_strategy_entry_types_match_spec():
    """入场类型（§2.3）：S3（涨停回调低吸）与 S8（超跌反弹）是 ``dip_below``，其余都是 ``break_above``。"""
    for name in strategies.STRATEGY_NAMES:
        strat = strategies.get_strategy(name)
        expected = ENTRY_DIP_BELOW if name in ("zt_pullback", "oversold_bounce", "industry_momentum") else "break_above"
        assert getattr(strat, "entry_type", "break_above") == expected


def test_panic_rebound_regime_exempt_rules():
    """S6 的 ``regime_exempt``：恐慌 / 趋势破坏 / 波动放大 / 宽度都豁免；健康度规则照常生效（§9 X9）。"""
    strat = strategies.get_strategy("panic_rebound")
    assert strat.regime_exempt == frozenset({"宽度偏弱", "宽度极弱", "恐慌", "趋势破坏", "波动放大"})
    dates = np.array([20250102], dtype=np.int32)
    metrics = {
        "breadth": np.array([0.05]),
        "ew_ret": np.array([-0.05]),
        "down_share": np.array([0.95]),
        "limdown": np.array([0.10]),
        "ew_below_ma50": np.array([True]),
        "vol20": np.array([0.03]),
        "vol_pctl": np.array([99.0]),
    }
    health_only = {"fail_rate": 0.8, "known": 10, "consec_stops": 0, "drawdown_r": 0.0, "closed": 5}
    stats = lambda s: dict(health_only)  # noqa: E731

    full = ve._regime_state(0, dates, metrics, stats, SP)
    assert full.mult == 0.0
    assert any(text.startswith("恐慌") for text in full.reasons)
    exempt = ve._regime_state(0, dates, metrics, stats, SP, strat.regime_exempt)
    assert not any(text.split("：")[0] in strat.regime_exempt for text in exempt.reasons)
    # 健康度规则（突破失败率）照常生效 → 减半
    assert exempt.mult == 0.5 and any(text.startswith("突破失败率") for text in exempt.reasons)
    # 影子回撤（暂停）也不可豁免
    danger = lambda s: {**health_only, "fail_rate": 0.0, "drawdown_r": 8.0}  # noqa: E731
    stopped = ve._regime_state(0, dates, metrics, danger, SP, strat.regime_exempt)
    assert stopped.mult == 0.0 and any(text.startswith("影子回撤") for text in stopped.reasons)


def test_panic_rebound_strategy_gate_vs_vcp_gate():
    """同一恐慌日：VCP 暂停（恐慌 + 宽度），S6 的闸门不因这些市场规则暂停（健康度规则另算）。"""
    panel, _names = F.PANELS["panic_rebound"][0]("positive")
    t = int(F.PANELS["panic_rebound"][1](panel))
    feats = ve.compute_features(panel, SP)
    vcp_regime = ve.market_regime(panel, feats, SP, RP, BP, t, t)[0]
    assert vcp_regime.mult == 0.0 and vcp_regime.reasons
    stub = ve.FeatureStub(panel)
    strat = strategies.get_strategy("panic_rebound")
    panic_regime = ve.market_regime(panel, stub, SP, RP, BP, t, t, strategy=strat)[0]
    assert not any(text.split("：")[0] in strat.regime_exempt for text in panic_regime.reasons)
    assert panic_regime.mult == 1.0

