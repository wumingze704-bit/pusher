"""T11 测试：条件单参数（OrderPlan / Reject）、参考股数（position_size）与实盘扫描（scan）。"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

import config
import vcp_engine as ve
from tests.helpers import make_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
# T11 的用例只验证漏斗 / 条件单 / 排序逻辑：合成面板只有 4 只股票（宽度 25%），
# 真实闸门会判为「暂停」，与 T11 的固定「正常」约定无关，所以这两处关掉闸门（T13 接入）。
SP_OFF = dataclasses.replace(SP, REGIME_ENABLED=False)
CAP = 20000.0
DATE = 20250102  # 2023-08-28 之后：印花税 0.05%、过户费 0.001%


def pat(pivot: float, last_low: float, depths: tuple[float, ...] = (0.24, 0.11, 0.05)) -> ve.VcpPattern:
    """手工构造 VcpPattern（不需要跑 ZigZag）。"""
    return ve.VcpPattern(
        pivot=pivot,
        last_low=last_low,
        depths=list(depths),
        n_contractions=len(depths),
        base_len=60,
        delta=0.05,
        pivots_idx=[],
    )


def cents(x: float) -> int:
    """价格（元）→ 整数分（N4）。"""
    return int(round(float(x) * 100.0))


ZERO_FEE = config.BacktestParams(
    COMMISSION=0.0,
    MIN_COMMISSION=0.0,
    FEE_SCHEDULE={"stamp": ((0, 0.0),), "transfer": ((0, 0.0),)},
)


# ---------------------------------------------------------------------------
# build_order
# ---------------------------------------------------------------------------


def test_build_order_normal_case():
    plan = ve.build_order(pat(12.34, 11.90), 1230, 0.30, 1.0, RP, BP, DATE, CAP, 1.0)

    assert isinstance(plan, ve.OrderPlan)
    assert (plan.trigger, plan.buy_limit, plan.stop) == (12.35, 12.47, 11.90)
    assert plan.stop_pct == pytest.approx((12.47 - 11.90) / 12.47)
    assert plan.limit_up_next == pytest.approx(13.53)  # 涨停价(12.30)
    assert plan.ref_shares == 500
    assert plan.one_lot_cost == pytest.approx(1247.0)
    # 回收费用与 roundtrip_cost 完全一致（含最低 5 元佣金）
    fee = ve.roundtrip_cost(12.47, 12.47, 500, DATE, BP)
    assert plan.est_roundtrip_fee == pytest.approx(fee)
    assert plan.fee_pct == pytest.approx(fee / (12.47 * 500))
    assert plan.ref_loss == pytest.approx(500 * (12.47 - 11.90) + ve.roundtrip_cost(12.47, 11.90, 500, DATE, BP))
    assert plan.one_lot_risk == pytest.approx(
        100 * (12.47 - 11.90) + ve.roundtrip_cost(12.47, 11.90, 100, DATE, BP)
    )
    assert plan.one_lot_risk_pct == pytest.approx(plan.one_lot_risk / CAP)
    assert plan.notes == []


def test_build_order_trigger_at_limit_up_is_rejected():
    # 收盘 10.00 → 次日涨停 11.00；枢轴 10.99 的触发价正好是 11.00
    out = ve.build_order(pat(10.99, 10.20), 1000, 0.10, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(out, ve.Reject)
    assert out.reason == "突破需涨停"


def test_build_order_buy_limit_capped_by_limit_up():
    # 收盘 10.00 → 涨停 11.00；trigger=10.91 → 10.91×1.01=11.02 被截断到 11.00
    plan = ve.build_order(pat(10.90, 10.20), 1000, 0.10, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.trigger == 10.91
    assert plan.buy_limit == 11.00 == plan.limit_up_next
    assert cents(plan.stop) < cents(plan.trigger) <= cents(plan.buy_limit) <= cents(plan.limit_up_next)


def test_build_order_stop_widened_to_min_stop():
    # 止损原为 10.18（距买入限价 10.31 只有 1.3%）→ 放宽到 4%
    plan = ve.build_order(pat(10.20, 10.15), 1000, 0.02, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.buy_limit == 10.31
    assert plan.stop == 9.89  # floor_tick(10.31 × 0.96)
    assert plan.stop_pct == pytest.approx(0.04, abs=1e-3)
    assert plan.stop_pct >= RP.MIN_STOP_PCT - 1e-9


def test_build_order_stop_tightened_to_max_stop():
    # 低点 9.00 在买入限价下方 12.7% → 收紧到 8%
    plan = ve.build_order(pat(10.20, 9.00), 1000, 1.00, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.buy_limit == 10.31
    assert plan.stop == 9.49  # ceil_tick(10.31 × 0.92)
    assert plan.stop_pct == pytest.approx(0.08, abs=1e-3)
    assert plan.stop_pct <= RP.MAX_STOP_PCT + 1e-9


def test_build_order_unaffordable_one_lot_rejected_unless_switch_off():
    bad = ve.build_order(pat(200.00, 196.00), 20500, 2.00, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(bad, ve.Reject)
    assert bad.reason == "1 手金额超过本金"

    relaxed = dataclasses.replace(RP, EXCLUDE_UNAFFORDABLE=False)
    plan = ve.build_order(pat(200.00, 196.00), 20500, 2.00, 1.0, relaxed, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.ref_shares == 0  # 1 手风险超过 2.5% 上限 → 0 股，但仍输出候选
    assert plan.one_lot_risk > 0
    assert plan.ref_loss == 0.0


def test_build_order_float32_pivot_noise():
    # 枢轴 12.339999（float32 存储误差）→ floor_tick 后仍是 12.34，触发价 12.35
    plan = ve.build_order(pat(12.339999, 11.90), 1230, 0.30, 1.0, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert plan.trigger == 12.35
    assert plan.buy_limit == 12.47


# ---------------------------------------------------------------------------
# position_size
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "stop_pct", "expected"),
    [(15.0, 0.05, 300), (65.0, 0.05, 100), (65.0, 0.08, 0), (120.0, 0.04, 100), (122.0, 0.04, 0)],
)
def test_position_size_table(price, stop_pct, expected):
    """本金 20,000、闸门正常、含最低 5 元佣金时的参考股数（§4.5 的验收表）。"""
    stop = round(price * (1.0 - stop_pct), 2)
    shares = ve.position_size(price, stop, CAP, CAP, 1.0, RP, BP, DATE)
    assert shares == expected


def test_position_size_without_fees_is_400_shares():
    """15 元、止损 5%：不含费用时 400 股（含费用后 300 股）。"""
    assert ve.position_size(15.0, 14.25, CAP, CAP, 1.0, RP, ZERO_FEE, DATE) == 400
    assert ve.position_size(15.0, 14.25, CAP, CAP, 1.0, RP, BP, DATE) == 300


def test_position_size_one_lot_cap_scaled_by_regime_mult():
    """1 手止损亏损（含费）与上限都受闸门系数影响：250 元是 mult=0.5 的分界。"""
    # 40 元 / 止损 5%：1 手风险约 212 元 ≤ 250 → 减半时仍给 1 手
    assert ve.position_size(40.0, 38.0, CAP, CAP, 0.5, RP, BP, DATE) == 100
    # 50 元 / 止损 5%：1 手风险约 262 元 → 正常给 1 手，减半后为 0 股
    assert ve.position_size(50.0, 47.5, CAP, CAP, 1.0, RP, BP, DATE) == 100
    assert ve.position_size(50.0, 47.5, CAP, CAP, 0.5, RP, BP, DATE) == 0
    one_lot = 100 * (50.0 - 47.5) + ve.roundtrip_cost(50.0, 47.5, 100, DATE, BP)
    assert 250.0 < one_lot < CAP * RP.ONE_LOT_RISK_CAP


def test_position_size_cash_check_uses_actual_buy_cost():
    """现金按实际买入费用检查：15 元买 1 手需要 1505.02 元（5 元佣金 + 过户费）。"""
    one_lot_cost = 1500.0 + ve.trade_cost(1500.0, "buy", DATE, BP)
    assert one_lot_cost == pytest.approx(1505.02, abs=0.005)
    assert ve.position_size(15.0, 14.25, CAP, 1506.0, 1.0, RP, BP, DATE) == 100
    assert ve.position_size(15.0, 14.25, CAP, 1505.0, 1.0, RP, BP, DATE) == 0


def test_position_size_mult_zero_and_half():
    assert ve.position_size(15.0, 14.25, CAP, CAP, 0.0, RP, BP, DATE) == 0
    assert ve.position_size(15.0, 14.25, CAP, CAP, 1.0, RP, BP, DATE) == 300
    assert ve.position_size(15.0, 14.25, CAP, CAP, 0.5, RP, BP, DATE) == 100
    # 20 元 / 止损 5%：200 股 → 减半正好 100 股
    assert ve.position_size(20.0, 19.0, CAP, CAP, 1.0, RP, BP, DATE) == 200
    assert ve.position_size(20.0, 19.0, CAP, CAP, 0.5, RP, BP, DATE) == 100


def test_position_size_degenerate_inputs():
    assert ve.position_size(15.0, 15.0, CAP, CAP, 1.0, RP, BP, DATE) == 0  # 止损距离为 0
    assert ve.position_size(15.0, 14.25, 0.0, CAP, 1.0, RP, BP, DATE) == 0  # 本金为 0


def test_build_order_outputs_satisfy_price_and_lot_constraints():
    """随机构造一致的输入，输出都满足 stop < trigger ≤ buy_limit ≤ 涨停、stop > 跌停、股数为 100 的倍数。"""
    rng = np.random.default_rng(20250102)
    checked = 0
    for _ in range(200):
        close_raw = int(rng.integers(300, 5000))
        close = close_raw / 100.0
        # 与 detect_vcp 的约束一致：C_t ≤ pivot ≤ C_t / 0.94，且 last_low ∈ [0.90, 0.99]·pivot
        pivot = round(close * float(rng.uniform(1.0, 1.06)), 2)
        last_low = round(pivot * float(rng.uniform(0.90, 0.99)), 2)
        atr20 = round(close * float(rng.uniform(0.005, 0.05)), 3)
        out = ve.build_order(pat(pivot, last_low), close_raw, atr20, 1.0, RP, BP, DATE, CAP, 1.0)
        if isinstance(out, ve.Reject):
            assert out.reason in ("突破需涨停", "1 手金额超过本金")
            continue
        up_next = ve.limit_up_cents(close_raw, RP.LIMIT_PCT)
        down_next = ve.limit_down_cents(close_raw, RP.LIMIT_PCT)
        trigger_c, buy_c, stop_c = cents(out.trigger), cents(out.buy_limit), cents(out.stop)
        assert stop_c < trigger_c <= buy_c <= up_next
        assert stop_c > down_next
        assert out.ref_shares % 100 == 0
        assert out.est_roundtrip_fee == pytest.approx(
            ve.roundtrip_cost(out.buy_limit, out.buy_limit, out.ref_shares or 100, DATE, BP)
        )
        assert out.one_lot_risk == pytest.approx(
            100 * (out.buy_limit - out.stop) + ve.roundtrip_cost(out.buy_limit, out.stop, 100, DATE, BP)
        )
        checked += 1
    assert checked > 100


# ---------------------------------------------------------------------------
# 价格尺度与参数校验
# ---------------------------------------------------------------------------


def test_build_order_scale_applies_to_forward_adjusted_prices():
    # scale = 1 / G_t = 0.5：后复权枢轴 24.68、低点 23.80、ATR 在 t 日尺度为 0.30 → 与不复权案例完全一致
    plan = ve.build_order(pat(24.68, 23.80), 1230, 0.30, 0.5, RP, BP, DATE, CAP, 1.0)
    assert isinstance(plan, ve.OrderPlan)
    assert (plan.trigger, plan.buy_limit, plan.stop) == (12.35, 12.47, 11.90)
    assert plan.ref_shares == 500


def test_build_order_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        ve.build_order(None, 1230, 0.3, 1.0, RP, BP, DATE, CAP, 1.0)
    with pytest.raises(ValueError):
        ve.build_order(pat(12.34, 11.90), 1230, 0.3, 0.0, RP, BP, DATE, CAP, 1.0)


# ---------------------------------------------------------------------------
# scan（T11：闸门固定为“正常”，mult = 1）
# ---------------------------------------------------------------------------

N_PREFIX = 190
N_DAYS = N_PREFIX + 150
VCP_LEGS = [
    (0, 40, 8.0, 20.00),
    (40, 55, 20.00, 15.00),
    (55, 70, 15.00, 19.50),
    (70, 85, 19.50, 17.16),
    (85, 100, 17.16, 19.05),
    (100, 115, 19.05, 19.05 * 0.95),
    (115, 130, 19.05 * 0.95, 18.85),
    (130, 149, 18.85, 18.75),
]


def _vcp_series(prefix_start: float) -> np.ndarray:
    """190 根前缀（从 ``prefix_start`` 线性涨到 8.0）+ 150 根 VCP 窗口（25% → 12% → 5%）。"""
    window = np.empty(150, dtype=np.float64)
    for start, end, p0, p1 in VCP_LEGS:
        window[start : end + 1] = np.linspace(p0, p1, end - start + 1)
    return np.concatenate([np.linspace(prefix_start, 8.0, N_PREFIX), window])


def _vcp_panel(n_vcp: int = 1, n_dummy: int = 3):
    """``n_vcp`` 只 VCP 形态股 + ``n_dummy`` 只下跌股（保证 VCP 股 RS 百分位 ≥ 70）。"""
    series = [_vcp_series(4.0 - 0.05 * i) for i in range(n_vcp)]
    dummies = [np.linspace(10.0, 9.5 - 0.1 * i, N_DAYS) for i in range(n_dummy)]
    close = np.column_stack(series + dummies)
    prev = np.vstack([close[:1], close[:-1]])
    spread = np.full(close.shape, 0.005)
    spread[-10:, :n_vcp] = 0.0005  # 最后 10 天振幅收缩 → ATR10/ATR50 达标
    high = np.maximum(prev, close) * (1.0 + spread)
    low = np.minimum(prev, close) * (1.0 - spread)
    volume = np.full(close.shape, 4e6)
    volume[N_PREFIX + 100 : N_PREFIX + 116, :n_vcp] = 3e6  # 最后一次收缩区间缩量
    volume[-5:, :n_vcp] = 2.2e6  # 量比 5/50 ≈ 0.63
    codes = [600000 + i for i in range(close.shape[1])]
    names = {code: f"股票{i:02d}" for i, code in enumerate(codes)}
    panel = make_panel(close, codes=codes, volume=volume, high=high, low=low, listed_days=300)
    return panel, names


def test_scan_single_candidate_funnel_and_fields():
    panel, names = _vcp_panel(n_vcp=1, n_dummy=3)
    t = panel.dates.size - 1

    res = ve.scan(panel, t, SP_OFF, RP, CAP, names)

    assert res.date == int(panel.dates[t])
    assert res.next_date == 0  # 由调用方填写（vcp_engine 不读日历）
    assert res.regime.mult == 1.0 and res.regime.level == "正常" and res.regime.reasons == []
    assert 0.0 <= res.regime.metrics["breadth"] <= 1.0
    counts = [res.funnel[key] for key in ("eligible", "trend", "prefilter", "vcp", "order")]
    assert counts == sorted(counts, reverse=True) and counts == [4, 1, 1, 1, 1]
    assert len(res.candidates) == 1
    cand = res.candidates[0]
    assert (cand.code, cand.name) == (600000, "股票00")
    assert cand.pattern.n_contractions == 3
    assert cand.plan.trigger == 19.15 and cand.plan.buy_limit == 19.34 and cand.plan.stop == 18.56
    assert cand.plan.ref_shares == 300
    assert res.compact_list == [] and res.rejects == []
    # 评分公式（§4.7）
    m = cand.metrics
    expected = (
        0.5 * cand.rs_pct / 100.0
        + 0.25 * (1.0 - cand.pattern.depths[-1] / SP.DLAST_MAX)
        + 0.25 * (1.0 - m["vol_ratio"] / SP.VOL_RATIO_MAX)
    )
    assert cand.score == pytest.approx(expected)
    assert set(m) == {"atr_ratio", "vol_ratio", "ma200_slope", "ma50_slope", "pivot_dist"}
    assert m["pivot_dist"] < 0  # 收盘价在枢轴下方
    assert m["ma200_slope"] > 0 and m["atr_ratio"] < SP.ATR_RATIO_MAX
    assert cand.rs_pct == pytest.approx(100.0)


def test_scan_sorts_candidates_and_builds_compact_list():
    panel, names = _vcp_panel(n_vcp=12, n_dummy=28)
    t = panel.dates.size - 1

    res = ve.scan(panel, t, SP, RP, CAP, names)

    assert res.funnel["eligible"] == 40
    assert res.funnel["vcp"] == 12 and res.funnel["order"] == 12
    assert len(res.candidates) == 12
    scores = [c.score for c in res.candidates]
    assert scores == sorted(scores, reverse=True)
    rs_values = [c.rs_pct for c in res.candidates]
    assert rs_values == sorted(rs_values, reverse=True)
    top_n, compact_n = int(RP.TOP_N), int(RP.COMPACT_N)
    expected_compact = [
        (c.code, c.name, c.plan.trigger, c.plan.stop) for c in res.candidates[top_n : top_n + compact_n]
    ]
    assert res.compact_list == expected_compact
    assert len(res.compact_list) == 2  # 12 − TOP_N(10)
    assert res.rejects == []


def test_scan_prefilter_pass_without_pattern_reports_rejects():
    close = np.linspace(10.0, 20.0, N_DAYS)  # 单边上涨：通过趋势/流动性，但没有收缩结构
    dummies = np.column_stack([close, np.linspace(10.0, 9.0, N_DAYS), np.linspace(10.0, 9.5, N_DAYS)])
    prev = np.vstack([dummies[:1], dummies[:-1]])
    spread = np.full(dummies.shape, 0.005)
    spread[-10:, 0] = 0.0005
    high = np.maximum(prev, dummies) * (1.0 + spread)
    low = np.minimum(prev, dummies) * (1.0 - spread)
    volume = np.full(dummies.shape, 4e6)
    volume[-5:, 0] = 2.2e6
    panel = make_panel(dummies, codes=[600000, 600001, 600002], volume=volume, high=high, low=low, listed_days=300)
    names = {600000: "单边上涨", 600001: "下跌一", 600002: "下跌二"}

    res = ve.scan(panel, panel.dates.size - 1, SP, RP, CAP, names)

    assert res.candidates == []
    assert res.funnel["prefilter"] == 1 and res.funnel["vcp"] == 0 and res.funnel["order"] == 0
    assert len(res.rejects) == 1
    reject = res.rejects[0]
    assert (reject.code, reject.name) == (600000, "单边上涨")
    assert reject.reason
    assert reject.rs_pct >= SP.RS_MIN_PCT


def test_scan_handles_early_index_empty_names_and_invalid_index():
    panel, _ = _vcp_panel(n_vcp=1, n_dummy=3)
    # 第 50 行：traded_60 还没满足 → 预筛为空，漏斗为 0，不报错
    early = ve.scan(panel, 50, SP, RP, CAP, {})
    assert early.candidates == [] and early.funnel["prefilter"] == 0
    assert early.funnel["vcp"] == 0 and early.funnel["order"] == 0

    # names 缺省时候选股名称为空字符串
    last = ve.scan(panel, panel.dates.size - 1, SP, RP, CAP, {})
    assert last.candidates[0].name == ""

    with pytest.raises(ValueError):
        ve.scan(panel, -1, SP, RP, CAP, {})
    with pytest.raises(ValueError):
        ve.scan(panel, panel.dates.size, SP, RP, CAP, {})



def test_scan_result_formats_with_notifier():
    """T11 输出的字段与 notifier.format_daily（T15）的字段约定一致（不联网，只格式化）。"""
    import data_manager as dm
    import notifier as nf

    panel, names = _vcp_panel(n_vcp=1, n_dummy=3)
    res = ve.scan(panel, panel.dates.size - 1, SP_OFF, RP, CAP, names, statuses={"vcp": "通过"})
    rep = dm.UpdateReport(date=res.date, source="em", rows_added=4, n_stocks=4)

    summary, md = nf.format_daily(rep, res)

    assert summary.startswith("VCP ")
    assert "## VCP 收盘扫描" in md
    assert "漏斗：合格 4 → 趋势 1 → 预筛 1 → VCP 1 → 条件单 1" in md
    assert "- 条件：股价 ≥ **19.15** 时，以 **19.34** 限价买入" in md
    assert "止损 **18.56**（-4.0%） · 次日涨停 20.63" in md
    assert "参考 300 股（按 1.5% 风险，含费） · 止损亏损约 247 元" in md
    assert "收缩 3 次：25.7% → 12.9% → 5.9% · 基底 110 天" in md
    assert "距枢轴 -2.1%" in md

