"""X2 测试：``dip_below`` 成交模型、``ExitSpec`` 的离场规则、§2.4 的同日顺序与审计（STRATEGIES §2.3、§2.4）。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
import vcp_engine as ve
from strategies.base import ENTRY_BREAK_ABOVE, ENTRY_DIP_BELOW, ExitSpec
from tests.helpers import make_panel, staggered_vcp_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0


def bars(rows, *, lim=None, traded=None, is_st=None, dates=None):
    """由 (open, high, low, close) 元列表构造单只股票的面板。"""
    arr = np.asarray(rows, dtype=np.float64)
    n = arr.shape[0]
    return make_panel(
        arr[:, 3],
        open=arr[:, 0],
        high=arr[:, 1],
        low=arr[:, 2],
        volume=np.full(n, 4e6),
        lim=np.zeros(n, dtype=np.uint8) if lim is None else np.asarray(lim, dtype=np.uint8),
        traded=np.ones(n, dtype=bool) if traded is None else np.asarray(traded, dtype=bool),
        is_st=np.zeros(n, dtype=bool) if is_st is None else np.asarray(is_st, dtype=bool),
        g=1.0,
        dates=dates,
        listed_days=300,
    )


def view(trigger, buy_limit, stop, shares=100, spec=None, take_profit=0.0, entry_type=ENTRY_BREAK_ABOVE):
    return ve._PlanView(trigger, buy_limit, stop, shares, spec, take_profit, entry_type, "test")


# ---------------------------------------------------------------------------
# dip_below 成交模型（§2.3）
# ---------------------------------------------------------------------------


def test_dip_below_open_below_trigger_fills_at_open():
    """回调低吸：开盘价 ≤ 触发价 → 按开盘价成交。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.30, 9.80, 9.20, 9.60), (9.60, 9.70, 9.50, 9.65)])
    res = ve.simulate_exit(panel, 0, 0, view(9.50, 9.55, 8.90, entry_type=ENTRY_DIP_BELOW), BP, SP)
    assert res is not None
    assert res.entry_idx == 1 and res.entry_price == pytest.approx(9.30)


def test_dip_below_intraday_touch_fills_with_slippage():
    """开盘价 > 触发价、最低价 ≤ 触发价 → 按 min(触发价 × (1 + 滑点), 限价) 成交。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.80, 9.90, 9.45, 9.60), (9.60, 9.70, 9.50, 9.65)])
    res = ve.simulate_exit(panel, 0, 0, view(9.50, 9.55, 8.90, entry_type=ENTRY_DIP_BELOW), BP, SP)
    assert res is not None
    assert res.entry_price == pytest.approx(min(9.50 * 1.002, 9.55))


def test_dip_below_not_triggered_voids_signal():
    """最低价 > 触发价 → 未触发，信号作废（不延续到下一天）。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.80, 9.90, 9.60, 9.65), (9.40, 9.45, 9.30, 9.35)])
    assert ve.simulate_exit(panel, 0, 0, view(9.50, 9.55, 8.90, entry_type=ENTRY_DIP_BELOW), BP, SP) is None


def test_dip_below_capped_by_buy_limit():
    """触发价加滑点超过限价时按限价成交。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.70, 9.75, 9.50, 9.60), (9.60, 9.70, 9.50, 9.65)])
    limit = 9.5035  # 略高于 9.50 × 1.002 = 9.519？ 取 min(触发价×1.002, 限价)
    res = ve.simulate_exit(panel, 0, 0, view(9.50, limit, 8.90, entry_type=ENTRY_DIP_BELOW), BP, SP)
    assert res is not None and res.entry_price == pytest.approx(min(9.50 * 1.002, limit))


def test_dip_below_fill_never_above_day_high_and_passes_audit():
    """回调低吸的成交价也不得超过当天最高价（与突破买入一致），否则审计会判定成交价越界。

    开盘 9.41 > 触发价 9.40、最高价只有 9.41 < 9.40 × 1.002：成交价必须夹在最高价 9.41 以内。
    """
    panel = bars([
        (10.00, 10.10, 9.95, 10.00),
        (9.41, 9.41, 9.30, 9.35),
        (9.35, 9.45, 9.30, 9.40),
        (9.40, 9.50, 9.35, 9.45),
    ])
    res = ve.simulate_exit(panel, 0, 0, view(9.40, 9.45, 9.15, entry_type=ENTRY_DIP_BELOW), BP, SP)
    assert res is not None
    assert res.entry_price == pytest.approx(9.41)
    dates = np.asarray(panel.dates)
    signals = pd.DataFrame([
        {
            "code": 600000, "date": int(dates[0]), "trigger": 9.40, "buy_limit": 9.45, "stop": 9.15,
            "entry_type": ENTRY_DIP_BELOW, "take_profit": 0.0, "exit": None, "strategy": "test",
        }
    ])
    row = SimpleNamespace(
        code=600000, signal_date=int(dates[0]), entry_date=int(dates[res.entry_idx]),
        exit_date=int(dates[res.exit_idx]), entry_price=float(res.entry_price),
        exit_price=float(res.exit_price), shares=100, stop=9.15, buy_limit=9.45,
        reason=res.reason, strategy="test",
    )
    ve._audit_trade(row, panel, dates, signals, {600000: 0}, BP)  # 不抛 AuditError


def test_check_plan_dip_below_only_needs_stop_below_trigger():
    """``dip_below`` 的不变量只需 ``stop < trigger ≤ buy_limit``（不要求限价 ≤ 涨停价，§2.2）。"""
    ve.check_plan(8.50, 9.20, 9.25, 11.00, 9.00, ENTRY_DIP_BELOW, 100)  # stop 低于跌停价也合法
    with pytest.raises(AssertionError):
        ve.check_plan(9.30, 9.20, 9.25, 11.00, 9.00, ENTRY_DIP_BELOW, 100)
    with pytest.raises(AssertionError):
        ve.check_plan(8.50, 9.20, 9.25, 11.00, 9.00, ENTRY_BREAK_ABOVE, 100)  # 突破买入必须 stop > 跌停价


# ---------------------------------------------------------------------------
# ExitSpec：止盈 / 时间止损（§2.4）
# ---------------------------------------------------------------------------


def test_take_profit_intraday_fills_with_slippage_floor():
    """盘中触及止盈 → 按 max(最低价, floor_tick(止盈价 × (1 − 滑点))) 卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.95, 10.10),  # 入场 10.00（开盘价即触发价）
            (10.20, 10.90, 10.10, 10.60),  # 最高 10.90 ≥ 止盈 10.80
            (10.60, 10.70, 10.50, 10.55),
        ]
    )
    spec = ExitSpec(take_profit_pct=0.08)
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.50, spec=spec), BP, SP)
    assert res is not None
    assert res.exit_idx == 2 and res.reason == ve.REASON_TAKE_PROFIT
    assert res.exit_price == pytest.approx(ve.floor_tick(10.00 * 1.08 * (1.0 - BP.FILL_SLIPPAGE)))


def test_take_profit_gap_up_open_fills_at_open():
    """开盘价 ≥ 止盈价 → 按开盘价卖出（§2.4 第 2 条）。"""
    panel = bars(
        [(10.00, 10.10, 9.95, 10.00), (10.00, 10.20, 9.95, 10.10), (11.00, 11.10, 10.90, 11.00)]
    )
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.50, spec=ExitSpec(take_profit_pct=0.08)), BP, SP)
    assert res is not None and res.exit_idx == 2 and res.exit_price == pytest.approx(11.00)
    assert res.reason == ve.REASON_TAKE_PROFIT


def test_same_day_stop_and_take_profit_counts_as_stop():
    """同一天同时触及止损和止盈 → 按止损处理（§2.4 第 3 条）。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.98, 10.10),
            (10.00, 10.90, 9.40, 10.00),  # 最高 ≥ 止盈 10.80 且最低 ≤ 止损 9.50
            (10.00, 10.10, 9.90, 10.05),
        ]
    )
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.50, spec=ExitSpec(take_profit_pct=0.08)), BP, SP)
    assert res is not None and res.exit_idx == 2 and res.reason == ve.REASON_STOP


def test_time_stop_sells_next_open_after_n_days():
    """时间止损：持有满 N 个交易日（入场日为第 0 天）→ 第 N+1 天开盘卖出。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00)] + [(10.00, 10.05, 9.95, 10.00)] * 6)
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.00, spec=ExitSpec(time_stop_days=2)), BP, SP)
    assert res is not None
    assert res.entry_idx == 1 and res.exit_idx == 4  # 第 2 天（下标 3）收盘决定 → 下标 4 开盘卖出
    assert res.reason == ve.REASON_TIME_STOP and res.exit_price == pytest.approx(10.00)


def test_time_stop_postponed_when_limit_up_on_due_day():
    """``hold_while_limit_up``：到期当天收盘涨停 → 时间止损顺延 1 天。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.95, 10.10),  # 入场（第 0 天）
            (10.10, 10.30, 10.05, 10.20),  # 第 1 天
            (10.20, 11.22, 10.20, 11.22),  # 第 2 天：收盘涨停 → 顺延
            (11.30, 11.50, 11.20, 11.30),  # 第 3 天（新的到期日）
            (11.30, 11.40, 11.20, 11.25),
        ],
        lim=[0, 0, 0, 0b00100, 0, 0],
    )
    spec = ExitSpec(time_stop_days=2, hold_while_limit_up=True)
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.30, 9.00, spec=spec), BP, SP)
    assert res is not None
    assert res.reason == ve.REASON_TIME_STOP and res.exit_idx == 5



def test_donchian_exit_sells_next_open():
    """``donchian_exit=3``：收盘价跌破前 3 日最低价 → 次日开盘卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.90, 10.10),  # 入场
            (10.10, 10.20, 10.00, 10.15),
            (10.15, 10.20, 10.00, 10.10),
            (10.10, 10.20, 10.00, 10.05),
            (10.05, 10.10, 9.80, 9.85),  # 收盘 9.85 < 前 3 日最低价 10.00
            (9.90, 10.00, 9.85, 9.95),
        ]
    )
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.20, spec=ExitSpec(donchian_exit=3)), BP, SP)
    assert res is not None and res.exit_idx == 6 and res.reason == ve.REASON_DONCHIAN
    assert res.exit_price == pytest.approx(9.90)


def test_trail_ma_uses_reason_with_window_number():
    """``trail_ma=5`` 的均线离场原因为「跌破MA5」。"""
    panel = bars(
        [
            (10.00, 10.05, 9.95, 10.00),
            (10.00, 10.15, 9.95, 10.10),  # 入场 10.00
            (10.10, 10.35, 10.05, 10.30),
            (10.30, 10.55, 10.25, 10.50),
            (10.50, 10.65, 10.45, 10.60),
            (10.60, 10.65, 10.50, 10.55),
            (10.55, 10.55, 10.15, 10.20),  # 收盘 10.20 < MA5(≈10.43) → 次日开盘卖出
            (10.20, 10.30, 10.10, 10.15),
        ]
    )
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.00, spec=ExitSpec(trail_ma=5)), BP, SP)
    assert res is not None and res.reason == "跌破MA5"
    assert res.exit_idx == 7 and res.exit_price == pytest.approx(10.20)


def test_breakeven_r_moves_stop_from_next_day():
    """``breakeven_r=1.0``：收盘浮盈达到 1R 后，次日起止损上移到保本价（含费）。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.95, 10.10),  # 入场 10.00；止损 9.50 → 1R = 0.50
            (10.10, 10.70, 10.05, 10.60),  # 收盘 10.60 ≥ 10.50 → 止损上移到保本价（≈10.11）
            (10.60, 10.65, 10.00, 10.05),  # 最低 10.00 ≤ 保本价 → 盘中止损
            (10.05, 10.20, 9.90, 10.10),
        ]
    )
    spec = ExitSpec(breakeven_r=1.0)
    res = ve.simulate_exit(panel, 0, 0, view(10.00, 10.10, 9.50, spec=spec), BP, SP)
    assert res is not None
    assert res.exit_idx == 3 and res.reason == ve.REASON_STOP
    fees = ve.roundtrip_cost(10.00, 10.00, 100, int(panel.dates[1]), BP)
    breakeven = ve.ceil_tick(10.00 + fees / 100)
    assert breakeven > 10.00
    expected = max(10.00, ve.floor_tick(breakeven * (1.0 - BP.FILL_SLIPPAGE)))
    assert res.exit_price == pytest.approx(expected)


# ---------------------------------------------------------------------------
# 审计扩展（§2.4 末尾：审计能发现止盈与时间止损的违规）
# ---------------------------------------------------------------------------


def _vcp_backtest_res():
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4)
    dates = np.asarray(panel.dates)
    res = ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False)
    return panel, res


@pytest.mark.parametrize("fake_reason", [ve.REASON_TAKE_PROFIT, ve.REASON_TIME_STOP, ve.REASON_DONCHIAN])
def test_audit_detects_fabricated_exit_reason(fake_reason):
    """把一笔交易的离场原因改成审计规则算不出来的（止盈 / 时间止损 / 唐奇安）→ ``AuditError``。"""
    panel, res = _vcp_backtest_res()
    trades = res.trades.copy()
    trades.loc[0, "reason"] = fake_reason
    res.trades = trades
    with pytest.raises(ve.AuditError):
        ve.audit_trades(res, panel, SP, RP, BP)


def test_audit_detects_wrong_take_profit_exit_price():
    """止盈离场的成交价与规则算出的不一致 → ``AuditError``。"""
    panel, res = _vcp_backtest_res()
    trades = res.trades.copy()
    trades.loc[0, "exit_price"] = float(trades.loc[0, "exit_price"]) * 1.05
    trades.loc[0, "reason"] = ve.REASON_TAKE_PROFIT
    res.trades = trades
    with pytest.raises(ve.AuditError):
        ve.audit_trades(res, panel, SP, RP, BP)


def test_independent_exit_matches_simulate_exit_for_extended_specs():
    """独立重算与 ``simulate_exit`` 在止盈 / 时间止损 / 唐奇安 / 均线规格下逐项一致。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (10.00, 10.20, 9.95, 10.10),
            (10.10, 10.70, 10.05, 10.60),
            (10.60, 10.90, 10.30, 10.55),
            (10.55, 10.60, 10.20, 10.30),
            (10.30, 10.40, 9.90, 9.95),
            (9.95, 10.10, 9.85, 10.00),
        ]
    )
    specs = [
        ExitSpec(take_profit_pct=0.05),
        ExitSpec(time_stop_days=2),
        ExitSpec(time_stop_days=2, hold_while_limit_up=True),
        ExitSpec(donchian_exit=3),
        ExitSpec(breakeven_r=1.0, trail_ma=3, tight_ma=2, tighten_gain=0.05),
    ]
    for spec in specs:
        plan = view(10.00, 10.10, 9.50, spec=spec)
        res = ve.simulate_exit(panel, 0, 0, plan, BP, SP)
        assert res is not None
        take_profit = ve._initial_take_profit(spec, plan, res.entry_price)
        idx, price, reason = ve._independent_exit(
            panel, 0, 0, 9.50, 100, res.entry_price, res.entry_idx, BP, spec=spec, take_profit=take_profit
        )
        assert (idx, reason) == (res.exit_idx, res.reason)
        assert price == pytest.approx(res.exit_price)

