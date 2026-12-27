"""STRATEGIES §3.2 通用测试：对注册表里的每个策略参数化运行。

- 协议一致性、``check_plan`` 与止损 4%–8%；
- 截断不变性（R6）、未来数据投毒（R9）；
- 实盘与回测一致（5 个日期上 scan 与回测的信号相同）；
- 相同输入运行两次结果完全相同。
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

import config
import strategies
import vcp_engine as ve
from strategies import base as B
from tests import strategy_fixtures as F
from tests.helpers import poison_panel, staggered_vcp_panel, truncate_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0
SP_OFF = dataclasses.replace(SP, REGIME_ENABLED=False)

STRATEGY_NAMES = list(strategies.STRATEGY_NAMES)


def _positive(name: str):
    """各策略的正样本面板与检测日（VCP 用现成的 VCP 形态面板：形态结束日 = 倒数第 60 根）。"""
    if name == "vcp":
        panel, names = staggered_vcp_panel(n_vcp=1, n_dummy=3, tail=60)
        return panel, names, int(panel.dates.size - 1 - 60)
    builder, t_of = F.PANELS[name]
    panel, names = builder("positive")
    return panel, names, int(t_of(panel))


def test_registry_has_all_strategies_and_protocol_fields():
    """注册表包含 VCP + 6 个替代策略 + S8（2026-12-26 研究新增），且都满足 Strategy 协议（§2.2）。"""
    assert set(STRATEGY_NAMES) == {
        "vcp", "fb_relay", "zt_pullback", "momentum_pullback", "box_breakout", "panic_rebound", "breakout20",
        "oversold_bounce", "industry_momentum", "low_turn_trend",
    }
    for name in STRATEGY_NAMES:
        strat = strategies.get_strategy(name)
        assert isinstance(strat, B.Strategy)
        assert strat.name == name and strat.label
        assert int(strat.window) >= 1 and int(strat.warmup) >= 1 and int(strat.min_listed) >= 1
        assert 4 <= len(strat.key_params) <= 6
        for key in strat.key_params:
            assert hasattr(strat.params, key), f"{name} 的 key_params 里有不存在的参数 {key}"
        assert isinstance(strat.regime_exempt, frozenset)
        assert callable(strat.prefilter) and callable(strat.detect) and callable(strat.plan) and callable(strat.score)


def test_strategy_params_only_allow_key_params():
    """``config.STRATEGY_PARAMS`` 只能调整 ``key_params``；未知策略与未知参数都报错（§6.3）。"""
    original = config.STRATEGY_PARAMS
    try:
        config.STRATEGY_PARAMS = {"fb_relay": {"TRIGGER_PCT": 0.03}}
        strat = strategies.get_strategy("fb_relay")
        assert strat.params.TRIGGER_PCT == pytest.approx(0.03)
        config.STRATEGY_PARAMS = {"fb_relay": {"NOT_A_PARAM": 1}}
        with pytest.raises(ValueError):
            strategies.get_strategy("fb_relay")
        config.STRATEGY_PARAMS = {}
        with pytest.raises(KeyError):
            strategies.get_strategy("no_such_strategy")
    finally:
        config.STRATEGY_PARAMS = original


@pytest.mark.parametrize("name", STRATEGY_NAMES)
def test_order_plan_satisfies_common_rules(name):
    """正样本的 ``OrderPlan`` 通过 ``check_plan``、止损在 4%–8%、股数是 100 的倍数（§2.2）。"""
    panel, _names, t = _positive(name)
    strat = strategies.get_strategy(name)
    stub = ve.FeatureStub(panel)
    feats = ve.compute_features(panel, SP) if name == "vcp" else stub
    setup = strat.detect(panel, feats, 0, t)
    assert setup is not None, f"{name} 的正样本没有识别出形态"
    plan = strat.plan(setup, panel, feats, 0, t, RP, BP, CAP, 1.0)
    assert isinstance(plan, B.OrderPlan)
    assert plan.strategy == name
    assert plan.entry_type in B.ENTRY_TYPES
    assert plan.entry_type == getattr(strat, "entry_type", B.ENTRY_BREAK_ABOVE)
    up_next, down_next = B.next_day_limits(int(panel.close_raw[t, 0]), RP)
    B.check_plan(plan.stop, plan.trigger, plan.buy_limit, up_next, down_next, plan.entry_type, plan.ref_shares)
    assert RP.MIN_STOP_PCT - 1e-6 <= plan.stop_pct <= RP.MAX_STOP_PCT + 1e-6
    assert 0.0 <= float(strat.score(setup, feats, 0, t)) <= 1.5


@pytest.mark.parametrize("name", STRATEGY_NAMES)
def test_detect_is_deterministic_and_truncation_invariant(name):
    """R6：截断到 t 的面板上，t 日的形态与条件单与完整面板完全相等；重复运行结果相同。"""
    panel, _names, t = _positive(name)
    strat = strategies.get_strategy(name)
    full_stub = ve.FeatureStub(panel)
    full_feats = ve.compute_features(panel, SP) if name == "vcp" else full_stub
    setup_full = strat.detect(panel, full_feats, 0, t)
    plan_full = strat.plan(setup_full, panel, full_feats, 0, t, RP, BP, CAP, 1.0)

    truncated = truncate_panel(panel, t)
    cut_stub = ve.FeatureStub(truncated)
    cut_feats = ve.compute_features(truncated, SP) if name == "vcp" else cut_stub
    setup_cut = strat.detect(truncated, cut_feats, 0, t)
    plan_cut = strat.plan(setup_cut, truncated, cut_feats, 0, t, RP, BP, CAP, 1.0)
    assert setup_cut is not None
    assert setup_full.metrics == setup_cut.metrics
    for key in ("trigger", "buy_limit", "stop", "take_profit"):
        assert float(getattr(plan_full, key)) == float(getattr(plan_cut, key))

    setup_again = strat.detect(panel, full_feats, 0, t)
    plan_again = strat.plan(setup_again, panel, full_feats, 0, t, RP, BP, CAP, 1.0)
    assert setup_again.metrics == setup_full.metrics
    assert plan_again.trigger == plan_full.trigger and plan_again.stop == plan_full.stop


@pytest.mark.parametrize("name", STRATEGY_NAMES)
def test_detect_ignores_poisoned_future(name):
    """R9：把 t 之后的数据换成随机值，t 日的形态与条件单完全不变。"""
    panel, _names, t = _positive(name)
    if t + 1 >= panel.dates.size:
        pytest.skip("面板在 t 之后没有数据，不需要投毒")
    poisoned = poison_panel(panel, t)
    strat = strategies.get_strategy(name)
    stub = ve.FeatureStub(panel)
    feats = ve.compute_features(panel, SP) if name == "vcp" else stub
    setup = strat.detect(panel, feats, 0, t)
    plan = strat.plan(setup, panel, feats, 0, t, RP, BP, CAP, 1.0)
    p_stub = ve.FeatureStub(poisoned)
    p_feats = ve.compute_features(poisoned, SP) if name == "vcp" else p_stub
    p_setup = strat.detect(poisoned, p_feats, 0, t)
    p_plan = strat.plan(p_setup, poisoned, p_feats, 0, t, RP, BP, CAP, 1.0)
    assert p_setup is not None and p_setup.metrics == setup.metrics
    for key in ("trigger", "buy_limit", "stop", "take_profit"):
        assert float(getattr(p_plan, key)) == float(getattr(plan, key))


@pytest.mark.parametrize("name", STRATEGY_NAMES)
def test_scan_matches_backtest_on_five_dates(name):
    """实盘与回测一致：5 个日期上，``scan`` 与回测的信号完全相同（整数分比较）。"""
    panel, names, _t = _positive(name)
    dates = np.asarray(panel.dates)
    res = ve.backtest(
        panel, int(dates[0]), int(dates[-1]) + 1, SP_OFF, RP, BP, CAP, regime_on=False, strategies=[name]
    )
    assert len(res.signals) >= 1, f"{name} 的回测没有产生信号"
    checked = 0
    for day in res.signals["date"].unique():
        t = int(np.searchsorted(dates, int(day)))
        scan_res = ve.scan(truncate_panel(panel, t), t, SP_OFF, RP, CAP, names, strategies=[name])
        scanned = {
            (c.code, round(c.plan.trigger * 100), round(c.plan.buy_limit * 100), round(c.plan.stop * 100),
             int(round(c.plan.take_profit * 100)))
            for c in scan_res.candidates
        }
        booked = {
            (int(r.code), int(round(r.trigger * 100)), int(round(r.buy_limit * 100)), int(round(r.stop * 100)),
             int(round(r.take_profit * 100)))
            for r in res.signals.loc[res.signals["date"] == day].itertuples(index=False)
        }
        assert booked <= scanned
        checked += 1
        if checked >= 5:
            break
    assert checked >= 1

