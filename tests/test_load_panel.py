"""T04 测试：复权推导 compute_g 与面板加载 load_panel（临时目录 + 合成数据，不联网）。"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

import config
import data_manager as dm
import vcp_engine as ve
from tests.helpers import synth_dates


@pytest.fixture
def temp_paths(tmp_path, monkeypatch):
    """把 config.PATHS 指向临时目录。"""
    paths = config.Paths.under(tmp_path)
    monkeypatch.setattr(config, "PATHS", paths)
    return paths


# ---------------------------------------------------------------------------
# 构造工具
# ---------------------------------------------------------------------------


def bars(rows: list[dict]) -> pd.DataFrame:
    """以元为单位的标准列 DataFrame；未给出的列按 close 推导（open=high=low=close）。"""
    out = []
    for row in rows:
        close = float(row["close"])
        out.append(
            {
                "code": int(row["code"]),
                "date": int(row["date"]),
                "open": float(row.get("open", close)),
                "high": float(row.get("high", close)),
                "low": float(row.get("low", close)),
                "close": close,
                "preclose": float(row.get("preclose", close)),
                "volume": float(row.get("volume", 1_000_000.0)),
                "amount": float(row.get("amount", 1_000_000.0 * close)),
                "is_st": int(row.get("is_st", 0)),
            }
        )
    return pd.DataFrame(out)


def write_market(rows: list[dict]) -> None:
    """写入临时 daily.parquet。"""
    dm.write_daily(dm.normalize_bars(bars(rows)))


def write_calendar(days) -> None:
    """写入临时 calendar.parquet（只作为缓存，不联网）。"""
    arr = np.asarray(days, dtype=np.int32)
    dm._save_calendar(dm.Calendar(dates=arr, covers_until=int(arr.max()), source="test"))


def write_meta(rows: list[dict]) -> None:
    """写入临时 meta.parquet：rows 含 code、name、ipo_date、out_date。"""
    frame = pd.DataFrame(
        [
            {
                "code": int(r["code"]),
                "name": str(r.get("name", "测试")),
                "ipo_date": int(r.get("ipo_date", 0)),
                "out_date": int(r.get("out_date", 0)),
                "updated": 20241231,
            }
            for r in rows
        ]
    )
    dm._write_atomic(dm._meta_to_table(frame), config.PATHS.meta_file)


def flat_market(dates: np.ndarray, codes: list[int]) -> list[dict]:
    """所有股票每天都在 10.00 元成交（收盘=开盘=最高=最低，preclose 也是 10.00）。"""
    rows = []
    for code in codes:
        for day in dates:
            rows.append({"code": code, "date": int(day), "close": 10.0, "preclose": 10.0})
    return rows


# ---------------------------------------------------------------------------
# compute_g
# ---------------------------------------------------------------------------


def test_compute_g_share_split_doubles_g():
    """10 转 10：第 5 天 preclose = 前收盘 / 2 → G 变为 2 倍，后复权价连续。"""
    codes = np.array([600000] * 6)
    close = np.array([1000, 1000, 1000, 1000, 510, 520])
    preclose = np.array([1000, 1000, 1000, 1000, 500, 510])

    g = dm.compute_g(codes, close, preclose, 1.0)

    assert g.dtype == np.float64
    assert g.tolist() == [1.0, 1.0, 1.0, 1.0, 2.0, 2.0]
    adjusted = close * g / 100.0
    assert adjusted[:4].tolist() == [10.0, 10.0, 10.0, 10.0]
    assert adjusted[4] == pytest.approx(10.20)  # 5.10 × 2：相对前收盘 10.00 上涨 2%
    assert adjusted[5] == pytest.approx(10.40)


def test_compute_g_cash_dividend_matches_manual():
    """每股派现 0.5 元：preclose = 前收盘 − 0.5 → r = 1000/950。"""
    codes = np.array([600000] * 5)
    close = np.array([1000, 1000, 1000, 1000, 960])
    preclose = np.array([1000, 1000, 1000, 1000, 950])

    g = dm.compute_g(codes, close, preclose, None)

    assert g[:4].tolist() == [1.0, 1.0, 1.0, 1.0]
    assert g[4] == 1000.0 / 950.0  # 与手工计算逐位相同
    # 前复权价（以第 5 天为 t）：第 4 天 = 1000 × 1 / (1000/950) = 9.50 元，即 10.00 − 0.5
    assert close[3] * g[3] / g[4] / 100.0 == pytest.approx(9.50)
    assert close[4] * g[4] / g[4] / 100.0 == pytest.approx(9.60)


def test_compute_g_multiple_codes_and_gbase_forms():
    codes = np.array([1, 1, 1, 600000, 600000, 600000])
    close = np.array([500, 500, 490, 1000, 1000, 510])
    preclose = np.array([500, 500, 500, 1000, 1000, 500])

    by_dict = dm.compute_g(codes, close, preclose, {1: 2.5, 600000: 1.0})
    by_series = dm.compute_g(codes, close, preclose, pd.Series({1: 2.5, 600000: 1.0}))
    by_frame = dm.compute_g(codes, close, preclose, pd.DataFrame({"code": [1, 600000], "g_base": [2.5, 1.0]}))
    by_array = dm.compute_g(codes, close, preclose, np.array([2.5, 2.5, 2.5, 1.0, 1.0, 1.0]))

    assert by_dict.tolist() == [2.5, 2.5, 2.5, 1.0, 1.0, 2.0]
    assert by_series.tolist() == by_dict.tolist()
    assert by_frame.tolist() == by_dict.tolist()
    assert by_array.tolist() == by_dict.tolist()


def test_compute_g_handles_missing_preclose_and_rejects_bad_input():
    codes = np.array([600000, 600000, 600000])
    close = np.array([1000, 1010, 1020])
    preclose = np.array([1000, 0, 1010])  # 第 2 行 preclose 缺失 → 不做调整

    g = dm.compute_g(codes, close, preclose, 1.0)

    assert g.tolist() == [1.0, 1.0, 1.0]
    assert dm.compute_g([], [], [], 1.0).size == 0
    with pytest.raises(ValueError):
        dm.compute_g(np.array([600000, 1]), np.array([1, 1]), np.array([1, 1]), 1.0)  # 未按 code 升序
    with pytest.raises(ValueError):
        dm.compute_g([600000], [1, 2], [1], 1.0)


def test_find_g_anomalies_flags_bad_ratios_only():
    codes = np.array([1, 1, 600000, 600000, 600000])
    close = np.array([1000, 1000, 1000, 1000, 1000])
    preclose = np.array([1000, 5, 1000, 1050, 1000])  # 第 2 行 r=200（>11）；第 4 行 r=0.952（<0.999）

    bad = dm.find_g_anomalies(codes, close, preclose)

    assert len(bad) == 2
    assert bad[0][0] == 1 and bad[0][1] == pytest.approx(200.0)
    assert bad[1][0] == 600000 and bad[1][1] == pytest.approx(1000.0 / 1050.0)



# ---------------------------------------------------------------------------
# load_panel：复权、停牌与字段
# ---------------------------------------------------------------------------


def test_load_panel_share_split_post_adjusted_continuous_and_dtypes(temp_paths):
    dates = synth_dates(8)
    rows = []
    # 600000：第 5 天（下标 4）10 转 10，preclose = 10.00 / 2 = 5.00
    plan = [
        (10.00, 10.00, 10.00, 10.00, 10.00),
        (10.00, 10.00, 10.00, 10.00, 10.00),
        (10.00, 10.00, 10.00, 10.00, 10.00),
        (10.00, 10.00, 10.00, 10.00, 10.00),
        (5.00, 5.15, 4.98, 5.10, 5.00),
        (5.10, 5.25, 5.05, 5.20, 5.10),
        (5.20, 5.22, 5.10, 5.18, 5.20),
        (5.18, 5.30, 5.15, 5.25, 5.18),
    ]
    for day, (o, h, l, c, pre) in zip(dates, plan):
        rows.append({"code": 600000, "date": int(day), "open": o, "high": h, "low": l, "close": c, "preclose": pre})
    rows += [{"code": 600001, "date": int(d), "close": 10.0, "preclose": 10.0} for d in dates]
    write_market(rows)
    write_calendar(synth_dates(11))  # 日历比数据多 3 天：不应出现在面板里
    write_meta([{"code": 600000, "ipo_date": int(dates[0])}, {"code": 600001, "ipo_date": int(dates[0])}])

    panel = dm.load_panel()

    assert panel.dates.tolist() == dates.tolist()
    assert panel.codes.tolist() == [600000, 600001]
    assert panel.g[:, 0].tolist() == [1.0, 1.0, 1.0, 1.0, 2.0, 2.0, 2.0, 2.0]
    assert panel.g[:, 1].tolist() == [1.0] * 8
    # 后复权价连续：除权日 5.10 × 2 = 10.20，相对前一日 10.00 上涨 2%
    assert panel.close[:, 0] == pytest.approx([10.0, 10.0, 10.0, 10.0, 10.2, 10.4, 10.36, 10.5], rel=1e-6)
    assert panel.open[4, 0] == pytest.approx(10.0, rel=1e-6)
    assert panel.high[4, 0] == pytest.approx(10.30, rel=1e-6)
    assert panel.low[4, 0] == pytest.approx(9.96, rel=1e-6)
    # 复权成交量 V^h = volume / G
    assert panel.volume[3, 0] == pytest.approx(1e6, rel=1e-6)
    assert panel.volume[4, 0] == pytest.approx(5e5, rel=1e-6)
    # 不复权整数分与方法位标志
    assert panel.close_raw[:, 0].tolist() == [1000, 1000, 1000, 1000, 510, 520, 518, 525]
    assert panel.preclose_raw[:, 0].tolist() == [1000, 1000, 1000, 1000, 500, 510, 520, 518]
    assert panel.lim[:, 0].tolist() == [0] * 8
    assert panel.traded.all() and not panel.is_st.any()
    # dtype（§3.7）
    assert panel.dates.dtype == np.int32 and panel.codes.dtype == np.int32
    for name in ("open", "high", "low", "close", "volume", "amount"):
        assert getattr(panel, name).dtype == np.float32
    assert panel.g.dtype == np.float64
    assert panel.close_raw.dtype == np.int32 and panel.preclose_raw.dtype == np.int32
    assert panel.lim.dtype == np.uint8 and panel.traded.dtype == bool and panel.is_st.dtype == bool
    assert panel.listed_days.dtype == np.int16


def test_load_panel_cash_dividend_forward_adjusted_price_matches_manual(temp_paths):
    dates = synth_dates(6)
    plan = [
        (10.00, 10.00),
        (10.00, 10.00),
        (10.00, 10.00),
        (10.00, 10.00),
        (9.60, 9.50),  # 第 5 天每股派现 0.5 元 → 交易所前收盘 9.50
        (9.70, 9.60),
    ]
    rows = [
        {"code": 600000, "date": int(d), "close": c, "preclose": pre} for d, (c, pre) in zip(dates, plan)
    ]
    write_market(rows)
    write_calendar(dates)

    panel = dm.load_panel()

    g5 = 1000.0 / 950.0
    assert panel.g[4, 0] == g5
    # 以第 5 天为 t 的前复权价：第 4 天 = 10.00 − 0.5 = 9.50；第 5 天 = 9.60（不复权）
    assert panel.close[3, 0] / panel.g[4, 0] == pytest.approx(9.50, rel=1e-6)
    assert panel.close[4, 0] / panel.g[4, 0] == pytest.approx(9.60, rel=1e-6)
    # 后复权价：第 5 天 = 9.60 × (1000/950)
    assert panel.close[4, 0] == pytest.approx(9.60 * g5, rel=1e-6)


def test_load_panel_suspension_fills_price_and_keeps_g(temp_paths):
    dates = synth_dates(6)
    rows = [
        {"code": 600000, "date": int(dates[0]), "close": 10.00, "preclose": 10.00},
        {"code": 600000, "date": int(dates[1]), "close": 10.50, "preclose": 10.00, "is_st": 1},
        # 第 3–5 天停牌（不写入 daily）
        {"code": 600000, "date": int(dates[5]), "close": 11.00, "preclose": 10.50},
    ]
    write_market(rows)
    write_calendar(dates)

    panel = dm.load_panel()

    assert panel.dates.tolist() == dates.tolist()
    assert panel.traded[:, 0].tolist() == [True, True, False, False, False, True]
    assert panel.close[:, 0] == pytest.approx([10.0, 10.5, 10.5, 10.5, 10.5, 11.0], rel=1e-6)
    assert panel.open[:, 0] == pytest.approx([10.0, 10.5, 10.5, 10.5, 10.5, 11.0], rel=1e-6)
    assert panel.volume[:, 0].tolist() == pytest.approx([1e6, 1e6, 0.0, 0.0, 0.0, 1e6])
    assert panel.amount[2:5, 0].tolist() == [0.0, 0.0, 0.0]
    # 停牌期间 G 不变、标志位沿用前值、lim 为 0
    assert panel.g[:, 0].tolist() == [1.0] * 6
    assert panel.is_st[:, 0].tolist() == [False, True, True, True, True, False]
    assert panel.close_raw[:, 0].tolist() == [1000, 1050, 1050, 1050, 1050, 1100]


# ---------------------------------------------------------------------------
# 锚点一致、删除过期数据与 lim 标志
# ---------------------------------------------------------------------------

PANEL_FIELDS = (
    "g",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "close_raw",
    "preclose_raw",
    "lim",
    "traded",
    "is_st",
    "listed_days",
)


def synthetic_market(n_days: int, codes: list[int], seed: int = 11):
    """随机游走行情：codes[1] 在第 150 天 10 转 10，codes[0] 在第 100–102 天停牌。"""
    dates = synth_dates(n_days)
    rng = np.random.default_rng(seed)
    rows: list[dict] = []
    for j, code in enumerate(codes):
        last = 10.0 + j
        for i in range(n_days):
            if j == 0 and i in (100, 101, 102):
                continue
            pre = round(last / 2.0, 2) if (j == 1 and i == 150) else last
            close = max(round(pre * float(1.0 + rng.normal(0.0, 0.012)), 2), 1.0)
            rows.append(
                {
                    "code": code,
                    "date": int(dates[i]),
                    "open": pre,
                    "high": round(max(pre, close) * 1.012, 2),
                    "low": round(min(pre, close) * 0.988, 2),
                    "close": close,
                    "preclose": pre,
                    "volume": 1_000_000.0,
                    "amount": 1_000_000.0 * close,
                    "is_st": 0,
                }
            )
            last = close
    return dates, rows


def _prepare_market(n_days: int, codes: list[int]) -> np.ndarray:
    dates, rows = synthetic_market(n_days, codes)
    write_market(rows)
    write_calendar(synth_dates(n_days + 5))
    write_meta([{"code": code, "ipo_date": int(dates[0])} for code in codes])
    return dates


def test_load_panel_anchor_consistency_bitwise(temp_paths):
    dates = _prepare_market(430, [600000, 600001, 600002])

    full = dm.load_panel()
    sub = dm.load_panel(n_bars=400)
    mid = dm.load_panel(n_bars=400, end_date=int(full.dates[-10]))

    assert sub.dates.tolist() == full.dates[-400:].tolist()
    assert np.array_equal(sub.codes, full.codes)
    for name in PANEL_FIELDS:
        assert np.array_equal(getattr(sub, name), getattr(full, name)[-400:]), f"400 根面板 {name} 不逐位相等"
    # end_date 截断：最后 400 天（截至 dates[-10]）与完整面板对应区间逐位相等
    cut = dates[-409:-9]
    assert mid.dates.tolist() == cut.tolist()
    for name in PANEL_FIELDS:
        assert np.array_equal(getattr(mid, name), getattr(full, name)[-409:-9]), f"end_date 面板 {name} 不逐位相等"
    # 除权确实生效（G 在除权日之后大于 1）
    assert full.g[-1, 1] == pytest.approx(2.0)


def test_prune_with_gbase_keeps_g_bitwise(temp_paths):
    dates = _prepare_market(300, [600000, 600001, 600002])
    before = dm.load_panel()
    cut = 200  # 在 600001 的 10 转 10（第 150 天）之后

    table = dm.prune(dm.read_daily(), int(dates[cut]))
    dm.write_daily(table)
    dm.write_gbase(pd.DataFrame({"code": before.codes, "g_base": before.g[cut]}))
    after = dm.load_panel()

    assert after.dates.tolist() == dates[cut:].tolist()
    assert np.array_equal(after.codes, before.codes)
    assert np.array_equal(after.g, before.g[cut:])  # 剩余行的 G 逐位相等
    for name in ("open", "high", "low", "close", "close_raw", "volume"):
        assert np.array_equal(getattr(after, name), getattr(before, name)[cut:]), f"删除后 {name} 不逐位相等"
    # 若没有更新 g_base（归 1），剩余行的 G 会从 1 重新开始 → 说明 g_base 是必需的
    dm.write_gbase(pd.DataFrame({"code": before.codes, "g_base": np.ones(before.codes.size)}))
    naively = dm.load_panel()
    assert naively.g[0, 1] == 1.0 and before.g[cut, 1] != 1.0


def _manual_lim(open_c: int, high_c: int, low_c: int, close_c: int, pre_c: int) -> int:
    """按 §4.1 用整数分手工判断 lim 的 5 个标志位。"""
    up = ve.limit_up_cents(pre_c)
    down = ve.limit_down_cents(pre_c)
    bits = 0
    if high_c == up and low_c == up and close_c == up:
        bits |= 0b00001
    if high_c == down and low_c == down and close_c == down:
        bits |= 0b00010
    if close_c == up:
        bits |= 0b00100
    if close_c == down:
        bits |= 0b01000
    if high_c >= up:
        bits |= 0b10000
    return bits


def test_load_panel_lim_bits_match_manual_cents(temp_paths):
    date = int(synth_dates(1)[0])
    # (code, open, high, low, close, preclose)，preclose = 10.00 → 涨停 11.00、跌停 9.00
    cases = [
        (600000, 11.00, 11.00, 11.00, 11.00, 10.00),  # 一字涨停
        (600001, 10.50, 11.00, 10.40, 11.00, 10.00),  # 收盘涨停
        (600002, 10.20, 11.00, 10.10, 10.80, 10.00),  # 最高触及涨停
        (600003, 9.00, 9.00, 9.00, 9.00, 10.00),  # 一字跌停
        (600004, 10.50, 10.60, 9.00, 9.00, 10.00),  # 收盘跌停
        (600005, 10.00, 10.30, 9.90, 10.20, 10.00),  # 普通交易日
    ]
    rows = [
        {
            "code": code,
            "date": date,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "preclose": pre,
        }
        for code, o, h, l, c, pre in cases
    ]
    write_market(rows)
    write_calendar([date])

    panel = dm.load_panel()

    expected = [
        _manual_lim(round(o * 100), round(h * 100), round(l * 100), round(c * 100), round(pre * 100))
        for _, o, h, l, c, pre in cases
    ]
    assert panel.lim[0].tolist() == expected
    assert panel.lim[0].tolist() == expected
    assert panel.lim[0].tolist() == [21, 20, 16, 10, 8, 0]


# ---------------------------------------------------------------------------
# 异常比例、listed_days 与错误分支
# ---------------------------------------------------------------------------


def test_load_panel_logs_ratio_anomalies(temp_paths, caplog):
    dates = synth_dates(4)
    rows = [
        {"code": 600000, "date": int(dates[0]), "close": 10.00, "preclose": 10.00},
        # r = 10.00 / 10.50 = 0.952 < 0.999（参考价高于前收盘）
        {"code": 600000, "date": int(dates[1]), "close": 10.60, "preclose": 10.50},
        {"code": 600001, "date": int(dates[0]), "close": 10.00, "preclose": 10.00},
        # r = 10.00 / 0.05 = 200 > 11
        {"code": 600001, "date": int(dates[1]), "close": 10.00, "preclose": 0.05},
    ]
    write_market(rows)
    write_calendar(dates)

    with caplog.at_level(logging.WARNING, logger="data_manager"):
        dm.load_panel()

    assert "复权比例异常" in caplog.text
    assert "600000" in caplog.text and "600001" in caplog.text


def test_load_panel_listed_days_from_ipo_date_and_calendar(temp_paths):
    calendar_days = synth_dates(300)
    trading = calendar_days[100:]  # 行情从日历的第 101 个交易日开始
    rows = []
    for code in (600000, 600001):
        rows += [{"code": code, "date": int(d), "close": 10.0, "preclose": 10.0} for d in trading]
    write_market(rows)
    write_calendar(calendar_days)
    # 600000 在日历第 51 个交易日上市 → 面板首日已上市 100 − 50 + 1 = 51 天；600001 从第 1 天起上市
    write_meta(
        [
            {"code": 600000, "ipo_date": int(calendar_days[50])},
            {"code": 600001, "ipo_date": int(calendar_days[0])},
        ]
    )

    panel = dm.load_panel()

    assert panel.listed_days.shape == (200, 2)
    assert panel.listed_days[0].tolist() == [51, 101]
    assert panel.listed_days[-1].tolist() == [250, 300]


def test_load_panel_listed_days_falls_back_when_meta_missing(temp_paths):
    dates = synth_dates(200)
    rows = [{"code": 600000, "date": int(d), "close": 10.0, "preclose": 10.0} for d in dates]
    write_market(rows)
    write_calendar(dates)  # 没有 meta.parquet

    panel = dm.load_panel()

    # 没有 ipo_date 时保守地以库中第一根 K 线为上市日
    assert panel.listed_days[0, 0] == 1
    assert panel.listed_days[-1, 0] == 200


def test_load_panel_without_calendar_uses_data_dates(temp_paths, caplog):
    dates = synth_dates(5)
    rows = [{"code": 600000, "date": int(d), "close": 10.0, "preclose": 10.0} for d in dates]
    write_market(rows)  # 不写 calendar.parquet

    with caplog.at_level(logging.WARNING, logger="data_manager"):
        panel = dm.load_panel()

    assert panel.dates.tolist() == dates.tolist()
    assert "没有交易日历缓存" in caplog.text


def test_load_panel_streaming_matches_compute_g_across_batches(temp_paths, monkeypatch):
    """流式读取（小块、股票跨越批次边界）的结果与默认批大小逐位一致，G 与 compute_g 逐位一致（T04-1）。"""
    _prepare_market(120, [600000, 600001, 600002])
    normal = dm.load_panel()

    table = dm.read_daily()
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    close = table.column("close").to_numpy(zero_copy_only=False)
    pre = table.column("preclose").to_numpy(zero_copy_only=False)
    g_expected = dm.compute_g(codes, close, pre, dm.read_gbase())

    monkeypatch.setattr(dm, "_SCAN_BATCH_ROWS", 7)  # 强制同一只股票被切到多个批次里
    streamed = dm.load_panel()

    assert np.array_equal(streamed.dates, normal.dates)
    assert np.array_equal(streamed.codes, normal.codes)
    for name in PANEL_FIELDS:
        assert np.array_equal(getattr(streamed, name), getattr(normal, name)), f"流式 {name} 与默认批大小不逐位相等"
    ti = np.searchsorted(normal.dates, dates)
    cj = np.searchsorted(normal.codes, codes)
    assert normal.traded[ti, cj].all()
    assert np.array_equal(normal.g[ti, cj], g_expected)
    expected_close = (close.astype(np.float64) * g_expected / 100.0).astype(np.float32)
    assert np.array_equal(normal.close[ti, cj], expected_close)


def test_load_panel_error_branches(temp_paths):
    with pytest.raises(dm.DataSourceError):  # daily.parquet 不存在
        dm.load_panel()

    dates = synth_dates(5)
    write_market([{"code": 600000, "date": int(d), "close": 10.0, "preclose": 10.0} for d in dates])
    write_calendar(dates)

    with pytest.raises(ValueError):
        dm.load_panel(n_bars=0)
    with pytest.raises(dm.DataSourceError):
        dm.load_panel(end_date=int(dates[0]) - 10)  # end_date 早于库中最早日期

    row = {"code": 600000, "date": int(dates[0]), "close": 10.0, "preclose": 10.0}
    dm.write_daily(dm.normalize_bars(bars([row]).iloc[0:0]))
    with pytest.raises(dm.DataSourceError):
        dm.load_panel()

