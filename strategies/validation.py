"""策略验证（STRATEGIES §6）：固定样本内外划分、统一的判定标准与报告。

产物（默认在 ``config.PATHS.strategies_dir``）：
- ``SPLIT.json``：样本外起点 ``oos_start``，第一次写入后永远不变（§6.1）；
- ``STATUS.json``：每个策略的状态、验证日期、样本外统计、已测试的版本数（§6.2）；
- ``<名称>_validation.md``：单个策略的验证报告；
- ``COMPARE.md``：全部策略的对比表（§9 X12）。

本模块只做纯计算 + 写文件（不联网、不读行情接口），可以在测试里传入小面板与临时目录。
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import math
from pathlib import Path

import numpy as np

import config
import strategies
import vcp_engine as ve

STATUS_PASS = "通过"
STATUS_WATCH = "观察"
STATUS_FAIL = "未通过"
MAX_VERSIONS = 5  # §6.3：同一个策略最多测试 5 个版本

# §6.2 的判定阈值（集中在这里，方便测试与阅读）
MIN_OOS_TRADES = 20
MIN_OOS_EXPECTANCY = 0.10
MIN_OOS_EXPECTANCY_FEE2 = 0.0
MIN_OOS_PF = 1.15
MAX_DRAWDOWN = 0.25
RANDOM_PASS_PCT = 80.0
RANDOM_NEAR_PCT = 60.0
PF_NEAR = 1.0
VALIDATION_SLIPPAGE = 0.005  # §6.2：滑点 0.5%


# ---------------------------------------------------------------------------
# SPLIT.json / STATUS.json
# ---------------------------------------------------------------------------


def default_dir() -> Path:
    """默认的报告目录 ``reports/strategies``。"""
    return Path(config.PATHS.strategies_dir)


def load_split(out_dir: Path | str | None = None) -> dict | None:
    """读取 ``SPLIT.json``；不存在时返回 None。"""
    path = Path(default_dir() if out_dir is None else out_dir) / "SPLIT.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("oos_start") else None


def ensure_split(oos_start: int, out_dir: Path | str | None = None, today: int | None = None) -> dict:
    """第一次调用时写入 ``SPLIT.json``；以后永远返回已有内容（不覆盖，§6.1）。"""
    folder = Path(default_dir() if out_dir is None else out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    existing = load_split(folder)
    if existing is not None:
        return existing
    payload = {"oos_start": int(oos_start), "created_at": int(today or _today_int())}
    (folder / "SPLIT.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def split_date(panel, start: int, end: int, ratio: float | None = None) -> int:
    """回测区间 ``[start, end)`` 的 ``ratio``（默认 ``IS_RATIO``=60%）分位日期（交易日）。"""
    i0, i1 = ve._resolve_range(panel, start, end)
    if i1 - i0 < 2:
        raise ValueError(f"回测区间太短：{start}–{end}")
    share = float(config.BACKTEST.IS_RATIO if ratio is None else ratio)
    idx = i0 + max(int(round((i1 - i0) * share)), 1)
    idx = min(idx, i1 - 1)
    return int(np.asarray(panel.dates)[idx])


def sanitize_json(value):
    """递归把 NaN / inf 换成 None（``NaN`` 不是合法 JSON，写入文件前必须清洗）。"""
    if isinstance(value, dict):
        return {key: sanitize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (np.floating,)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def save_status(status: dict[str, dict], out_dir: Path | str | None = None) -> Path:
    """写 ``STATUS.json``（数值里的 NaN / inf 写成 ``null``，保证是合法 JSON）。"""
    folder = Path(default_dir() if out_dir is None else out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "STATUS.json"
    path.write_text(
        json.dumps(sanitize_json(status), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    return path


def load_status(out_dir: Path | str | None = None) -> dict[str, dict]:
    """读取 ``STATUS.json``（不存在或不是合法 JSON 时返回空字典）。"""
    path = Path(default_dir() if out_dir is None else out_dir) / "STATUS.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _today_int() -> int:
    """今天的日期（int yyyymmdd，北京时间近似用本机日期；验证报告不必精确到秒）。"""
    return int(_dt.date.today().strftime("%Y%m%d"))


def status_of(name: str, statuses: dict[str, dict] | None = None, out_dir: Path | str | None = None) -> str:
    """策略当前的验证状态（没有记录时返回空字符串）。"""
    table = load_status(out_dir) if statuses is None else statuses
    record = table.get(str(name)) or {}
    return str(record.get("status") or "")



# ---------------------------------------------------------------------------
# 判定标准（§6.2，纯函数，便于测试）
# ---------------------------------------------------------------------------


def decide_status(m: dict) -> str:
    """由验证指标判定状态：✅ 通过 / 🟡 观察 / ❌ 未通过（§6.2）。

    指标键：``is_expectancy``、``max_drawdown``、``sensitivity_flag``、``oos_n``、``oos_expectancy``、
    ``oos_expectancy_fee2``、``oos_pf``、``random_pct``。
    """
    is_ok = (
        float(m["is_expectancy"]) > 0.0
        and float(m["max_drawdown"]) <= MAX_DRAWDOWN
        and not bool(m["sensitivity_flag"])
    )
    if not is_ok:
        return STATUS_FAIL
    if int(m["oos_n"]) < MIN_OOS_TRADES:
        return STATUS_WATCH  # 样本内满足，但样本外笔数不足
    exp_ok = (
        float(m["oos_expectancy"]) >= MIN_OOS_EXPECTANCY
        and float(m["oos_expectancy_fee2"]) >= MIN_OOS_EXPECTANCY_FEE2
    )
    pf_ok = float(m["oos_pf"]) >= MIN_OOS_PF
    rand_ok = float(m["random_pct"]) >= RANDOM_PASS_PCT
    if exp_ok and pf_ok and rand_ok:
        return STATUS_PASS
    near_pf = PF_NEAR <= float(m["oos_pf"]) < MIN_OOS_PF
    near_random = RANDOM_NEAR_PCT <= float(m["random_pct"]) < RANDOM_PASS_PCT
    if exp_ok and (pf_ok or near_pf) and (rand_ok or near_random):
        return STATUS_WATCH  # 有一项接近标准（PF 1.0–1.15 或随机对照 60–80 分位）
    return STATUS_FAIL


def version_count(prev: dict | None, params: dict) -> int:
    """已测试的版本数（§6.3）：参数与上次不同则加 1；第一次验证算第 1 个版本。"""
    if not prev:
        return 1
    if dict(prev.get("params") or {}) != dict(params or {}):
        return int(prev.get("versions_tested", 1)) + 1
    return int(prev.get("versions_tested", 1) or 1)


# ---------------------------------------------------------------------------
# 各项检验
# ---------------------------------------------------------------------------


def params_dict(name: str, params=None) -> dict:
    """参与验证记录的策略参数（key_params 的当前取值）。"""
    obj = params if params is not None else strategies.get_strategy(name).params
    return {key: getattr(obj, key) for key in strategies.allowed_params(name)}


def run_backtest(
    name: str, panel, start: int, end: int, bp, capital: float, regime_on: bool = True, params=None
):
    """对单个策略跑一次回测（策略用当前的 ``STRATEGY_PARAMS`` 或显式参数）。"""
    strat = strategies.get_strategy(name, params=params)
    sp = strat.params if name == "vcp" else config.STRATEGY
    res = ve.backtest(
        panel, start, end, sp, config.RISK, bp, float(capital), regime_on=regime_on, strategies=[strat]
    )
    ve._trim_memory()  # 每次回测后把临时堆页还给系统（§9 X12：内存 ≤ 480MB）
    return res


def validation_params(bp=None, fee_mult: float = 1.0):
    """验证用的回测参数：实际费率（可乘 ``fee_mult``）、滑点 0.5%（§6.2）。"""
    base = config.BACKTEST if bp is None else bp
    out = dataclasses.replace(base, FILL_SLIPPAGE=max(float(base.FILL_SLIPPAGE), VALIDATION_SLIPPAGE))
    if fee_mult != 1.0:
        out = dataclasses.replace(
            out, COMMISSION=base.COMMISSION * fee_mult, MIN_COMMISSION=base.MIN_COMMISSION * fee_mult
        )
    return out


def random_entry_oos(
    name: str, panel, signals, bp, seeds: int | None = None, params=None
) -> dict:
    """随机入场对照（§6.2）：每天从策略的候选池随机抽与信号同数量的股票，次日开盘买入。"""
    count = int(config.BACKTEST.RANDOM_SEEDS if seeds is None else seeds)
    if len(signals) == 0 or count <= 0:
        return {"seeds": 0, "per_seed": [], "mean_r": float("nan")}
    strat = strategies.get_strategy(name, params=params)
    sp = strat.params if name == "vcp" else config.STRATEGY
    feats = ve._features_for(panel, [strat], sp)
    pool = np.asarray(strat.prefilter(feats, panel))
    del feats
    ve._trim_memory()  # 只留 pool（T×N bool），释放特征
    spec = strat.exit_spec(bp)
    codes = np.asarray(panel.codes)
    by_day = {int(day): grp for day, grp in signals.groupby("date")}
    ma_cache: dict[tuple[int, int], np.ndarray] = {}
    per_seed: list[float] = []
    for seed in range(count):
        rng = np.random.default_rng(1000 + seed)
        values: list[float] = []
        for day, grp in by_day.items():
            t = int(grp["t_idx"].iloc[0])
            stops = sorted(float(x) for x in grp["stop_pct"].tolist())
            held = {int(c) for c in grp["code"]}
            candidates = [int(j) for j in np.flatnonzero(pool[t]) if int(codes[j]) not in held]
            if not candidates:
                continue
            take = min(len(stops), len(candidates))
            picked = rng.choice(np.asarray(candidates), size=take, replace=False)
            for k, jj in enumerate(picked.tolist()):
                r = ve._simulate_open_entry(panel, int(jj), t, stops[k % len(stops)], bp, sp, ma_cache, spec=spec)
                if r is not None:
                    values.append(r)
        per_seed.append(float(math.fsum(values) / len(values)) if values else float("nan"))
    finite = [v for v in per_seed if math.isfinite(v)]
    return {
        "seeds": count,
        "per_seed": [round(v, 4) if math.isfinite(v) else None for v in per_seed],
        "mean_r": float(math.fsum(finite) / len(finite)) if finite else float("nan"),
    }


def sensitivity_group(
    name: str, panel, start: int, end: int, bp, capital: float, base_expectancy: float
) -> dict:
    """参数敏感性（§6.2）：``key_params`` 逐个上下调整 20%，只看样本内结果。"""
    strat = strategies.get_strategy(name)
    current = strat.params
    pct = float(config.BACKTEST.SENS_PCT)
    rows: list[dict] = []
    flagged = False
    for key in strategies.allowed_params(name):
        value = getattr(current, key)
        for up in (False, True):
            new_value = ve._sens_value(value, pct, up)
            try:
                changed = dataclasses.replace(current, **{key: new_value})
                res = run_backtest(name, panel, start, end, bp, capital, True, params=changed)
            except Exception as exc:  # noqa: BLE001 - 参数组合非法时记录原因，不标记过拟合
                rows.append({"param": key, "direction": "up" if up else "down", "value": new_value,
                             "n_trades": 0, "expectancy_r": float("nan"), "flag": "", "error": str(exc)[:80]})
                continue
            exp = float(res.summary["expectancy_r"])
            traded = int(res.summary["n_trades"]) > 0
            brief_runs = {
                "n_trades": int(res.summary["n_trades"]),
                "expectancy_r": exp,
                "profit_factor": float(res.summary["profit_factor"]),
                "max_drawdown": float(res.summary["max_drawdown"]),
            }
            del res
            ve._trim_memory()
            flip = traded and (exp > 0.0) != (base_expectancy > 0.0)
            big = traded and abs(base_expectancy) > 0 and abs(exp - base_expectancy) / abs(base_expectancy) > 0.5
            flag = "可能过拟合" if (flip or big) else ""
            flagged = flagged or bool(flag)
            rows.append({
                "param": key, "direction": "up" if up else "down", "value": new_value,
                **brief_runs, "flag": flag,
            })
    return {"rows": rows, "flag": "可能过拟合" if flagged else ""}



# ---------------------------------------------------------------------------
# 完整验证（§6.2）
# ---------------------------------------------------------------------------


def _random_percentile(per_seed: list, value: float) -> float:
    """验证结果的期望 R 在随机对照中的百分位（0–100）。"""
    vals = [float(v) for v in per_seed if v is not None and math.isfinite(float(v))]
    if not vals or not math.isfinite(float(value)):
        return float("nan")
    return 100.0 * sum(1 for v in vals if v <= float(value)) / len(vals)


_EMPTY_STATS = {
    "n_trades": 0,
    "win_rate": 0.0,
    "expectancy_r": 0.0,
    "profit_factor": 0.0,
    "total_return": 0.0,
    "max_drawdown": 0.0,
    "total_fees": 0.0,
}


def _summary_of(res) -> dict:
    if res is None:
        return dict(_EMPTY_STATS)
    s = res.summary
    return {
        "n_trades": int(s.get("n_trades", 0)),
        "win_rate": float(s.get("win_rate", 0.0)),
        "expectancy_r": float(s.get("expectancy_r", 0.0)),
        "profit_factor": float(s.get("profit_factor", 0.0)),
        "total_return": float(s.get("total_return", 0.0)),
        "max_drawdown": float(s.get("max_drawdown", 0.0)),
        "total_fees": float(s.get("total_fees", 0.0)),
        "n_signals": int(s.get("n_signals", 0)),
        "avg_hold_days": float(s.get("avg_hold_days", 0.0)),
    }


def validate_strategy(
    name: str,
    panel,
    start: int,
    end: int,
    capital: float,
    out_dir: Path | str | None = None,
    today: int | None = None,
    oos_start: int | None = None,
) -> dict:
    """按 §6.2 验证一个策略并写报告 / 更新 ``STATUS.json``；返回验证结果字典。"""
    folder = Path(default_dir() if out_dir is None else out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    candidate = int(oos_start) if oos_start else split_date(panel, start, end)
    split = ensure_split(candidate, folder, today)
    oos_start_eff = int(split["oos_start"])
    bp_val = validation_params(config.BACKTEST, 1.0)
    bp_fee2 = validation_params(config.BACKTEST, 2.0)
    is_end = min(max(oos_start_eff, int(start) + 1), int(end))
    oos_begin = max(oos_start_eff, int(start))
    # 内存控制：一次只保留一个回测结果，用完就释放（§9 X12：内存 ≤ 480MB）
    res_full = run_backtest(name, panel, start, end, bp_val, capital)
    full_stats = _summary_of(res_full)
    del res_full
    res_is = run_backtest(name, panel, start, is_end, bp_val, capital) if is_end - int(start) >= 2 else None
    is_stats = _summary_of(res_is)
    del res_is
    res_oos = run_backtest(name, panel, oos_begin, end, bp_val, capital) if int(end) - oos_begin >= 2 else None
    oos_stats = _summary_of(res_oos)
    oos_signals = res_oos.signals if res_oos is not None else None
    trades_r = res_oos.trades["r_multiple"].tolist() if (res_oos is not None and len(res_oos.trades)) else []
    del res_oos
    random_group = random_entry_oos(name, panel, oos_signals if oos_signals is not None else [], bp_val)
    del oos_signals
    random_pct = _random_percentile(random_group["per_seed"], oos_stats["expectancy_r"])
    res_fee2 = run_backtest(name, panel, oos_begin, end, bp_fee2, capital) if int(end) - oos_begin >= 2 else None
    fee2_stats = _summary_of(res_fee2)
    del res_fee2
    sens = sensitivity_group(name, panel, start, is_end, bp_val, capital, is_stats["expectancy_r"])
    boot = ve._bootstrap_group(trades_r, int(config.BACKTEST.BOOTSTRAP_N))
    metrics = {
        "is_n": is_stats["n_trades"],
        "is_expectancy": is_stats["expectancy_r"],
        "is_profit_factor": is_stats["profit_factor"],
        "oos_n": oos_stats["n_trades"],
        "oos_expectancy": oos_stats["expectancy_r"],
        "oos_profit_factor": oos_stats["profit_factor"],
        "oos_pf": oos_stats["profit_factor"],
        "oos_expectancy_fee2": fee2_stats["expectancy_r"],
        "oos_profit_factor_fee2": fee2_stats["profit_factor"],
        "max_drawdown": float(full_stats["max_drawdown"]),
        "total_return": float(full_stats["total_return"]),
        "random_pct": float(random_pct),
        "sensitivity_flag": bool(sens["flag"]),
    }
    status = decide_status(metrics)
    statuses = load_status(folder)
    prev = statuses.get(name)
    params = params_dict(name)
    versions = version_count(prev, params)
    if versions > MAX_VERSIONS:
        status = STATUS_FAIL  # §6.3：超过 5 个版本不再调整，判为未通过
    record = {
        "status": status,
        "validated_at": int(today or _today_int()),
        "versions_tested": int(versions),
        "params": params,
        "oos_start": oos_start_eff,
        "oos": {
            "n_trades": oos_stats["n_trades"],
            "win_rate": oos_stats["win_rate"],
            "expectancy_r": oos_stats["expectancy_r"],
            "profit_factor": oos_stats["profit_factor"],
            "expectancy_r_fee2": fee2_stats["expectancy_r"],
            "max_drawdown": metrics["max_drawdown"],
        },
        "metrics": metrics,
    }
    statuses[name] = record
    save_status(statuses, folder)
    result = {
        "name": name,
        "label": str(strategies.get_strategy(name).label),
        "status": status,
        "versions_tested": int(versions),
        "oos_start": oos_start_eff,
        "start": int(start),
        "end": int(end),
        "metrics": metrics,
        "is_stats": is_stats,
        "oos_stats": oos_stats,
        "fee2_stats": fee2_stats,
        "sensitivity": sens,
        "random": random_group,
        "bootstrap": boot,
        "params": params,
    }
    (folder / f"{name}_validation.md").write_text(validation_md(result), encoding="utf-8")
    return result



# ---------------------------------------------------------------------------
# 报告（markdown）
# ---------------------------------------------------------------------------

STATUS_ICON = {STATUS_PASS: "✅", STATUS_WATCH: "🟡", STATUS_FAIL: "❌"}


def _num(value, digits: int = 2, scale: float = 1.0) -> str:
    """数值格式化（NaN / inf 显示 '-'）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(number):
        return "-"
    return f"{number * scale:.{digits}f}"


def validation_md(result: dict) -> str:
    """单个策略的验证报告（§6.2）。"""
    m = result["metrics"]
    icon = STATUS_ICON.get(result["status"], "")
    lines = [
        f"# 策略验证：{result['label']}（{result['name']}）",
        "",
        f"- 状态：{icon} **{result['status']}**，已测试版本数 {result['versions_tested']}",
        f"- 回测区间：{result['start']} – {result['end']}；样本外起点 {result['oos_start']}（SPLIT.json，固定不变）",
        f"- 参数：{json.dumps(result['params'], ensure_ascii=False)}",
        "",
        "## 判定指标（§6.2）",
        "",
        "| 指标 | 结果 | 通过标准 |",
        "| --- | --- | --- |",
        f"| 样本外交易笔数 | {m['oos_n']} | ≥ {MIN_OOS_TRADES} |",
        f"| 样本外期望 R（实际费率、滑点 0.5%） | {_num(m['oos_expectancy'])} | ≥ +{MIN_OOS_EXPECTANCY:.2f} |",
        f"| 样本外期望 R（费用翻倍） | {_num(m['oos_expectancy_fee2'])} | ≥ {MIN_OOS_EXPECTANCY_FEE2:.0f} |",
        f"| 样本外 Profit Factor | {_num(m['oos_pf'])} | ≥ {MIN_OOS_PF:.2f} |",
        f"| 样本内期望 R | {_num(m['is_expectancy'])} | > 0 |",
        f"| 随机入场对照（样本外） | 第 {_num(m['random_pct'], 0)} 百分位 | ≥ {RANDOM_PASS_PCT:.0f} 分位 |",
        f"| 组合最大回撤（全区间，1.5% 风险，最多 3 只） | {_num(m['max_drawdown'], 1, 100)}% | ≤ {MAX_DRAWDOWN * 100:.0f}% |",
        f"| 参数敏感性 | {'可能过拟合' if m['sensitivity_flag'] else '稳定'} | 没有「可能过拟合」标记 |",
        "",
        "## 样本内外统计",
        "",
        "| 分组 | 笔数 | 胜率 | 期望 R | Profit Factor | 最大回撤 |",
        "| --- | --- | --- | --- | --- | --- |",
        f"| 样本内 | {result['is_stats']['n_trades']} | {_num(result['is_stats']['win_rate'], 1, 100)}% | "
        f"{_num(result['is_stats']['expectancy_r'])} | {_num(result['is_stats']['profit_factor'])} | "
        f"{_num(result['is_stats']['max_drawdown'], 1, 100)}% |",
        f"| 样本外 | {result['oos_stats']['n_trades']} | {_num(result['oos_stats']['win_rate'], 1, 100)}% | "
        f"{_num(result['oos_stats']['expectancy_r'])} | {_num(result['oos_stats']['profit_factor'])} | "
        f"{_num(result['oos_stats']['max_drawdown'], 1, 100)}% |",
        f"| 样本外（费用翻倍） | {result['fee2_stats']['n_trades']} | {_num(result['fee2_stats']['win_rate'], 1, 100)}% | "
        f"{_num(result['fee2_stats']['expectancy_r'])} | {_num(result['fee2_stats']['profit_factor'])} | "
        f"{_num(result['fee2_stats']['max_drawdown'], 1, 100)}% |",
        "",
        "## 随机入场对照（20 个种子）",
        "",
        f"- 随机入场平均期望 R：{_num(result['random']['mean_r'])}；策略样本外期望 R 位于第 "
        f"{_num(m['random_pct'], 0)} 百分位",
        "",
        "## 参数敏感性（key_params 逐个 ±20%，只看样本内）",
        "",
        f"标记：{result['sensitivity']['flag'] or '无'}",
        "",
        "| 参数 | 方向 | 取值 | 笔数 | 期望 R | 标记 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in result["sensitivity"]["rows"]:
        lines.append(
            f"| {row['param']} | {'↑' if row['direction'] == 'up' else '↓'} | {row['value']} | "
            f"{row['n_trades']} | {_num(row['expectancy_r'])} | {row.get('flag') or '-'} |"
        )
    boot = result["bootstrap"]
    lines += ["", "## Bootstrap（样本外）", ""]
    if boot.get("n"):
        lines.append(
            f"- {boot['n']} 笔交易，重抽 {boot['n_boot']} 次，90% 置信区间：期望 R "
            f"[{_num(boot['expectancy_r'][0])}, {_num(boot['expectancy_r'][1])}]、胜率 "
            f"[{_num(boot['win_rate'][0], 1, 100)}%, {_num(boot['win_rate'][1], 1, 100)}%]"
            + (f"（{boot['flag']}）" if boot.get("flag") else "")
        )
    else:
        lines.append("- 没有已平仓交易")
    lines += ["", "## 状态说明", ""]
    lines.append(
        "- ✅ 通过：全部满足，可以启用，推送中给出参考股数；"
        "🟡 观察：样本内满足但样本外笔数不足，或有一项接近标准（推送中标注「观察，不建议用真钱」，不给参考股数）；"
        "❌ 未通过：其他情况，不推送，只计算影子交易。"
    )
    return "\n".join(lines) + "\n"


def compare_md(statuses: dict[str, dict]) -> str:
    """全部策略的对比表（§9 X12 的 ``COMPARE.md``）。"""
    lines = [
        "# 策略验证对比表",
        "",
        "| 策略 | 名称 | 状态 | 版本数 | 样本外笔数 | 样本外期望 R | 样本外期望 R（费用×2） | 样本外 PF | 样本内期望 R | 随机分位 | 最大回撤 | 敏感性 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name in strategies.STRATEGY_NAMES:
        record = statuses.get(name)
        if not record:
            lines.append(f"| {name} | {strategies.get_strategy(name).label} | （未验证） | - | - | - | - | - | - | - | - | - |")
            continue
        m = record.get("metrics", {})
        icon = STATUS_ICON.get(str(record.get("status")), "")
        lines.append(
            f"| {name} | {strategies.get_strategy(name).label} | {icon} {record.get('status')} | "
            f"{record.get('versions_tested', '-')} | {m.get('oos_n', '-')} | {_num(m.get('oos_expectancy'))} | "
            f"{_num(m.get('oos_expectancy_fee2'))} | {_num(m.get('oos_pf'))} | {_num(m.get('is_expectancy'))} | "
            f"{_num(m.get('random_pct'), 0)} | {_num(m.get('max_drawdown'), 1, 100)}% | "
            f"{'可能过拟合' if m.get('sensitivity_flag') else '稳定'} |"
        )
    return "\n".join(lines) + "\n"



def validate_all(
    panel,
    start: int,
    end: int,
    capital: float,
    names=None,
    out_dir: Path | str | None = None,
    today: int | None = None,
    oos_start: int | None = None,
) -> dict:
    """按顺序验证多个策略（默认全部已注册策略），并写 ``COMPARE.md``。"""
    folder = Path(default_dir() if out_dir is None else out_dir)
    results: dict[str, dict] = {}
    picked = list(strategies.STRATEGY_NAMES if names is None else names)
    for name in picked:
        results[name] = validate_strategy(name, panel, start, end, capital, folder, today, oos_start)
    statuses = load_status(folder)
    (folder / "COMPARE.md").write_text(compare_md(statuses), encoding="utf-8")
    return results


def strategy_health(panel, out_dir=None, lookback: int | None = None) -> list[dict]:
    """每周「策略体检」（§6.4）：验证日期之后与最近 60 个交易日的影子交易统计。

    直接用 ``panel``（调用方传入最近的行情面板，例如 400 根）计算每个策略的影子交易，
    不做组合回测；``lookback`` 是回看的交易日数（默认 ``SHADOW_LOOKBACK``）。
    返回每个已注册策略的一行：``name / label / status / forward_n / forward_expectancy_r /
    forward_max_consec_losses / recent60_n / recent60_expectancy_r / warning``。
    """
    folder = Path(default_dir() if out_dir is None else out_dir)
    statuses = load_status(folder)
    dates = np.asarray(panel.dates)
    T = int(dates.size)
    span = int(config.STRATEGY.SHADOW_LOOKBACK if lookback is None else lookback)
    s_from = max(T - span, 0)
    recent_start = int(dates[max(T - 60, 0)]) if T else 0
    rows: list[dict] = []
    for name in strategies.STRATEGY_NAMES:
        record = statuses.get(name) or {}
        status = str(record.get("status") or "")
        validated_at = int(record.get("validated_at") or 0)
        strat = strategies.get_strategy(name)
        sp = strat.params if name == "vcp" else config.STRATEGY
        empty = {
            "name": name, "label": strat.label, "status": status, "forward_n": 0,
            "forward_expectancy_r": float("nan"), "forward_max_consec_losses": 0,
            "recent60_n": 0, "recent60_expectancy_r": float("nan"), "warning": "",
        }
        try:
            feats = ve._features_for(panel, [strat], sp)
            trades = ve._shadow_trades(panel, feats, sp, config.RISK, config.BACKTEST, s_from, T - 1, strategy=strat)
        except Exception:  # noqa: BLE001 - 体检失败不影响周报
            empty["warning"] = "体检失败"
            rows.append(empty)
            continue
        closed = [t for t in trades if t["exit_idx"] <= T - 1]
        forward = [t for t in closed if validated_at and int(dates[t["entry_idx"]]) > validated_at]
        recent = [t for t in closed if int(dates[t["entry_idx"]]) >= recent_start]
        fwd_r = [float(t["r"]) for t in forward]
        fwd_stats = ve._r_stats(fwd_r)
        consec = 0
        for trade in reversed(forward):
            if trade["reason"] in ve._STOP_REASONS:
                consec += 1
            else:
                break
        recent_stats = ve._r_stats([float(t["r"]) for t in recent])
        warning = ""
        if status == STATUS_PASS and int(fwd_stats["n"]) >= MIN_OOS_TRADES:
            if float(fwd_stats["expectancy_r"]) < -0.3 or consec >= 8:
                warning = "建议停用"
            elif float(fwd_stats["expectancy_r"]) < 0.0:
                warning = "建议降为观察"
        rows.append(
            {
                **empty,
                "forward_n": int(fwd_stats["n"]),
                "forward_expectancy_r": float(fwd_stats["expectancy_r"]),
                "forward_max_consec_losses": int(consec),
                "recent60_n": int(recent_stats["n"]),
                "recent60_expectancy_r": float(recent_stats["expectancy_r"]),
                "warning": warning,
            }
        )
    return rows



# ---------------------------------------------------------------------------
# 通用稳健性检验（``backtest --strategy <名称> --robust``，§2.6）
# ---------------------------------------------------------------------------


def _brief(res) -> dict:
    """一次回测的摘要数字（与 ``vcp_engine._bt_brief`` 的字段一致）。"""
    s = res.summary
    return {
        "n_trades": int(s["n_trades"]),
        "n_signals": int(s["n_signals"]),
        "win_rate": float(s["win_rate"]),
        "expectancy_r": float(s["expectancy_r"]),
        "profit_factor": float(s["profit_factor"]),
        "max_drawdown": float(s["max_drawdown"]),
        "total_return": float(s["total_return"]),
        "total_fees": float(s["total_fees"]),
        "fee_to_pnl_ratio": float(s["fee_to_pnl_ratio"]),
        "skipped_total": int(s["skipped_total"]),
    }


def robustness_for(name: str, panel, start: int, end: int, capital: float, bp=None) -> dict:
    """任意策略的稳健性检验（字段与 ``vcp_engine.robustness`` 相同，可用 ``robustness_md`` 渲染）。"""
    base_bp = config.BACKTEST if bp is None else bp
    i0, i1 = ve._resolve_range(panel, start, end)
    if i1 - i0 < 3:
        raise ValueError(f"回测区间太短：{start}–{end}")
    dates = np.asarray(panel.dates)
    base_res = run_backtest(name, panel, start, end, base_bp, capital, True)
    base_brief = _brief(base_res)
    base_r = base_res.trades["r_multiple"].tolist() if len(base_res.trades) else []
    base_signals = base_res.signals
    del base_res
    result: dict = {
        "start": int(dates[i0]),
        "end": int(dates[i1 - 1]),
        "n_days": int(i1 - i0),
        "capital": float(capital),
        "base": base_brief,
    }
    fee_tiers = (
        ("实际费率", base_bp),
        ("免五", dataclasses.replace(base_bp, MIN_COMMISSION=0.0)),
        ("实际费率×2", dataclasses.replace(base_bp, COMMISSION=base_bp.COMMISSION * 2.0, MIN_COMMISSION=base_bp.MIN_COMMISSION * 2.0)),
    )
    result["cost_slippage"] = [
        {
            "fee": fee_name,
            "slippage": float(slip),
            **_brief(run_backtest(name, panel, start, end, dataclasses.replace(bt, FILL_SLIPPAGE=slip), capital, True)),
        }
        for fee_name, bt in fee_tiers
        for slip in (0.002, 0.005, 0.01)
    ]
    result["stop_floor"] = [
        {
            "MIN_STOP_PCT": float(floor),
            **_brief(
                ve.backtest(
                    panel, start, end, config.STRATEGY, dataclasses.replace(config.RISK, MIN_STOP_PCT=floor),
                    base_bp, float(capital), regime_on=True, strategies=[name],
                )
            ),
        }
        for floor in (0.03, 0.04, 0.05)
    ]
    result["one_lot_cap"] = [
        {
            "ONE_LOT_RISK_CAP": float(cap),
            **_brief(
                ve.backtest(
                    panel, start, end, config.STRATEGY, dataclasses.replace(config.RISK, ONE_LOT_RISK_CAP=cap),
                    base_bp, float(capital), regime_on=True, strategies=[name],
                )
            ),
        }
        for cap in (0.025, 0.03)
    ]
    result["sensitivity"] = sensitivity_group(
        name, panel, start, end, base_bp, capital, float(base_brief["expectancy_r"])
    )
    mid = i0 + max(int(round((i1 - i0) * float(base_bp.IS_RATIO))), 1)
    split_mid = int(dates[mid])
    result["sample_split"] = {
        "in_sample": {
            "start": int(dates[i0]), "end": int(dates[mid - 1]),
            **_brief(run_backtest(name, panel, start, split_mid, base_bp, capital, True)),
        },
        "out_sample": {
            "start": int(dates[mid]), "end": int(dates[i1 - 1]),
            **_brief(run_backtest(name, panel, split_mid, end, base_bp, capital, True)),
        },
    }
    result["bootstrap"] = ve._bootstrap_group(base_r, int(base_bp.BOOTSTRAP_N))
    random_group = random_entry_oos(name, panel, base_signals, base_bp)
    del base_signals
    seeds = [v for v in random_group["per_seed"] if v is not None]
    base_exp = float(base_brief["expectancy_r"])
    random_group["pct_of_vcp"] = (
        100.0 * sum(1 for v in seeds if v <= base_exp) / len(seeds) if seeds else float("nan")
    )
    result["random_entry"] = random_group
    strat = strategies.get_strategy(name)
    sp = strat.params if name == "vcp" else config.STRATEGY
    feats = ve._features_for(panel, [strat], sp)
    result["benchmark"] = ve._benchmark_group(panel, feats, config.STRATEGY, i0, i1)
    del feats
    result["regime_off"] = _brief(run_backtest(name, panel, start, end, base_bp, capital, False))
    result["holiday_on"] = _brief(
        ve.backtest(
            panel, start, end, dataclasses.replace(config.STRATEGY, HOLIDAY_RULE=True), config.RISK,
            base_bp, float(capital), regime_on=True, strategies=[name],
        )
    )
    result["conclusions"] = ve._robustness_conclusions(result)
    return result



def write_compare(out_dir: Path | str | None = None) -> str:
    """按 ``STATUS.json`` 重写 ``COMPARE.md`` 并返回文本（§9 X12）。"""
    folder = Path(default_dir() if out_dir is None else out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    text = compare_md(load_status(folder))
    (folder / "COMPARE.md").write_text(text, encoding="utf-8")
    return text

