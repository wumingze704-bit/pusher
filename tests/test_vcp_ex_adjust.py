"""T16 测试：次日除权调整（apply_ex_adjust 纯函数 + annotate_next_day_ex 查询）。"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd
import pytest

import config
import data_manager as dm
import vcp_engine as ve

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0
DATE = 20250102


def make_plan():
    """用 build_order 生成一个正常条件单（触发 12.35 / 限价 12.47 / 止损 11.90）。"""
    pat = ve.VcpPattern(
        pivot=12.34, last_low=11.90, depths=[0.24, 0.11, 0.05], n_contractions=3, base_len=60, delta=0.05,
        pivots_idx=[],
    )
    plan = ve.build_order(pat, 1230, 0.30, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert (plan.trigger, plan.buy_limit, plan.stop) == (12.35, 12.47, 11.90)
    return plan


def test_apply_ex_adjust_cash_dividend_10_pay_5():
    """每 10 股派 5 元：ref = (12.30 − 0.5)，三个价格按 k 换算并重新校验涨停价与参考股数。"""
    plan = make_plan()
    out = ve.apply_ex_adjust(plan, 1230, 0.50, 0.0, RP, BP, DATE, CAP, 1.0)

    k = (12.30 - 0.50) / 12.30
    assert out.trigger == 11.84  # floor_tick(12.35 × k)
    assert out.trigger == ve.floor_tick(plan.trigger * k)
    assert out.buy_limit == 11.95  # floor_tick(11.84 × 1.01)
    assert out.stop == 11.41  # floor_tick(11.90 × k)，仍在 4%–8% 区间内
    assert out.limit_up_next == 12.98  # 涨停价(ref = 11.80)
    assert out.limit_up_next == ve.limit_up_cents(1180) / 100.0
    assert out.ref_shares == ve.position_size(out.buy_limit, out.stop, CAP, CAP, 1.0, RP, BP, DATE)
    assert out.ref_shares % 100 == 0 and out.ref_shares > 0
    assert out.notes == [ve.EX_NOTE_ADJUSTED]
    assert ve._cents(out.stop) < ve._cents(out.trigger) <= ve._cents(out.buy_limit) <= ve._cents(out.limit_up_next)


def test_apply_ex_adjust_share_split_10_for_10():
    """10 转 10（每股送转 1 股）：k = 0.5，价格减半，参考股数增加。"""
    plan = make_plan()
    out = ve.apply_ex_adjust(plan, 1230, 0.0, 1.0, RP, BP, DATE, CAP, 1.0)

    assert out.trigger == 6.17  # floor_tick(12.35 × 0.5)
    assert out.buy_limit == 6.23  # floor_tick(6.17 × 1.01)
    assert out.stop == 5.95  # floor_tick(11.90 × 0.5)
    assert out.limit_up_next == ve.limit_up_cents(615) / 100.0
    assert out.ref_shares == ve.position_size(out.buy_limit, out.stop, CAP, CAP, 1.0, RP, BP, DATE)
    assert out.ref_shares > plan.ref_shares
    assert out.notes == [ve.EX_NOTE_ADJUSTED]


@pytest.mark.parametrize(
    ("close_cents", "cash", "ratio"),
    [(1230, 0.50, 0.0), (1230, 0.0, 1.0), (2500, 1.20, 0.0), (800, 0.0, 0.5), (2000, 2.56, 0.0)],
)
def test_apply_ex_adjust_outputs_satisfy_constraints(close_cents, cash, ratio):
    """换算后的输出始终满足价格约束（整数分比较）、止损幅度 4%–8%、股数为 100 的整数倍。"""
    pat = ve.VcpPattern(
        pivot=close_cents / 100.0 + 0.04, last_low=close_cents / 100.0 * 0.95, depths=[0.24, 0.11, 0.05],
        n_contractions=3, base_len=60, delta=0.05, pivots_idx=[],
    )
    plan = ve.build_order(pat, close_cents, close_cents / 100.0 * 0.03, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    out = ve.apply_ex_adjust(plan, close_cents, cash, ratio, RP, BP, DATE, CAP, 1.0)
    ref = (close_cents / 100.0 - cash) / (1.0 + ratio)
    down = ve.limit_down_cents(int(round(ref * 100))) / 100.0
    assert ve._cents(out.stop) < ve._cents(out.trigger) <= ve._cents(out.buy_limit) <= ve._cents(out.limit_up_next)
    assert ve._cents(out.stop) > ve._cents(down)
    assert out.ref_shares % 100 == 0
    assert config.RISK.MIN_STOP_PCT - 1e-3 <= out.stop_pct <= config.RISK.MAX_STOP_PCT + 1e-3
    assert out.one_lot_cost == pytest.approx(100.0 * out.buy_limit)


def test_apply_ex_adjust_rejects_invalid_input():
    """除权参考价非正 / 负红利 / 非法收盘价 → ValueError。"""
    plan = make_plan()
    with pytest.raises(ValueError):
        ve.apply_ex_adjust(plan, 1230, 12.30, 0.0, RP, BP, DATE, CAP, 1.0)
    with pytest.raises(ValueError):
        ve.apply_ex_adjust(plan, 1230, -0.1, 0.0, RP, BP, DATE, CAP, 1.0)
    with pytest.raises(ValueError):
        ve.apply_ex_adjust(plan, 0, 0.1, 0.0, RP, BP, DATE, CAP, 1.0)


# ---------------------------------------------------------------------------
# annotate_next_day_ex（查询 + 提示）
# ---------------------------------------------------------------------------


@dataclass
class _Cand:
    """最小候选股替身（annotate_next_day_ex 只读 code / name / plan）。"""

    code: int
    name: str
    plan: object


@dataclass
class _Res:
    """最小 ScanResult 替身。"""

    date: int
    candidates: list
    regime: object
    next_date: int = 0
    funnel: dict = field(default_factory=dict)
    compact_list: list = field(default_factory=list)
    rejects: list = field(default_factory=list)


def _scan_like(n_candidates: int = 1):
    plan = make_plan()
    candidates = [_Cand(600000 + i, f"测试{i}", plan) for i in range(n_candidates)]
    regime = ve.RegimeState(date=DATE, mult=1.0, level="正常", reasons=[], metrics={"breadth": 0.5})
    return _Res(DATE, candidates, regime)


def _dividend_frame(operate: str, cash: float = 0.50, stocks: float = 0.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["sh.600000"],
            "dividOperateDate": [operate],
            "dividCashPsBeforeTax": [cash],
            "dividCashPsAfterTax": [cash * 0.9],
            "dividStocksPs": [stocks],
            "dividReserveToStockPs": [0.0],
        }
    )


def test_annotate_next_day_ex_adjusts_plan(monkeypatch):
    """命中除权日：参数按 §4.6 换算，备注带上「已换算」，next_date 写入下一个交易日。"""
    res = _scan_like(1)
    monkeypatch.setattr(dm, "_dividend_rows", lambda code, years: _dividend_frame("2026-12-18", 0.50))
    monkeypatch.setattr(dm, "_close_cents_on", lambda code, day: 1230)

    out = dm.annotate_next_day_ex(res, 20261218)

    assert out.next_date == 20261218
    plan = out.candidates[0].plan
    assert plan.trigger == 11.84 and plan.stop == 11.41
    assert ve.EX_NOTE_ADJUSTED in plan.notes
    assert res.candidates[0].plan.trigger == 12.35  # 原对象未被修改


def test_annotate_next_day_ex_query_failure_adds_unknown_note(monkeypatch):
    """查询失败：候选股带「未能确认」提示，主流程不中断，参数不变。"""
    res = _scan_like(2)

    def boom(code, years):
        raise dm.DataSourceError("BaoStock 不可用")

    monkeypatch.setattr(dm, "_dividend_rows", boom)

    out = dm.annotate_next_day_ex(res, 20261218)

    assert out.next_date == 20261218
    for cand in out.candidates:
        assert cand.plan.trigger == 12.35  # 未换算
        assert ve.EX_NOTE_UNKNOWN in cand.plan.notes


def test_annotate_next_day_ex_no_event_and_no_candidates(monkeypatch):
    """没有命中除权日时参数不变；没有候选股时只写 next_date。"""
    monkeypatch.setattr(dm, "_dividend_rows", lambda code, years: _dividend_frame("2026-06-26", 28.0))
    res = _scan_like(1)
    out = dm.annotate_next_day_ex(res, 20261218)
    assert out.candidates[0].plan.trigger == 12.35 and out.candidates[0].plan.notes == []
    empty = dm.annotate_next_day_ex(_Res(DATE, [], ve.RegimeState(DATE, 1.0, "正常", [], {})), 20261218)
    assert empty.next_date == 20261218 and empty.candidates == []


@pytest.mark.live
def test_live_dividend_date_for_600519():
    """live：600519 的 2026-12-18 是除权除息日（每 10 股派 256 元 → 每股 25.6 元）。"""
    with dm.bs_session():
        rows = dm._dividend_rows(600519, [2026, 2025])
    event = dm._ex_event_on(rows, 20261218)
    assert event is not None
    cash, ratio = event
    assert cash == pytest.approx(25.6)
    assert ratio == pytest.approx(0.0)