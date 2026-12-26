"""服务器上的引擎检查（T09 / T10 / T11 / T13 / T16）。

用法：``.venv/bin/python reports/test/scripts/s_engine.py <task>``（每个 task 在独立进程里跑，便于量内存）。
输出：一行 ``JSON_RESULT {...}``。只读：不写 data/。
"""
from __future__ import annotations

import json
import math
import resource
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import vcp_engine as ve  # noqa: E402


def rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def rnd(seed: int) -> np.random.Generator:
    return np.random.default_rng(seed)


PANEL_FIELDS = (
    "open", "high", "low", "close", "volume", "amount", "g", "close_raw", "preclose_raw", "lim", "traded",
    "is_st", "listed_days",
)


def prefix(panel, t: int):
    """截断到前 t+1 行的面板视图（R6 用）。"""
    fields = {name: np.asarray(getattr(panel, name))[: t + 1] for name in PANEL_FIELDS}
    return SimpleNamespace(dates=np.asarray(panel.dates)[: t + 1], codes=np.asarray(panel.codes), **fields)


def poisoned(panel, t: int, seed: int = 7):
    """把 t 之后的数据替换为随机值（只在内存中，R9 投毒用）。"""
    gen = rnd(seed)
    fields = {}
    for name in PANEL_FIELDS:
        arr = np.array(getattr(panel, name), copy=True)
        tail = arr[t + 1 :]
        if tail.size:
            if arr.dtype == bool:
                arr[t + 1 :] = gen.integers(0, 2, size=tail.shape).astype(bool)
            elif np.issubdtype(arr.dtype, np.integer):
                arr[t + 1 :] = gen.integers(1, 5000, size=tail.shape).astype(arr.dtype)
            else:
                arr[t + 1 :] = (gen.random(tail.shape) * 50.0 + 1.0).astype(arr.dtype)
        fields[name] = arr
    return SimpleNamespace(dates=np.asarray(panel.dates).copy(), codes=np.asarray(panel.codes).copy(), **fields)


# ---------------------------------------------------------------------------
# T11-2：条件单参数检查
# ---------------------------------------------------------------------------

_PLAN_TOL = 1e-6


def check_plan(plan, close_raw_cents: int, date: int, capital: float, mult: float, rp, bp) -> list[str]:
    """检查一个 OrderPlan 是否满足 §4.5 的全部约束；返回违反项（空列表 = 通过）。"""
    bad: list[str] = []
    prices = {"trigger": plan.trigger, "buy_limit": plan.buy_limit, "stop": plan.stop, "limit_up_next": plan.limit_up_next}
    for name, value in prices.items():
        if abs(float(value) * 100.0 - round(float(value) * 100.0)) > 1e-6:
            bad.append(f"{name}={value} 不是 0.01 元的整数倍")
    up_c = ve.limit_up_cents(int(close_raw_cents), int(rp.LIMIT_PCT))
    down_c = ve.limit_down_cents(int(close_raw_cents), int(rp.LIMIT_PCT))
    t_c = int(round(plan.trigger * 100))
    b_c = int(round(plan.buy_limit * 100))
    s_c = int(round(plan.stop * 100))
    if abs(int(round(plan.limit_up_next * 100)) - up_c) > 1:
        bad.append(f"limit_up_next={plan.limit_up_next} 与涨停价 {up_c / 100} 不一致")
    if not (s_c < t_c <= b_c <= up_c):
        bad.append(f"价格顺序不满足 stop<trigger<=buy_limit<=limit_up：{s_c}/{t_c}/{b_c}/{up_c}")
    if s_c <= down_c:
        bad.append(f"stop={s_c} 不高于跌停价 {down_c}")
    if int(plan.ref_shares) % 100 != 0:
        bad.append(f"ref_shares={plan.ref_shares} 不是 100 的倍数")
    if not (rp.MIN_STOP_PCT - _PLAN_TOL <= plan.stop_pct <= rp.MAX_STOP_PCT + _PLAN_TOL):
        bad.append(f"stop_pct={plan.stop_pct:.4f} 不在 [{rp.MIN_STOP_PCT}, {rp.MAX_STOP_PCT}]")
    if abs(plan.stop_pct - (plan.buy_limit - plan.stop) / plan.buy_limit) > 1e-9:
        bad.append("stop_pct 与 (buy_limit-stop)/buy_limit 不一致")
    budget = float(capital) * float(rp.RISK_PCT) * float(mult)
    shares = int(plan.ref_shares)
    if shares > 0:
        if plan.ref_loss > budget + 1e-6:
            bad.append(f"ref_loss={plan.ref_loss:.2f} 超过预算 {budget:.2f}")
        expected_loss = shares * (plan.buy_limit - plan.stop) + ve.roundtrip_cost(
            plan.buy_limit, plan.stop, shares, int(date), bp
        )
        if abs(plan.ref_loss - expected_loss) > 0.005:
            bad.append(f"ref_loss={plan.ref_loss:.4f} 与 roundtrip_cost 计算值 {expected_loss:.4f} 不一致")
    else:
        cap = float(capital) * float(rp.ONE_LOT_RISK_CAP) * float(mult)
        if plan.one_lot_risk > cap + 1e-6:
            bad.append(f"0 股但 one_lot_risk={plan.one_lot_risk:.2f} 超过 1 手兜底上限 {cap:.2f}")
    lot_qty = 100 if shares <= 0 else shares
    fee = ve.roundtrip_cost(plan.buy_limit, plan.buy_limit, lot_qty, int(date), bp)
    if abs(plan.est_roundtrip_fee - fee) > 0.005:
        bad.append(f"est_roundtrip_fee={plan.est_roundtrip_fee:.4f} 与 roundtrip_cost={fee:.4f} 不一致")
    if abs(plan.fee_pct - fee / (plan.buy_limit * lot_qty)) > 1e-9:
        bad.append("fee_pct 与 est_roundtrip_fee 占买入金额的比例不一致")
    if abs(plan.one_lot_cost - 100.0 * plan.buy_limit) > 1e-6:
        bad.append("one_lot_cost 与 1 手买入金额不一致")
    one_lot_risk = 100 * (plan.buy_limit - plan.stop) + ve.roundtrip_cost(plan.buy_limit, plan.stop, 100, int(date), bp)
    if abs(plan.one_lot_risk - one_lot_risk) > 0.005:
        bad.append("one_lot_risk 与 1 手止损亏损（含费）不一致")
    return bad


# ---------------------------------------------------------------------------
# T09：特征计算性能、截断不变性、投毒
# ---------------------------------------------------------------------------

_FEATURE_FIELDS = (
    "ma50", "ma200", "atr_ratio", "atr20_pct", "atr50_pct", "rs_pct", "vol_ratio", "eligible", "traded_60",
    "clean", "ma_trend", "range_52w", "liquid",
)


def _row_equal(a, b, row: int, name: str) -> bool:
    return bool(np.array_equal(np.asarray(getattr(a, name))[row], np.asarray(getattr(b, name))[row], equal_nan=True))


def t09() -> dict:
    sp = config.STRATEGY
    out: dict = {}
    panel = dm.load_panel()
    base = rss_mb()
    t0 = time.perf_counter()
    feats = ve.compute_features(panel, sp)
    out["full"] = {
        "seconds": round(time.perf_counter() - t0, 2), "peak_mb": rss_mb(),
        "delta_mb": round(rss_mb() - base, 1), "shape": [int(panel.dates.size), int(panel.codes.size)],
    }
    del feats, panel
    panel = dm.load_panel(n_bars=int(sp.LIVE_LOAD_BARS))
    base = rss_mb()
    t0 = time.perf_counter()
    feats = ve.compute_features(panel, sp)
    out["n400"] = {
        "seconds": round(time.perf_counter() - t0, 2), "peak_mb": rss_mb(),
        "delta_mb": round(rss_mb() - base, 1), "shape": [int(panel.dates.size), int(panel.codes.size)],
    }
    mask = ve.prefilter(feats, panel, sp)
    # T09-2 截断不变性：随机 20 个交易日，截断面板与完整面板在当天的全部特征和 prefilter 完全相等
    ts = sorted(int(x) for x in rnd(20261225).integers(260, panel.dates.size, size=20))
    bad_rows = []
    for t in ts:
        sub = prefix(panel, t)
        sub_feats = ve.compute_features(sub, sp)
        sub_mask = ve.prefilter(sub_feats, sub, sp)
        bad = [name for name in _FEATURE_FIELDS if not _row_equal(feats, sub_feats, t, name)]
        if not np.array_equal(mask[t], sub_mask[t]):
            bad.append("prefilter")
        if bad:
            bad_rows.append({"t": t, "fields": bad})
    out["t09_2"] = {"checked_days": len(ts), "mismatches": bad_rows, "ok": not bad_rows}
    # T09-3 投毒：D 之后替换为随机值，D 及之前的特征与 prefilter 完全相等
    D = 350
    pois = poisoned(panel, D)
    p_feats = ve.compute_features(pois, sp)
    p_mask = ve.prefilter(p_feats, pois, sp)
    bad_prefix = []
    for name in _FEATURE_FIELDS:
        left = np.asarray(getattr(feats, name))[: D + 1]
        right = np.asarray(getattr(p_feats, name))[: D + 1]
        if not np.array_equal(left, right, equal_nan=True):
            bad_prefix.append(name)
    out["t09_3"] = {
        "d_index": D, "d_date": int(panel.dates[D]), "mismatched_fields": bad_prefix,
        "prefilter_equal": bool(np.array_equal(mask[: D + 1], p_mask[: D + 1])), "ok": not bad_prefix,
    }
    out["rss_mb"] = rss_mb()
    return out



# ---------------------------------------------------------------------------
# T10：真实数据上的 VCP 识别与内在一致性
# ---------------------------------------------------------------------------


def _indep_zigzag(h: np.ndarray, l: np.ndarray, delta: float):
    """§4.4 伪代码的独立实现（不复用 vcp_engine.zigzag）。"""
    pivots = []
    direction = 0
    hi = lo = 0
    for i in range(1, h.size):
        if direction == 0:
            if h[i] > h[hi]:
                hi = i
            if l[i] < l[lo]:
                lo = i
            if h[hi] >= l[lo] * (1.0 + delta) and lo < hi:
                pivots.append(("L", lo, float(l[lo])))
                direction = 1
            elif l[lo] <= h[hi] * (1.0 - delta) and hi < lo:
                pivots.append(("H", hi, float(h[hi])))
                direction = -1
        elif direction == 1:
            if h[i] > h[hi]:
                hi = i
            elif l[i] <= h[hi] * (1.0 - delta):
                pivots.append(("H", hi, float(h[hi])))
                direction = -1
                lo = i
        else:
            if l[i] < l[lo]:
                lo = i
            elif h[i] >= l[lo] * (1.0 + delta):
                pivots.append(("L", lo, float(l[lo])))
                direction = 1
                hi = i
    return pivots


def check_pattern(h, l, c, v, atr: float, pat, sp) -> list[str]:
    """用独立代码检查 §4.4 第 5 步的 a–i 条件；返回违反项。"""
    bad: list[str] = []
    n = c.size
    if not all(np.isfinite(x).all() for x in (h, l, c, v)):
        return ["i：窗口内有 NaN"]
    delta = float(np.clip(1.5 * float(atr), sp.ZZ_MIN, sp.ZZ_MAX))
    if abs(delta - float(pat.delta)) > 1e-12:
        bad.append(f"δ 不一致：{pat.delta} vs {delta}")
    pivots = _indep_zigzag(h, l, delta)
    highs = [p for p in pivots if p[0] == "H" and n - sp.BASE_MAX <= p[1] <= n - sp.BASE_MIN]
    if not highs:
        return bad + ["基底窗口内没有已确认的高点"]
    p1 = max(highs, key=lambda item: (item[2], -item[1]))
    if p1[1] + 1 < n and float(h[p1[1] + 1 :].max()) > p1[2]:
        bad.append("P1 之后价格创新高（不是基底）")
    idx = list(pat.pivots_idx)
    depths = [float(x) for x in pat.depths]
    k = int(pat.n_contractions)
    if k != len(depths) or len(idx) != 2 * k:
        return bad + [f"收缩次数与下标/深度数量不一致：{k}/{len(depths)}/{len(idx)}"]
    if not (2 <= k <= 4):
        bad.append(f"a：收缩次数 {k} 不在 2–4")
    if not (0.10 <= depths[0] <= 0.35):
        bad.append(f"b：d1={depths[0]:.4f}")
    for i in range(k - 1):
        if depths[i + 1] > 0.85 * depths[i] + 1e-12:
            bad.append(f"c：d{i + 2} > 0.85·d{i + 1}")
    if depths[-1] > 0.5 * depths[0] + 1e-12:
        bad.append("c：d_last > 0.5·d1")
    if not (0.02 - 1e-12 <= depths[-1] <= 0.08 + 1e-12):
        bad.append(f"d：d_last={depths[-1]:.4f}")
    for i in range(k):
        hi_i, lo_i = idx[2 * i], idx[2 * i + 1]
        depth = 1.0 - float(l[lo_i]) / float(h[hi_i])
        if abs(depth - depths[i]) > 1e-9:
            bad.append(f"深度与拐点不一致：{depth:.6f} vs {depths[i]:.6f}")
        if i > 0 and float(l[lo_i]) < float(l[idx[2 * (i - 1) + 1]]) * (1.0 - 0.02) - 1e-12:
            bad.append(f"e：第 {i + 1} 个低点低于前低 2% 以上")
    if abs(float(pat.pivot) - float(h[idx[-2]])) > 1e-9:
        bad.append("f：pivot 不等于最后一次收缩起点的高点")
    if float(pat.pivot) < 0.85 * p1[2] - 1e-12:
        bad.append(f"f：pivot={pat.pivot:.4f} < 0.85·P1={0.85 * p1[2]:.4f}")
    last_low_idx = idx[-1]
    if last_low_idx + 1 < n and float(h[last_low_idx + 1 :].max()) > float(pat.pivot) + 1e-12:
        bad.append("g：最后收缩低点之后价格突破枢轴")
    if float(c[-1]) > float(pat.pivot) + 1e-12:
        bad.append("g：收盘价高于枢轴")
    if (float(pat.pivot) - float(c[-1])) / float(pat.pivot) > 0.06 + 1e-9:
        bad.append("g：收盘价距枢轴超过 6%")
    if abs(float(pat.last_low) - float(l[last_low_idx])) > 1e-9:
        bad.append("last_low 与拐点不一致")
    first_vol = float(v[idx[0] : idx[1] + 1].mean())
    last_vol = float(v[idx[-2] : idx[-1] + 1].mean())
    if not (last_vol < first_vol):
        bad.append(f"h：最后收缩的量能 {last_vol:.1f} 不小于第一次 {first_vol:.1f}")
    return bad


def t10() -> dict:
    sp = config.STRATEGY
    panel = dm.load_panel(n_bars=int(sp.LIVE_LOAD_BARS))
    feats = ve.compute_features(panel, sp)
    mask = ve.prefilter(feats, panel, sp)
    T = int(panel.dates.size)
    W = int(sp.VCP_WINDOW)
    calls = patterns = 0
    times: list[float] = []
    per_day = []
    bad_patterns: list[dict] = []
    for t in range(max(T - 60, W - 1), T):
        js = np.flatnonzero(mask[t])
        day_patterns = 0
        for j in js:
            jj = int(j)
            h = np.asarray(panel.high[t - W + 1 : t + 1, jj], dtype=np.float64)
            l = np.asarray(panel.low[t - W + 1 : t + 1, jj], dtype=np.float64)
            c = np.asarray(panel.close[t - W + 1 : t + 1, jj], dtype=np.float64)
            v = np.asarray(panel.volume[t - W + 1 : t + 1, jj], dtype=np.float64)
            atr = float(feats.atr50_pct[t, jj])
            t0 = time.perf_counter()
            pat = ve.detect_vcp(h, l, c, v, atr, sp)
            times.append(time.perf_counter() - t0)
            calls += 1
            if pat is not None:
                patterns += 1
                day_patterns += 1
                bad = check_pattern(h, l, c, v, atr, pat, sp)
                if bad:
                    bad_patterns.append({"date": int(panel.dates[t]), "code": int(panel.codes[jj]), "bad": bad})
        per_day.append({"date": int(panel.dates[t]), "calls": int(js.size), "patterns": int(day_patterns)})
    arr = np.asarray(times)
    return {
        "days": len(per_day), "calls": calls, "patterns": patterns,
        "avg_ms": round(float(arr.mean()) * 1000, 4), "p95_ms": round(float(np.percentile(arr, 95)) * 1000, 4),
        "max_ms": round(float(arr.max()) * 1000, 4),
        "consistency": {"checked": patterns, "violations": bad_patterns[:20], "n_violations": len(bad_patterns)},
        "per_day": per_day, "rss_mb": rss_mb(),
    }



# ---------------------------------------------------------------------------
# T11：实盘扫描 + 条件单参数检查
# ---------------------------------------------------------------------------


def _names() -> dict[int, str]:
    meta = dm._load_meta()
    if meta is None or len(meta) == 0:
        return {}
    return {int(c): str(n) for c, n in zip(meta["code"], meta["name"])}


def t11() -> dict:
    panel = dm.load_panel(n_bars=int(config.STRATEGY.LIVE_LOAD_BARS))
    t_idx = int(panel.dates.size) - 1
    date = int(panel.dates[t_idx])
    t0 = time.perf_counter()
    res = ve.scan(panel, t_idx, config.STRATEGY, config.RISK, float(config.CAPITAL), _names())
    seconds = time.perf_counter() - t0
    f = res.funnel
    monotonic = f["eligible"] >= f["trend"] >= f["prefilter"] >= f["vcp"] >= f["order"]
    bad = []
    for cand in res.candidates:
        j = int(np.searchsorted(panel.codes, cand.code))
        problems = check_plan(
            cand.plan, int(panel.close_raw[t_idx, j]), date, float(config.CAPITAL), float(res.regime.mult),
            config.RISK, config.BACKTEST,
        )
        if problems:
            bad.append({"code": int(cand.code), "problems": problems})
    return {
        "date": date, "seconds": round(seconds, 2), "funnel": f, "funnel_monotonic": monotonic,
        "regime": {"level": res.regime.level, "mult": res.regime.mult, "reasons": res.regime.reasons},
        "n_candidates": len(res.candidates), "n_rejects": len(res.rejects), "compact": len(res.compact_list),
        "candidates": [
            {
                "code": int(c.code), "name": c.name, "score": round(float(c.score), 4), "rs_pct": round(float(c.rs_pct), 2),
                "trigger": c.plan.trigger, "buy_limit": c.plan.buy_limit, "stop": c.plan.stop,
                "stop_pct": round(float(c.plan.stop_pct), 4), "ref_shares": int(c.plan.ref_shares),
                "ref_loss": round(float(c.plan.ref_loss), 2), "one_lot_risk": round(float(c.plan.one_lot_risk), 2),
                "limit_up_next": c.plan.limit_up_next, "fee": round(float(c.plan.est_roundtrip_fee), 2),
            }
            for c in res.candidates
        ],
        "plan_violations": bad, "rss_mb": rss_mb(),
    }



# ---------------------------------------------------------------------------
# T13：闸门投毒与实盘耗时
# ---------------------------------------------------------------------------


def t13_live() -> dict:
    sp, rp, bp = config.STRATEGY, config.RISK, config.BACKTEST
    out: dict = {}
    panel = dm.load_panel(n_bars=int(sp.LIVE_LOAD_BARS))
    feats = ve.compute_features(panel, sp)
    t_idx = int(panel.dates.size) - 1
    t0 = time.perf_counter()
    state = ve.market_regime(panel, feats, sp, rp, bp, t_idx, t_idx)[0]
    out["t13_4"] = {
        "seconds": round(time.perf_counter() - t0, 3), "level": state.level, "mult": state.mult,
        "reasons": state.reasons,
        "metrics": {k: (float(v) if isinstance(v, (int, float, np.floating)) else v) for k, v in state.metrics.items()},
    }
    D = 350
    pois = poisoned(panel, D)
    p_feats = ve.compute_features(pois, sp)
    base = ve.market_regime(panel, feats, sp, rp, bp, 0, D)
    with_poison = ve.market_regime(pois, p_feats, sp, rp, bp, 0, D)
    diffs = []
    for a, b in zip(base, with_poison):
        if (a.mult, a.level, list(a.reasons)) != (b.mult, b.level, list(b.reasons)):
            diffs.append({"date": a.date, "a": (a.mult, a.level), "b": (b.mult, b.level)})
    out["t13_3"] = {"days_checked": len(base), "d_index": D, "mismatches": diffs[:10], "ok": not diffs}
    counts = {"normal": 0, "half": 0, "pause": 0}
    for item in base:
        key = "normal" if item.mult >= 1.0 else "half" if item.mult > 0 else "pause"
        counts[key] += 1
    out["t13_prefix_stats"] = counts
    out["rss_mb"] = rss_mb()
    return out



# ---------------------------------------------------------------------------
# T16：次日除权检查
# ---------------------------------------------------------------------------


def _ex_result(date: int, code: int, close_cents: int):
    """构造只含一只候选股（600519）的 ScanResult，用于次日除权检查。

    直接构造 OrderPlan（600519 股价约 1,512 元，1 手 15 万元超过 2 万元本金，`build_order` 会拒绝）。
    """
    from vcp_engine import Candidate, OrderPlan, RegimeState, ScanResult, VcpPattern

    pat = VcpPattern(
        pivot=1505.0, last_low=1430.0, depths=[0.25, 0.12, 0.05], n_contractions=3, base_len=90, delta=0.05,
        pivots_idx=[10, 20, 30, 40, 50, 60],
    )
    trigger = ve.floor_tick(1505.0) + 0.01
    buy_limit = min(ve.floor_tick(trigger * 1.01), ve.limit_up_cents(close_cents, int(config.RISK.LIMIT_PCT)) / 100.0)
    stop = ve.floor_tick(ve.ceil_tick(buy_limit * (1.0 - float(config.RISK.MAX_STOP_PCT))))
    stop = max(stop, ve.ceil_tick(buy_limit * (1.0 - float(config.RISK.MAX_STOP_PCT))))
    plan = OrderPlan(
        trigger=trigger, buy_limit=buy_limit, stop=stop, stop_pct=(buy_limit - stop) / buy_limit,
        ref_shares=0, ref_loss=0.0, est_roundtrip_fee=ve.roundtrip_cost(buy_limit, buy_limit, 100, date, config.BACKTEST),
        fee_pct=ve.roundtrip_cost(buy_limit, buy_limit, 100, date, config.BACKTEST) / (buy_limit * 100.0),
        one_lot_cost=100.0 * buy_limit, one_lot_risk=100 * (buy_limit - stop) + ve.roundtrip_cost(
            buy_limit, stop, 100, date, config.BACKTEST),
        one_lot_risk_pct=(100 * (buy_limit - stop) + ve.roundtrip_cost(buy_limit, stop, 100, date, config.BACKTEST))
        / float(config.CAPITAL),
        limit_up_next=ve.limit_up_cents(close_cents, int(config.RISK.LIMIT_PCT)) / 100.0, notes=[],
    )
    cand = Candidate(code=code, name="贵州茅台", score=0.9, rs_pct=95.0, pattern=pat, plan=plan, metrics={})
    regime = RegimeState(date=date, mult=1.0, level="正常", reasons=[], metrics={})
    return ScanResult(date=date, next_date=0, regime=regime, funnel={}, candidates=[cand], compact_list=[], rejects=[])


def t16() -> dict:
    out: dict = {}
    code = 600519
    date, next_day = 20261217, 20261218
    close_c = int(dm._close_cents_on(code, date) or 151200)
    res = _ex_result(date, code, close_c)
    adjusted = dm.annotate_next_day_ex(res, next_day)
    plan0, plan1 = res.candidates[0].plan, adjusted.candidates[0].plan
    event = dm._ex_event_on(dm._dividend_rows(code, [next_day // 10000, next_day // 10000 - 1]), next_day)
    k = None
    if event:
        k = ((close_c / 100.0 - event[0]) / (1.0 + event[1])) / (close_c / 100.0)
    out["t16_1"] = {
        "date": date, "next_day": next_day, "close_cents": close_c, "event": event, "k": k,
        "notes": list(plan1.notes),
        "before": {"trigger": plan0.trigger, "buy_limit": plan0.buy_limit, "stop": plan0.stop,
                   "limit_up_next": plan0.limit_up_next, "ref_shares": plan0.ref_shares},
        "after": {"trigger": plan1.trigger, "buy_limit": plan1.buy_limit, "stop": plan1.stop,
                  "limit_up_next": plan1.limit_up_next, "ref_shares": plan1.ref_shares},
        "next_date": int(adjusted.next_date),
    }
    if k is not None:
        out["t16_1"]["expected_trigger"] = ve.floor_tick(plan0.trigger * k)
        out["t16_1"]["trigger_ok"] = abs(plan1.trigger - ve.floor_tick(plan0.trigger * k)) < 0.005
        out["t16_1"]["adjusted_note"] = any(ve.EX_NOTE_ADJUSTED in n for n in plan1.notes)
    original = dm.bs_query

    def boom(*args, **kwargs):
        raise dm.DataSourceError("模拟查询失败")

    dm.bs_query = boom
    try:
        failed = dm.annotate_next_day_ex(res, next_day)
        out["t16_2"] = {
            "notes": list(failed.candidates[0].plan.notes),
            "unknown_note": any(ve.EX_NOTE_UNKNOWN in n for n in failed.candidates[0].plan.notes),
            "next_date": int(failed.next_date),
            "plan_unchanged": failed.candidates[0].plan.trigger == plan0.trigger,
        }
    finally:
        dm.bs_query = original
    out["rss_mb"] = rss_mb()
    return out


def t10full() -> dict:
    """T10-2 加强版：在全量面板（1,250 天）上找全部形态并用独立代码检查 a–i。"""
    sp = config.STRATEGY
    panel = dm.load_panel()
    feats = ve.compute_features(panel, sp)
    mask = ve.prefilter(feats, panel, sp)
    T = int(panel.dates.size)
    W = int(sp.VCP_WINDOW)
    calls = patterns = 0
    bad_list: list[dict] = []
    per_year: dict[str, int] = {}
    for t in range(W - 1, T):
        for j in np.flatnonzero(mask[t]):
            jj = int(j)
            h = np.asarray(panel.high[t - W + 1 : t + 1, jj], dtype=np.float64)
            l = np.asarray(panel.low[t - W + 1 : t + 1, jj], dtype=np.float64)
            c = np.asarray(panel.close[t - W + 1 : t + 1, jj], dtype=np.float64)
            v = np.asarray(panel.volume[t - W + 1 : t + 1, jj], dtype=np.float64)
            atr = float(feats.atr50_pct[t, jj])
            pat = ve.detect_vcp(h, l, c, v, atr, sp)
            calls += 1
            if pat is None:
                continue
            patterns += 1
            year = str(int(panel.dates[t]) // 10000)
            per_year[year] = per_year.get(year, 0) + 1
            bad = check_pattern(h, l, c, v, atr, pat, sp)
            if bad:
                bad_list.append({"date": int(panel.dates[t]), "code": int(panel.codes[jj]), "bad": bad})
    return {
        "days": T, "calls": calls, "patterns": patterns, "per_year": dict(sorted(per_year.items())),
        "checked": patterns, "n_violations": len(bad_list), "violations": bad_list[:20],
        "ok": not bad_list, "rss_mb": rss_mb(),
    }


TASKS = {"t09": t09, "t10": t10, "t10full": t10full, "t11": t11, "t13": t13_live, "t16": t16}


def main() -> int:
    task = sys.argv[1]
    out = TASKS[task]()
    out["task"] = task
    print("JSON_RESULT " + json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

