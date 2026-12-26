"""T13 测试：市场风险闸门（指标、影子交易、规则、R9 投毒、已知性、一致性、耗时）。"""

from __future__ import annotations

import dataclasses
import time

import numpy as np
import pytest

import config
import vcp_engine as ve
from strategies import base as strategy_base
from tests.helpers import make_panel, poison_panel, random_walk_panel, staggered_vcp_panel, truncate_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0
N_DAYS = 90
DATES = np.arange(20240101, 20240101 + N_DAYS, dtype=np.int64)


def metrics_baseline(n: int = N_DAYS) -> dict:
    """平静市场的指标（宽度 60%、无恐慌、波动百分位 10）。"""
    return {
        "breadth": np.full(n, 0.60),
        "ew_ret": np.full(n, 0.001),
        "down_share": np.zeros(n),
        "limdown": np.zeros(n),
        "ew_below_ma50": np.zeros(n, dtype=bool),
        "vol20": np.full(n, 0.01),
        "vol_pctl": np.full(n, 10.0),
    }


def quiet_stats(_: int) -> dict:
    """没有影子交易的统计。"""
    return {"fail_rate": float("nan"), "known": 0, "consec_stops": 0, "drawdown_r": 0.0, "closed": 0}


def build_states(m: dict, stats=quiet_stats, sp=SP) -> list[ve.RegimeState]:
    return [ve._regime_state(t, DATES, m, stats, sp) for t in range(DATES.size)]


def suffix_panel(panel, start: int):
    """面板的后缀（从第 ``start`` 行到末尾），字段名与 Panel 一致。"""
    from types import SimpleNamespace

    rows = slice(int(start), None)
    fields = {name: np.ascontiguousarray(getattr(panel, name)[rows]) for name in ve._PANEL_FIELDS}
    return SimpleNamespace(dates=np.ascontiguousarray(panel.dates[rows]), codes=np.ascontiguousarray(panel.codes), **fields)


# ---------------------------------------------------------------------------
# 规则（§4.9）
# ---------------------------------------------------------------------------


def test_panic_day_pauses_five_days_then_recovers():
    """合成恐慌日（跌停占比 4%）→ 当天及之后 4 个交易日「暂停」，第 5 个交易日恢复。"""
    m = metrics_baseline()
    m["limdown"][70] = 0.04
    states = build_states(m)

    assert states[69].mult == 1.0 and states[69].level == "正常"
    for t in range(70, 75):
        assert states[t].mult == 0.0 and states[t].level == "暂停"
        assert any(reason.startswith("恐慌：跌停占比 4.0%") for reason in states[t].reasons)
    assert states[75].mult == 1.0 and states[75].level == "正常" and states[75].reasons == []


def test_breadth_weak_recovers_after_recover_days():
    """宽度 35% 持续 2 天后恢复到 45% → 恢复后的第 3 天才回到「正常」（RECOVER_DAYS = 3）。"""
    m = metrics_baseline()
    m["breadth"][40] = 0.35
    m["breadth"][41] = 0.35
    m["breadth"][42:] = 0.45
    states = build_states(m)

    assert states[39].level == "正常"
    assert states[40].mult == 0.5 and states[41].mult == 0.5 and states[42].mult == 0.5 and states[43].mult == 0.5
    assert states[44].level == "正常"  # 窗口 [42, 44] 的宽度都 ≥ 40%


def test_breadth_extreme_stops():
    """宽度极弱（< 25%）→ 暂停。"""
    m = metrics_baseline()
    m["breadth"][50] = 0.20
    states = build_states(m)
    assert states[50].mult == 0.0 and states[50].level == "暂停"
    assert any(reason.startswith("宽度极弱") for reason in states[50].reasons)


def test_trend_break_and_vol_expansion():
    """趋势破坏（等权指数跌破 MA50 且宽度 < 30%）→ 暂停；波动放大（百分位 ≥ 90）→ 减半。"""
    m = metrics_baseline()
    m["ew_below_ma50"][60] = True
    m["breadth"][60] = 0.28
    m["vol_pctl"][65] = 95.0
    states = build_states(m)
    assert states[60].level == "暂停" and any(r.startswith("趋势破坏") for r in states[60].reasons)
    assert states[65].mult == 0.5 and any(r.startswith("波动放大") for r in states[65].reasons)
    assert states[68].level == "正常"


def test_consecutive_stops_rule():
    """连续 3 笔止损 → 减半（窗口 [t−2, t]）。"""
    m = metrics_baseline()

    def stats(s: int) -> dict:
        consec = 3 if 30 <= s <= 32 else 0
        return {"fail_rate": float("nan"), "known": 0, "consec_stops": consec, "drawdown_r": 0.0, "closed": 3}

    states = build_states(m, stats)
    assert states[29].level == "正常"
    assert states[30].mult == 0.5 and any(r.startswith("连续止损 3 笔") for r in states[30].reasons)
    assert states[34].mult == 0.5  # 窗口 [32, 34] 仍包含 t = 32（23 日之前恢复）
    assert states[35].level == "正常"


def test_breakout_fail_rate_requires_min_samples():
    """突破失败率：已知结果不足 5 笔时规则不生效；≥ 5 笔且 ≥ 60% 在 5 日内止损 → 减半。"""
    m = metrics_baseline()

    def stats(s: int) -> dict:
        if s < 20:
            return {"fail_rate": float("nan"), "known": 0, "consec_stops": 0, "drawdown_r": 0.0, "closed": 0}
        if s < 40:
            return {"fail_rate": 0.80, "known": 4, "consec_stops": 0, "drawdown_r": 0.0, "closed": 4}
        return {"fail_rate": 0.70, "known": 10, "consec_stops": 0, "drawdown_r": 0.0, "closed": 10}

    states = build_states(m, stats)
    assert all(state.level == "正常" for state in states[:40])  # 样本不足时规则不生效
    assert states[40].mult == 0.5 and any(r.startswith("突破失败率 70%") for r in states[40].reasons)


def test_shadow_drawdown_pauses():
    """影子交易累计 R 从高点回撤 ≥ 7R → 暂停（窗口 [t−9, t]）。"""
    m = metrics_baseline()

    def stats(s: int) -> dict:
        dd = 7.5 if 30 <= s <= 32 else 0.0
        return {"fail_rate": float("nan"), "known": 0, "consec_stops": 0, "drawdown_r": dd, "closed": 5}

    states = build_states(m, stats)
    assert states[30].level == "暂停" and any(r.startswith("影子回撤 7.5R") for r in states[30].reasons)
    assert states[41].level == "暂停"  # 窗口 [32, 41] 仍包含 t = 32
    assert states[42].level == "正常"


def test_disabled_regime_is_always_normal():
    """REGIME_ENABLED=False 时固定「正常」（仍带宽度用于展示）。"""
    sp_off = dataclasses.replace(SP, REGIME_ENABLED=False)
    m = metrics_baseline()
    m["limdown"][10] = 0.09
    states = build_states(m, sp=sp_off)
    assert all(state.mult == 1.0 and state.level == "正常" and state.reasons == [] for state in states)


def test_holiday_rule_only_when_enabled():
    """长假规则默认关闭；打开后长假前的最后 2 个交易日暂停。"""
    dates = np.array([20240102, 20240103, 20240104, 20240105, 20240108, 20240109, 20240110], dtype=np.int64)
    sp_off = dataclasses.replace(SP, HOLIDAY_RULE=False)
    sp_on = dataclasses.replace(SP, HOLIDAY_RULE=True, HOLIDAY_GAP_DAYS=3, HOLIDAY_PRE_BARS=2)
    m = metrics_baseline(dates.size)
    off = [ve._regime_state(t, dates, m, quiet_stats, sp_off) for t in range(dates.size)]
    on = [ve._regime_state(t, dates, m, quiet_stats, sp_on) for t in range(dates.size)]
    assert all(state.level == "正常" for state in off)
    # 20240105 → 20240108 间隔 3 天：20240104 与 20240105（休市前最后 2 个交易日）都暂停
    assert on[2].level == "暂停" and on[3].level == "暂停"
    assert on[1].level == "正常" and on[4].level == "正常"


# ---------------------------------------------------------------------------
# 影子交易的已知性（§4.9）
# ---------------------------------------------------------------------------


def _trade(entry: int, exit_: int, r: float, reason: str, stopped5: bool) -> dict:
    return {
        "code": 600000,
        "signal_idx": entry - 1,
        "entry_idx": entry,
        "exit_idx": exit_,
        "known5_idx": min(exit_, entry + int(SP.FAIL_DAYS)),
        "r": r,
        "reason": reason,
        "stopped5": stopped5,
    }


def test_shadow_trade_known_only_after_exit_date():
    """在 t+1 卖出的交易，在 t 日的统计中不出现；t+1 当天才计入。"""
    trades = [_trade(entry=10, exit_=11, r=-1.0, reason=ve.REASON_STOP, stopped5=True)]
    at_10 = ve._shadow_stats_at(10, trades, SP)
    at_11 = ve._shadow_stats_at(11, trades, SP)
    assert at_10["closed"] == 0 and at_10["consec_stops"] == 0 and at_10["drawdown_r"] == 0.0
    assert at_11["closed"] == 1 and at_11["consec_stops"] == 1


def test_stopped_within_five_days_known_only_at_min_of_stop_and_entry_plus_five():
    """"5 个交易日内止损"在 min(止损日, 入场日+5) 之前不计入；未止损的交易在入场 +5 天后按未止损计入。"""
    late_stop = _trade(entry=10, exit_=18, r=-1.0, reason=ve.REASON_STOP, stopped5=False)
    assert ve._shadow_stats_at(14, [late_stop], SP)["known"] == 0
    assert ve._shadow_stats_at(15, [late_stop], SP)["known"] == 1  # 入场 + 5 = 15 才可知
    fast_stop = _trade(entry=10, exit_=12, r=-1.0, reason=ve.REASON_CLOSE_BREAK, stopped5=True)
    assert ve._shadow_stats_at(11, [fast_stop], SP)["known"] == 0
    stats_12 = ve._shadow_stats_at(12, [fast_stop], SP)
    assert stats_12["known"] == 1 and stats_12["closed"] == 1


def test_close_break_counts_as_stop_and_fail_rate_uses_known_trades():
    """"收盘破位"离场计为止损：连续止损与突破失败率都会把它算进去。"""
    trades = [
        _trade(entry=10, exit_=12, r=-1.0, reason=ve.REASON_CLOSE_BREAK, stopped5=True),
        _trade(entry=11, exit_=13, r=-1.0, reason=ve.REASON_STOP, stopped5=True),
        _trade(entry=12, exit_=14, r=-1.0, reason=ve.REASON_STOP, stopped5=True),
        _trade(entry=13, exit_=15, r=2.0, reason=ve.REASON_MA10, stopped5=False),
        _trade(entry=14, exit_=16, r=-1.0, reason=ve.REASON_STOP, stopped5=True),
    ]
    for idx, item in enumerate(trades):
        item["code"] = 600000 + idx
    stats = ve._shadow_stats_at(16, trades, SP)
    assert stats["closed"] == 5 and stats["consec_stops"] == 1  # 最后一笔止损，前一笔是 MA10 离场
    assert stats["known"] == 5 and stats["fail_rate"] == pytest.approx(4 / 5)
    m = metrics_baseline()

    def stats_at(s: int) -> dict:
        return stats if s == 16 else quiet_stats(s)

    states = build_states(m, stats_at)
    assert states[16].mult == 0.5
    assert any(r.startswith("突破失败率 80%") for r in states[16].reasons)


class _AlwaysStrategy:
    """测试用策略：每天对每只股票都发信号，止损放宽到 8%、不设均线/时间止损（用于检验名额上限）。"""

    name = "always"
    label = "always"
    regime_exempt = frozenset()

    def prefilter(self, f, panel):
        return np.asarray(panel.traded, dtype=bool)

    def detect(self, panel, f, j, t):
        return None if t < 1 else ve.Setup(kind="always", metrics={}, values={})

    def plan(self, setup, panel, f, j, t, rp, bp, capital, mult):
        raw = int(np.asarray(panel.close_raw)[t, j])
        px = raw / 100.0
        up, _ = strategy_base.next_day_limits(raw, rp)
        trigger = strategy_base.floor_tick(px * 1.01)
        if strategy_base._cents(trigger) >= strategy_base._cents(up):
            return ve.Reject("突破需涨停")
        buy_limit = min(strategy_base.floor_tick(trigger * float(rp.BUY_LIMIT_MULT)), up)
        stop = strategy_base.clamp_stop(strategy_base.floor_tick(buy_limit * 0.90), buy_limit, rp)
        return strategy_base.make_order_plan(
            trigger, buy_limit, stop, raw, rp, bp, int(np.asarray(panel.dates)[t]), capital, mult,
            strategy=self.name, entry_type="break_above", exit=ve.ExitSpec(),
        )

    def score(self, setup, f, j, t):
        return 1.0


def test_shadow_trades_respect_position_capacity():
    """影子交易的名额上限：同时占用的名额不超过 MAX_POSITIONS（与组合回测的口径一致）。"""
    n_days, n_codes = 20, 6
    panel = make_panel(
        np.full((n_days, n_codes), 10.0),
        high=np.full((n_days, n_codes), 10.3),
        low=np.full((n_days, n_codes), 9.9),
        listed_days=300,
    )
    feats = ve.FeatureStub(panel)
    strat = _AlwaysStrategy()
    limited = ve._shadow_trades(panel, feats, SP, RP, BP, 0, n_days - 1, strategy=strat)
    assert limited, "合成面板上应当有影子交易"
    busy: dict[int, int] = {}
    for item in limited:
        for day in range(int(item["entry_idx"]), int(item["exit_idx"]) + 1):
            busy[day] = busy.get(day, 0) + 1
    assert max(busy.values()) <= int(RP.MAX_POSITIONS)
    assert len(limited) == int(RP.MAX_POSITIONS)  # 全部持有到最后一天，名额被第一批占满
    unlimited = ve._shadow_trades(panel, feats, SP, RP, BP, 0, n_days - 1, strategy=strat, capacity=0)
    assert len(unlimited) > len(limited)


def test_shadow_trades_use_shadow_capital_and_one_lot_fallback(monkeypatch):
    """影子交易股数按 SHADOW_CAPITAL 计算（参考股数为 0 时按 1 手），且不受 CAPITAL 变化影响。"""
    panel, _ = staggered_vcp_panel(n_vcp=2, n_dummy=2, spacing=0)
    feats = ve.compute_features(panel, SP)
    T = int(panel.dates.size)
    trades = ve._shadow_trades(panel, feats, SP, RP, BP, 0, T - 1)
    assert trades, "合成面板上应当有影子交易"
    assert all(item["shares"] % 100 == 0 and item["shares"] >= 100 for item in trades)
    # 影子本金 2,000：买得起 1 手（约 1,934 元），但 1 手止损亏损超过 2.5% 上限 → 参考股数 0 → 按 1 手
    tiny = dataclasses.replace(BP, SHADOW_CAPITAL=2000.0)
    tiny_trades = ve._shadow_trades(panel, feats, SP, RP, tiny, 0, T - 1)
    assert tiny_trades and all(item["shares"] == 100 for item in tiny_trades)
    monkeypatch.setattr(config, "CAPITAL", 500000.0)
    before = ve.market_regime(panel, feats, SP, RP, BP, T - 5, T - 1)
    monkeypatch.setattr(config, "CAPITAL", 500.0)
    after = ve.market_regime(panel, feats, SP, RP, BP, T - 5, T - 1)
    assert [s.mult for s in before] == [s.mult for s in after]
    assert [s.reasons for s in before] == [s.reasons for s in after]


# ---------------------------------------------------------------------------
# 指标一致性与 R9 投毒
# ---------------------------------------------------------------------------


def test_metrics_bitwise_equal_across_load_lengths():
    """``ew_below_ma50``、``vol_pctl`` 在加载长度不同的面板上逐位相等（按同一交易日比较）。"""
    panel = random_walk_panel(n_codes=20, n_days=420, seed=11)
    t = 350
    short = truncate_panel(panel, t)
    tail = suffix_panel(panel, 120)  # 只加载最近 300 根
    f_full = ve.compute_features(panel, SP)
    f_short = ve.compute_features(short, SP)
    f_tail = ve.compute_features(tail, SP)
    m_full = ve._regime_metrics(panel, f_full, SP)
    m_short = ve._regime_metrics(short, f_short, SP)
    m_tail = ve._regime_metrics(tail, f_tail, SP)
    for key in ("breadth", "ew_ret", "down_share", "limdown", "vol20", "vol_pctl"):
        left, mid, right = m_full[key][t], m_short[key][t], m_tail[key][t - 120]
        assert (left == mid) or (np.isnan(left) and np.isnan(mid))
        assert (left == right) or (np.isnan(left) and np.isnan(right))
    assert bool(m_full["ew_below_ma50"][t]) == bool(m_short["ew_below_ma50"][t])
    assert bool(m_full["ew_below_ma50"][t]) == bool(m_tail["ew_below_ma50"][t - 120])


def test_r9_poison_after_d_keeps_prefix_states():
    """R9：投毒 D 日之后的数据，D 日及之前的闸门状态（含原因与指标）完全不变。"""
    panel = random_walk_panel(n_codes=16, n_days=420, seed=5)
    d = 330
    poisoned = poison_panel(panel, d, seed=99)
    f_clean = ve.compute_features(panel, SP)
    f_poison = ve.compute_features(poisoned, SP)
    clean = ve.market_regime(panel, f_clean, SP, RP, BP, d - 20, d)
    dirty = ve.market_regime(poisoned, f_poison, SP, RP, BP, d - 20, d)
    assert len(clean) == len(dirty) == 21
    for left, right in zip(clean, dirty):
        assert left.mult == right.mult and left.level == right.level
        assert left.reasons == right.reasons
        assert repr(sorted(left.metrics.items())) == repr(sorted(right.metrics.items()))


def test_parity_scan_and_backtest_regime():
    """Parity：实盘 ``scan`` 与回测在同一天的闸门状态与原因完全相同。"""
    panel, names = staggered_vcp_panel(n_vcp=3, n_dummy=3, spacing=150)
    dates = np.asarray(panel.dates)
    res = ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=True)
    checked = 0
    for day in res.regime["date"].tolist()[::120]:
        t = int(np.searchsorted(dates, int(day)))
        state = ve.scan(truncate_panel(panel, t), t, SP, RP, CAP, names).regime
        row = res.regime.loc[res.regime["date"] == int(day)].iloc[0]
        assert state.mult == pytest.approx(float(row["mult"]))
        assert state.level == str(row["level"])
        assert "；".join(state.reasons) == str(row["reasons"])
        checked += 1
    assert checked >= 3


def test_regime_live_speed_under_5s():
    """400 根面板上实盘计算闸门（含特征）的耗时 < 5 秒。"""
    panel = random_walk_panel(n_codes=150, n_days=400, seed=3)
    t = int(panel.dates.size) - 1
    start = time.perf_counter()
    feats = ve.compute_features(panel, SP)
    states = ve.market_regime(panel, feats, SP, RP, BP, t, t)
    elapsed = time.perf_counter() - start
    assert len(states) == 1
    assert elapsed < 5.0