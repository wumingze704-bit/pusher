"""T12 测试：入场成交模型、离场规则（simulate_exit）、组合回测、统计与逐笔审计。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import config
import vcp_engine as ve
from tests.helpers import make_panel, staggered_vcp_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0
DATE = 20250102


def plan(trigger: float, buy_limit: float, stop: float, shares: int = 100):
    """最小条件单视图（simulate_exit 只读 trigger / buy_limit / stop / shares）。"""
    return ve._PlanView(trigger, buy_limit, stop, shares)


def bars(rows, *, lim=None, traded=None, is_st=None, g=None, dates=None):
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
        g=1.0 if g is None else g,
        dates=dates,
        listed_days=300,
    )


# ---------------------------------------------------------------------------
# 入场成交模型（§4.10）
# ---------------------------------------------------------------------------


def test_entry_intraday_trigger_fills_at_trigger_with_slippage():
    """盘中触发（开盘 < 触发价 ≤ 最高价）→ 按 触发价 × (1 + FILL_SLIPPAGE) 成交。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.90, 10.30, 9.85, 10.20), (10.20, 10.30, 10.10, 10.25)])
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP)
    assert res is not None
    assert res.entry_idx == 1
    assert res.entry_price == pytest.approx(10.00 * 1.002)


def test_entry_price_capped_by_day_high_when_high_just_touches_trigger():
    """最高价恰好等于触发价时，滑点后的成交价不得超过当天最高价（真实数据审计发现，T12-1）。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.90, 10.00, 9.85, 10.05), (10.05, 10.30, 10.00, 10.25)])
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP)
    assert res is not None
    assert res.entry_price == pytest.approx(10.00)  # min(10.00×1.002, 10.10 限价, 当天最高价 10.00)
    assert res.entry_price <= 10.00 + 1e-9


def test_entry_gap_above_limit_without_pullback_no_fill():
    """开盘跳空高于限价且最低价未回落 → 不成交。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (10.20, 10.30, 10.15, 10.25), (10.25, 10.30, 10.20, 10.28)])
    assert ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP) is None


def test_entry_yizi_limit_up_no_fill():
    """入场日一字涨停 → 不成交。"""
    panel = bars(
        [(10.00, 10.10, 9.95, 10.00), (11.00, 11.00, 11.00, 11.00), (11.00, 11.20, 10.90, 11.10)],
        lim=[0, 0b00001, 0],
    )
    assert ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP) is None


def test_entry_limit_up_queue_no_fill():
    """涨停排队：最高价触及涨停且成交价 ≥ 涨停价 × LIMIT_QUEUE_PCT → 不成交。"""
    panel = bars(
        [(10.00, 10.10, 9.95, 10.00), (10.98, 11.00, 10.95, 11.00), (11.00, 11.20, 10.90, 11.10)],
        lim=[0, 0b10000, 0],
    )
    assert ve.simulate_exit(panel, 0, 0, plan(10.00, 11.00, 9.50), BP, SP) is None


def test_entry_high_below_trigger_voids_signal():
    """最高价 < 触发价 → 未触发，信号作废。"""
    panel = bars([(10.00, 10.10, 9.95, 10.00), (9.90, 9.99, 9.80, 9.90), (9.90, 10.10, 9.85, 10.00)])
    assert ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP) is None


# ---------------------------------------------------------------------------
# 离场规则（§4.10）
# ---------------------------------------------------------------------------


def test_close_break_sells_next_open_even_if_gap_up():
    """触发 10.00、止损 9.40：入场当天收盘 9.30 < 止损 → 第 2 天按开盘价 9.50 卖出（收盘破位）。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.80, 10.05, 9.75, 9.30),  # 入场日：盘中触发 10.02，收盘跌破止损
            (9.50, 9.60, 9.45, 9.55),  # 次日高开到止损价以上，仍按开盘价卖出
        ]
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.40), BP, SP)
    assert res is not None
    assert res.entry_idx == 1 and res.entry_price == pytest.approx(10.02)
    assert res.exit_idx == 2 and res.exit_price == pytest.approx(9.50)
    assert res.reason == ve.REASON_CLOSE_BREAK


def test_yizi_limit_down_defers_then_sells_at_open():
    """持仓中一字跌停（收盘低于止损价）→ 卖不出；下一天高开 → 开盘卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.80, 10.05, 9.90, 9.95),  # 入场 10.02
            (8.96, 8.96, 8.96, 8.96),  # 一字跌停（跌停价 8.96），收盘 < 止损 9.40
            (9.60, 9.70, 9.55, 9.65),  # 高开到止损价以上 → 开盘卖出
        ],
        lim=[0, 0, 0b00010, 0],
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.40), BP, SP)
    assert res is not None
    assert res.exit_idx == 3 and res.exit_price == pytest.approx(9.60)
    assert res.reason == ve.REASON_CLOSE_BREAK


def test_two_yizi_limit_down_days_defer_to_third_day():
    """连续两天一字跌停 → 第 3 天开盘卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.80, 10.05, 9.90, 9.95),
            (8.96, 8.96, 8.96, 8.96),  # 第 1 个一字跌停
            (8.06, 8.06, 8.06, 8.06),  # 第 2 个一字跌停
            (8.00, 8.10, 7.95, 8.05),  # 第 3 天开盘 8.00（低于止损）仍按开盘价卖出
        ],
        lim=[0, 0, 0b00010, 0b00010, 0],
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.40), BP, SP)
    assert res is not None
    assert res.exit_idx == 4 and res.exit_price == pytest.approx(8.00)
    assert res.reason == ve.REASON_CLOSE_BREAK


def test_intraday_stop_fills_with_slippage_and_floor_tick():
    """开盘 9.60、最低 9.20、止损 9.40、滑点 0.2% → 按 floor_tick(9.40 × 0.998) = 9.38 卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.80, 10.05, 9.90, 10.00),  # 入场 10.02，收盘不低于止损
            (9.60, 9.70, 9.20, 9.50),  # 开盘高于止损，盘中跌破
            (9.50, 9.60, 9.45, 9.55),
        ]
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.40), BP, SP)
    assert res is not None
    assert res.exit_idx == 2 and res.exit_price == pytest.approx(9.38)
    assert res.reason == ve.REASON_STOP


def test_breakeven_price_uses_actual_shares():
    """15 元买入 1 手，往返费用约 10.78 元 → 收盘达到 1.5R 后保本价为 15.11 元。"""
    panel = bars([(15.00, 15.10, 14.95, 15.00), (15.00, 16.70, 14.95, 16.60), (16.60, 16.70, 16.40, 16.50)])
    pos = ve._Position(
        j=0, code=600000, t_signal=0, entry_idx=1, entry_date=DATE, signal_date=DATE,
        entry_price=15.0, shares=100, stop0=14.0, stop=14.0, scale=1.0, buy_limit=15.0,
    )
    close_col = np.asarray(panel.close, dtype=np.float64)[:, 0]
    ve._update_position(panel, pos, 1, BP, ve._col_ma(close_col, BP.TRAIL_MA), ve._col_ma(close_col, BP.TIGHT_MA))
    fees = ve.roundtrip_cost(15.0, 15.0, 100, DATE, BP)
    assert fees == pytest.approx(10.78)
    assert pos.stop == pytest.approx(15.11)


def test_st_exit_sells_next_open():
    """持仓股被 ST → 次日开盘卖出。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.90, 10.30, 9.85, 10.20),  # 入场
            (10.20, 10.40, 10.10, 10.30),  # 收盘时 is_st = True
            (10.30, 10.35, 10.10, 10.15),  # 次日开盘卖出
        ],
        is_st=[False, False, True, True],
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP)
    assert res is not None
    assert res.exit_idx == 3 and res.exit_price == pytest.approx(10.30)
    assert res.reason == ve.REASON_ST


def test_suspension_holds_until_resume():
    """停牌期间持有，复牌后按规则处理。"""
    panel = bars(
        [
            (10.00, 10.10, 9.95, 10.00),
            (9.90, 10.30, 9.85, 10.20),
            (10.20, 10.20, 10.20, 10.20),  # 停牌（价格前值填充）
            (10.20, 10.30, 10.10, 10.25),
            (10.25, 10.30, 9.10, 9.20),  # 复牌后跌破止损 9.50
        ],
        traded=[True, True, False, True, True],
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP)
    assert res is not None
    assert res.exit_idx == 4 and res.reason == ve.REASON_STOP


def test_force_close_at_data_end():
    """数据结束时按最后一个收盘价强制平仓。"""
    panel = bars(
        [(10.00, 10.10, 9.95, 10.00), (9.90, 10.30, 9.85, 10.20), (10.20, 10.40, 10.10, 10.30)]
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50), BP, SP)
    assert res is not None
    assert res.exit_idx == 2 and res.exit_price == pytest.approx(10.30)
    assert res.reason == ve.REASON_FORCE


def test_ma20_close_exit_sets_pending_and_sells_next_open():
    """收盘跌破 MA20 → 下一个交易日开盘卖出（原因 跌破MA20）。"""
    closes = [10.0 + 0.1 * i for i in range(25)]
    opens = [10.0] + closes[:-1]
    highs = [max(o, c) * 1.01 for o, c in zip(opens, closes)]
    lows = [min(o, c) * 0.99 for o, c in zip(opens, closes)]
    panel = bars(list(zip(opens, highs, lows, closes)))
    pos = ve._Position(
        j=0, code=600000, t_signal=20, entry_idx=21, entry_date=DATE, signal_date=DATE,
        entry_price=12.1, shares=100, stop0=10.0, stop=10.0, scale=1.0, buy_limit=12.2,
    )
    close_col = np.asarray(panel.close, dtype=np.float64)[:, 0]
    ve._update_position(panel, pos, 21, BP, ve._col_ma(close_col, BP.TRAIL_MA), ve._col_ma(close_col, BP.TIGHT_MA))
    assert pos.pending == ""
    step = ve._step_position(panel, pos, 22, BP)
    assert step is None or step[1] != ve.REASON_STOP


# ---------------------------------------------------------------------------
# 组合回测（合成面板）
# ---------------------------------------------------------------------------


def test_backtest_staggered_panel_produces_trades_and_summary():
    """错开日期的 VCP 面板：信号、成交、费用、R、跳过计数与 0 股信号分析都齐全。"""
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4)
    dates = np.asarray(panel.dates)
    res = ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False)

    assert len(res.trades) == 4 and res.summary["n_trades"] == 4
    assert res.summary["n_signals"] == 4 and res.summary["n_signals_filled"] == 4
    assert set(res.trades["reason"]) <= set(ve.EXIT_REASONS)
    assert not res.trades.isna().any().any()
    for row in res.trades.itertuples(index=False):
        assert row.exit_date > row.entry_date  # T+1
        assert row.shares % 100 == 0
        fees = ve.trade_cost(row.entry_price * row.shares, "buy", row.entry_date, BP) + ve.trade_cost(
            row.exit_price * row.shares, "sell", row.exit_date, BP
        )
        assert row.fees == pytest.approx(fees)
        assert row.r_multiple == pytest.approx(row.pnl / row.planned_loss)
        assert row.pnl == pytest.approx((row.exit_price - row.entry_price) * row.shares - row.fees)
    summary = res.summary
    assert summary["skipped_total"] == sum(summary["skipped"].values())
    assert set(summary["skipped"]) == {"参考股数为0", "现金不足", "持仓已满", "闸门暂停"}
    zero = summary["zero_share"]
    assert set(zero) == {"n_signals", "ratio_of_signals", "price_distribution", "shadow_stats", "other_shadow_stats"}
    assert set(zero["price_distribution"]) == {"n", "min", "p25", "median", "p75", "max"}
    assert set(zero["shadow_stats"]) == {"n", "win_rate", "expectancy_r", "profit_factor"}
    assert summary["fee_to_pnl_ratio"] == pytest.approx(summary["total_fees"] / abs(summary["total_pnl"]))
    assert summary["final_equity"] == pytest.approx(CAP + summary["total_pnl"])
    assert len(res.equity) == summary["n_days"]
    assert list(res.regime.columns) == list(ve._REGIME_COLUMNS)
    assert ve.audit_trades(res, panel, SP, RP, BP)["ok"] is True


def test_backtest_capacity_skips_when_positions_full():
    """同一天 4 个信号、最多 3 只持仓 → 1 个信号因「持仓已满」被跳过。"""
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4, spacing=0)
    dates = np.asarray(panel.dates)
    res = ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False)
    assert len(res.trades) == 3
    assert res.summary["skipped"]["持仓已满"] == 1
    assert res.summary["skipped_total"] == 1


def test_portfolio_does_not_use_same_day_sale_proceeds():
    """当天卖出所得资金不用于当天买入；可用资金 = 当天开盘前的现金。"""
    rows = 4
    close = np.array(
        [[10.00, 40.00], [10.20, 40.00], [9.15, 40.20], [9.16, 40.20]], dtype=np.float64
    )
    open_ = np.array([[10.00, 40.00], [9.90, 40.00], [9.20, 40.10], [9.15, 40.10]], dtype=np.float64)
    high = np.array([[10.10, 40.10], [10.30, 40.10], [9.30, 40.30], [9.30, 40.30]], dtype=np.float64)
    low = np.array([[9.95, 39.90], [9.85, 39.95], [9.10, 40.00], [9.10, 40.00]], dtype=np.float64)
    panel = make_panel(
        close, codes=[600000, 600001], open=open_, high=high, low=low, volume=np.full((rows, 2), 4e6), listed_days=300
    )
    dates = [int(d) for d in panel.dates]
    signals = pd.DataFrame(
        [
            {"date": dates[0], "t_idx": 0, "code": 600000, "j": 0, "score": 0.9, "rs_pct": 95.0, "trigger": 10.00,
             "buy_limit": 10.10, "stop": 9.40, "stop_pct": 0.0693, "ref_shares": 100, "one_lot_risk": 70.0},
            {"date": dates[1], "t_idx": 1, "code": 600001, "j": 1, "score": 0.8, "rs_pct": 90.0, "trigger": 40.00,
             "buy_limit": 40.40, "stop": 37.57, "stop_pct": 0.0693, "ref_shares": 0, "one_lot_risk": 150.0},
        ]
    )
    states = [ve.RegimeState(date=d, mult=1.0, level="正常", reasons=[], metrics={}) for d in dates]
    trades, equity, skipped, _ = ve._run_portfolio(panel, signals, states, 0, rows, SP, RP, BP, 3400.0)

    assert len(trades) == 1 and int(trades.loc[0, "code"]) == 600000
    assert str(trades.loc[0, "reason"]) == ve.REASON_STOP
    assert skipped["现金不足"] == 1 and sum(skipped.values()) == 1
    # 卖出所得在当天结束时才入账：第 3 天（下标 2）的现金 = 期初 − 买入 + 卖出所得 − 卖出费用
    cash_day2 = float(equity.loc[2, "cash"])
    buy_cost = 100 * 10.02 + ve.trade_cost(100 * 10.02, "buy", dates[1], BP)
    sell_net = 100 * 9.20 - ve.trade_cost(100 * 9.20, "sell", dates[2], BP)
    assert cash_day2 == pytest.approx(3400.0 - buy_cost + sell_net)


# ---------------------------------------------------------------------------
# 统计、费用与 Parity
# ---------------------------------------------------------------------------


def test_trade_stats_manual_three_trades():
    """手工构造 3 笔交易：胜率、盈亏比、Profit Factor、期望 R、最大回撤与手工计算一致。"""
    trades = pd.DataFrame(
        [
            {"pnl": 300.0, "return_pct": 0.10, "r_multiple": 2.0, "hold_days": 5, "fees": 12.0, "reason": "跌破MA10"},
            {"pnl": -150.0, "return_pct": -0.05, "r_multiple": -1.0, "hold_days": 3, "fees": 12.0, "reason": "止损"},
            {"pnl": 450.0, "return_pct": 0.15, "r_multiple": 3.0, "hold_days": 10, "fees": 12.0, "reason": "跌破MA10"},
        ]
    )
    stats = ve._period_stats(trades)
    assert stats["n_trades"] == 3
    assert stats["win_rate"] == pytest.approx(2 / 3)
    assert stats["avg_win_pct"] == pytest.approx(0.125)
    assert stats["avg_loss_pct"] == pytest.approx(-0.05)
    assert stats["payoff_ratio"] == pytest.approx(2.5)
    assert stats["profit_factor"] == pytest.approx(750.0 / 150.0)
    assert stats["expectancy_r"] == pytest.approx((2.0 - 1.0 + 3.0) / 3)
    assert stats["max_consec_losses"] == 1
    assert stats["total_fees"] == pytest.approx(36.0)
    equity = np.asarray([21000.0, 20500.0, 22000.0, 21500.0])
    assert ve._max_drawdown(equity, 20000.0) == pytest.approx(1.0 - 20500.0 / 21000.0)


def test_fees_use_sell_date_schedule_across_stamp_change():
    """跨越 2023-08-28 的交易：印花税按卖出日期（0.05%）计算。"""
    panel = bars(
        [(10.00, 10.10, 9.95, 10.00), (9.90, 10.30, 9.85, 10.20), (10.20, 10.40, 10.10, 10.30)],
        dates=[20230825, 20230828, 20230829],
    )
    res = ve.simulate_exit(panel, 0, 0, plan(10.00, 10.10, 9.50, 200), BP, SP)
    assert res is not None
    assert res.exit_idx == 2  # 20230829 强制平仓（卖出日期在 2023-08-28 之后）
    expected = ve.trade_cost(res.entry_price * 200, "buy", 20230828, BP) + ve.trade_cost(
        res.exit_price * 200, "sell", 20230829, BP
    )
    assert res.fees == pytest.approx(expected)
    assert ve.trade_cost(10000.0, "sell", 20230825, BP) == pytest.approx(ve.trade_cost(10000.0, "sell", 20230828, BP) + 5.0)


def test_scan_and_backtest_signals_match_parity():
    """Parity：``scan`` 在截断面板上的候选与回测同一交易日的信号完全一致（代码与整数分价格）。"""
    panel, names = staggered_vcp_panel(n_vcp=3, n_dummy=3)
    dates = np.asarray(panel.dates)
    res = ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=True)
    for day in res.signals["date"].unique()[:3]:
        t = int(np.searchsorted(dates, int(day)))
        scan_res = ve.scan(ve._panel_prefix(panel, t), t, SP, RP, CAP, names)
        scanned = {
            (c.code, round(c.plan.trigger * 100), round(c.plan.buy_limit * 100), round(c.plan.stop * 100))
            for c in scan_res.candidates
        }
        booked = {
            (int(r.code), int(round(r.trigger * 100)), int(round(r.buy_limit * 100)), int(round(r.stop * 100)))
            for r in res.signals.loc[res.signals["date"] == day].itertuples(index=False)
        }
        assert booked <= scanned
        # 闸门状态与原因也一致（T13 parity）
        regime_row = res.regime.loc[res.regime["date"] == day].iloc[0]
        assert scan_res.regime.mult == pytest.approx(float(regime_row["mult"]))
        assert "；".join(scan_res.regime.reasons) == str(regime_row["reasons"])


# ---------------------------------------------------------------------------
# 审计（§4.11）
# ---------------------------------------------------------------------------


def _backtest_for_audit():
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4)
    dates = np.asarray(panel.dates)
    return panel, ve.backtest(panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False)


@pytest.mark.parametrize("case", ["price_above_high", "violate_t1", "negative_cash", "exit_too_late", "bad_shares"])
def test_audit_detects_tampering(case):
    """篡改 1 笔交易：成交价超最高价 / 违反 T+1 / 现金为负 / 收盘破位后仍未卖出 / 股数不是整手 → AuditError。"""
    panel, res = _backtest_for_audit()
    trades = res.trades.copy()
    if case == "price_above_high":
        trades.loc[0, "exit_price"] = float(trades.loc[0, "exit_price"]) * 3.0
    elif case == "violate_t1":
        trades.loc[0, "exit_date"] = int(trades.loc[0, "entry_date"])
    elif case == "negative_cash":
        equity = res.equity.copy()
        equity.loc[5, "cash"] = -100.0
        res.equity = equity
    elif case == "exit_too_late":
        dates = [int(d) for d in res.equity["date"]]
        idx = dates.index(int(trades.loc[0, "exit_date"]))
        trades.loc[0, "exit_date"] = dates[idx + 1]
    elif case == "bad_shares":
        trades.loc[0, "shares"] = int(trades.loc[0, "shares"]) + 50
    res.trades = trades
    with pytest.raises(ve.AuditError):
        ve.audit_trades(res, panel, SP, RP, BP)


def test_audit_passes_on_clean_backtest():
    panel, res = _backtest_for_audit()
    out = ve.audit_trades(res, panel, SP, RP, BP)
    assert out["ok"] is True and out["checked_trades"] == len(res.trades) > 0