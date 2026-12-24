"""T10 测试：ZigZag 拐点、VcpPattern 与 detect_vcp（不含 I/O、不联网）。"""

from __future__ import annotations

import time

import numpy as np
import pytest

import config
import vcp_engine as ve

SP = config.STRATEGY
WINDOW = int(SP.VCP_WINDOW)


def make_path(legs: list[tuple[int, int, float, float]], n: int = WINDOW) -> np.ndarray:
    """由 (起始下标, 结束下标, 起点价格, 终点价格) 线性插值拼出完整价格路径（要求覆盖全部下标）。"""
    path = np.empty(n, dtype=np.float64)
    filled = np.zeros(n, dtype=bool)
    for start, end, p0, p1 in legs:
        path[start : end + 1] = np.linspace(p0, p1, end - start + 1)
        filled[start : end + 1] = True
    if not filled.all():
        raise ValueError(f"legs 没有覆盖全部下标：{np.flatnonzero(~filled)[:5]}")
    return path


def make_volume() -> np.ndarray:
    """收缩过程中逐段缩量：第一次收缩区间 > 中间 > 最后一次收缩区间。"""
    vol = np.full(WINDOW, 8e5)
    vol[:55] = 1e6
    vol[100:] = 5e5
    return vol


# 正样本：25% → 12% → 5% 三次收缩；atr50_pct=0.04 → δ = 1.5×0.04 = 0.06
POSITIVE_LEGS = [
    (0, 40, 8.0, 20.0),
    (40, 55, 20.0, 15.0),
    (55, 70, 15.0, 19.5),
    (70, 85, 19.5, 17.16),
    (85, 100, 17.16, 19.05),
    (100, 115, 19.05, 19.05 * 0.95),
    (115, 130, 19.05 * 0.95, 18.85),
    (130, 149, 18.85, 18.75),
]
ATR50_PCT = 0.04


def positive_path() -> np.ndarray:
    """正样本的收盘/最高/最低路径（无影线）。"""
    return make_path(POSITIVE_LEGS)


# ---------------------------------------------------------------------------
# ZigZag
# ---------------------------------------------------------------------------


def _sawtooth() -> np.ndarray:
    """+10% / −6% 交替的锯齿序列（δ=5% 时每个转折都应被确认）。"""
    return make_path(
        [
            (0, 10, 10.0, 11.0),
            (10, 20, 11.0, 10.34),
            (20, 30, 10.34, 11.374),
            (30, 40, 11.374, 10.6916),
            (40, 50, 10.6916, 11.7608),
        ],
        n=51,
    )


def test_zigzag_sawtooth_pivots_alternate_and_match_manual():
    path = _sawtooth()
    pivots, direction, tentative = ve.zigzag(path, path, 0.05)

    assert [kind for kind, _, _ in pivots] == ["L", "H", "L", "H", "L"]
    assert [idx for _, idx, _ in pivots] == [0, 10, 20, 30, 40]
    assert [price for _, _, price in pivots] == pytest.approx([10.0, 11.0, 10.34, 11.374, 10.6916])
    assert direction == 1
    assert tentative == ("H", 50)


def test_zigzag_truncation_keeps_confirmed_pivots():
    path = _sawtooth()
    full, _, _ = ve.zigzag(path, path, 0.05)
    for cut in (1, 11, 26, 37, 46, 51):
        part, _, _ = ve.zigzag(path[:cut], path[:cut], 0.05)
        assert part == full[: len(part)], f"在 {cut} 根处截断后已确认的拐点被改写"
    # 截断到第 48 根时，下标 40 的 L 拐点（回升 5% 后）已被确认
    assert len(ve.zigzag(path[:48], path[:48], 0.05)[0]) == 5


def test_zigzag_rejects_bad_input():
    with pytest.raises(ValueError):
        ve.zigzag(np.ones(3), np.ones(3), 0.0)
    with pytest.raises(ValueError):
        ve.zigzag(np.ones(3), np.ones(4), 0.05)


# ---------------------------------------------------------------------------
# detect_vcp：正样本
# ---------------------------------------------------------------------------


def test_detect_vcp_positive_three_contractions():
    path = positive_path()
    pat = ve.detect_vcp(path, path, path, make_volume(), ATR50_PCT, SP)

    assert pat is not None
    assert pat.n_contractions == 3
    assert pat.depths == pytest.approx([0.25, 0.12, 0.05], abs=1e-9)
    assert pat.pivot == pytest.approx(19.05)
    assert pat.last_low == pytest.approx(19.05 * 0.95)
    assert pat.base_len == 110  # P1 在下标 40 → 150 − 40
    assert pat.delta == pytest.approx(0.06)
    assert pat.pivots_idx == [40, 55, 70, 85, 100, 115]


def test_detect_vcp_delta_clipped_to_bounds():
    path = positive_path()
    low = ve.detect_vcp(path, path, path, make_volume(), 0.001, SP)
    high = ve.detect_vcp(path, path, path, make_volume(), 1.0, SP)
    assert low is not None and low.delta == pytest.approx(SP.ZZ_MIN)
    assert high is not None and high.delta == pytest.approx(SP.ZZ_MAX)


def test_last_contraction_below_delta_is_recognized():
    """最后一次收缩只有 3%（小于 δ=6%）时，用它前后的高点/最低价补齐也能识别。"""
    legs = [
        (0, 40, 8.0, 20.0),
        (40, 55, 20.0, 15.0),
        (55, 70, 15.0, 19.5),
        (70, 85, 19.5, 17.16),
        (85, 100, 17.16, 19.05),
        (100, 115, 19.05, 19.05 * 0.97),
        (115, 130, 19.05 * 0.97, 18.9),
        (130, 149, 18.9, 18.85),
    ]
    path = make_path(legs)
    pat = ve.detect_vcp(path, path, path, make_volume(), ATR50_PCT, SP)

    assert pat is not None
    assert pat.n_contractions == 3
    assert pat.depths[-1] == pytest.approx(0.03)
    assert pat.pivot == pytest.approx(19.05)
    assert pat.last_low == pytest.approx(19.05 * 0.97)


# ---------------------------------------------------------------------------
# detect_vcp：负样本与拒绝原因
# ---------------------------------------------------------------------------

NEGATIVE_CASES = [
    (
        "收缩不递减",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 16.0),
            (55, 70, 16.0, 19.5),
            (70, 85, 19.5, 16.08),
            (85, 130, 16.08, 17.5),
            (130, 149, 17.5, 17.4),
        ],
        0.04,
        "收缩未递减",
    ),
    (
        "第一次回撤 45%",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 11.0),
            (55, 70, 11.0, 19.0),
            (70, 85, 19.0, 17.3),
            (85, 149, 17.3, 17.2),
        ],
        0.04,
        "第一次回撤 45.0% 超出范围",
    ),
    (
        "最后一次回撤 12%",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 14.0),
            (55, 70, 14.0, 19.5),
            (70, 85, 19.5, 15.21),
            (85, 100, 15.21, 19.1),
            (100, 115, 19.1, 16.808),
            (115, 149, 16.808, 16.808),
        ],
        0.04,
        "最后一次回撤 12.0% 超出范围",
    ),
    (
        "已突破枢轴",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 15.0),
            (55, 70, 15.0, 19.5),
            (70, 85, 19.5, 17.16),
            (85, 100, 17.16, 19.05),
            (100, 115, 19.05, 18.0975),
            (115, 144, 18.0975, 19.5),
            (144, 149, 19.5, 19.5),
        ],
        0.02,
        "已突破枢轴",
    ),
    (
        "低点下移 5%",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 15.0),
            (55, 70, 15.0, 15.65),
            (70, 85, 15.65, 14.25),
            (85, 149, 14.25, 14.25),
        ],
        0.02,
        "低点下移",
    ),
    (
        "只有 1 次收缩",
        [
            (0, 40, 8.0, 20.0),
            (40, 55, 20.0, 16.0),
            (55, 149, 16.0, 16.5),
        ],
        0.04,
        "收缩次数不足（1 次）",
    ),
]


@pytest.mark.parametrize(
    ("legs", "atr", "expected"),
    [item[1:] for item in NEGATIVE_CASES],
    ids=[item[0] for item in NEGATIVE_CASES],
)
def test_detect_vcp_negative_cases_report_reason(legs, atr, expected):
    path = make_path(legs)
    pat, reason = ve.detect_vcp_detail(path, path, path, make_volume(), atr, SP)

    assert pat is None, "负样本不应通过 VCP 判定"
    assert expected in reason
    assert ve.detect_vcp(path, path, path, make_volume(), atr, SP) is None

    with pytest.raises(ValueError):
        ve.zigzag(np.ones(3), np.ones(3), 0.0)
    with pytest.raises(ValueError):
        ve.zigzag(np.ones(3), np.ones(4), 0.05)


def test_detect_vcp_rejects_nan_and_short_window():
    path = positive_path()
    nan_path = path.copy()
    nan_path[10] = np.nan
    pat, reason = ve.detect_vcp_detail(nan_path, nan_path, nan_path, make_volume(), ATR50_PCT, SP)
    assert pat is None and reason == "窗口内有 NaN"

    pat2, reason2 = ve.detect_vcp_detail(
        path[:100], path[:100], path[:100], make_volume()[:100], ATR50_PCT, SP
    )
    assert pat2 is None and "窗口不足 150 根" in reason2

    # 多于窗口长度时只看最后 150 根
    longer = np.concatenate([np.full(30, 1.0), path])
    vol = np.concatenate([np.ones(30), make_volume()])
    pat3 = ve.detect_vcp(longer, longer, longer, vol, ATR50_PCT, SP)
    assert pat3 is not None and pat3.n_contractions == 3
    assert pat3.pivot == pytest.approx(19.05)


# ---------------------------------------------------------------------------
# 尺度与精度
# ---------------------------------------------------------------------------


def test_scale_invariance_and_float_dtype():
    path = positive_path()
    base = ve.detect_vcp(path, path, path, make_volume(), ATR50_PCT, SP)
    scaled = ve.detect_vcp(path * 3.7, path * 3.7, path * 3.7, make_volume(), ATR50_PCT, SP)

    assert base is not None and scaled is not None
    assert scaled.n_contractions == base.n_contractions
    assert scaled.base_len == base.base_len
    assert scaled.pivots_idx == base.pivots_idx
    assert scaled.delta == pytest.approx(base.delta)
    assert scaled.pivot == pytest.approx(base.pivot * 3.7, rel=1e-9)
    assert scaled.last_low == pytest.approx(base.last_low * 3.7, rel=1e-9)
    assert scaled.depths == pytest.approx(base.depths, rel=1e-9)

    # 同一组价格分别以 float32 / float64 传入，结果完全相同
    path32 = path.astype(np.float32)
    vol32 = make_volume().astype(np.float32)
    atr32 = np.float32(ATR50_PCT)
    as32 = ve.detect_vcp(path32, path32, path32, vol32, atr32, SP)
    as64 = ve.detect_vcp(
        path32.astype(np.float64),
        path32.astype(np.float64),
        path32.astype(np.float64),
        vol32.astype(np.float64),
        float(atr32),
        SP,
    )
    assert as32 is not None and as64 is not None
    assert as32.pivot == as64.pivot
    assert as32.last_low == as64.last_low
    assert as32.depths == as64.depths
    assert as32.pivots_idx == as64.pivots_idx


def test_detect_vcp_single_call_under_0_2ms():
    path = positive_path()
    vol = make_volume()
    calls = 200
    started = time.perf_counter()
    for _ in range(calls):
        ve.detect_vcp(path, path, path, vol, ATR50_PCT, SP)
    per_call_ms = (time.perf_counter() - started) / calls * 1000.0
    assert per_call_ms < 0.2, f"单次调用 {per_call_ms:.3f}ms 超过 0.2ms"

