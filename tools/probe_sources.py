"""数据源实测与决策工具（TEST-PLAN 附录 D / D§5）。

只读的诊断工具，不被主流程导入；不写 ``data/``，结果写入 ``reports/probe/``。

用法::

    python tools/probe_sources.py all
    python tools/probe_sources.py em tx sina compare bs_day bs_parallel --sample 50
    python tools/probe_sources.py decide [--from reports/probe/probe_<时间>.json] [--write]

测试名：em、tx、sina、compare、bs_day、bs_parallel、all、decide。
"""

from __future__ import annotations

import json
import logging
import multiprocessing as mp
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import requests  # noqa: E402

import config  # noqa: E402
import data_manager as dm  # noqa: E402

logger = logging.getLogger("probe")

PROBE_DIR = ROOT / "reports" / "probe"
RAW_DIR = PROBE_DIR / "raw"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"

TX_BATCH = 60
TX_INTERVAL = 0.2
SINA_BATCH = 200
SINA_INTERVAL = 0.5
TX_MAX_REQUESTS = 60
SINA_MAX_REQUESTS = 20
BS_MAX_REQUESTS = 500
REQUEST_OVERHEAD_S = 0.05  # §7：T = 3,300 × (单次请求耗时中位数 + 0.05 秒)
MARKET_SIZE = 3300
WEB_TIMEOUT_S = 120.0
MIN_WEB_ROWS = 3000
MIN_OHLC_EQUAL_RATIO = 0.999
RAW_SAMPLE_CODES = (600000, 1, 600519)

# 东财行情列表接口（与 akshare.stock_zh_a_spot_em 的源码一致，用于区分被封 / 限流 / 接口变化）
EM_URL = "https://82.push2.eastmoney.com/api/qt/clist/get"
EM_PARAMS = {
    "pn": "1", "pz": "100", "po": "1", "np": "1",
    "ut": "bd1d9ddb04089700cf9c27f6f7426281", "fltt": "2", "invt": "2", "fid": "f12",
    "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
    "fields": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f12,f13,f14,f15,f16,f17,f18",
}


def _wait(seconds: float) -> None:
    """等待（测试中替换为不真等的函数）。"""
    time.sleep(seconds)


def _short(exc: BaseException, limit: int = 200) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


def bs_symbol(code: int) -> str:
    """600000 → ``sh600000``；000681 → ``sz000681``（先补足 6 位再判断交易所）。"""
    text = f"{int(code):06d}"
    return ("sh" if text.startswith("6") else "sz") + text


def _cents(value: float) -> int:
    return int(round(float(value) * 100))


# ---------------------------------------------------------------------------
# 日期（§5：D = 最近一个交易日）与时段判断
# ---------------------------------------------------------------------------


def _beijing_now() -> datetime:
    return datetime.now(ZoneInfo(config.TZ))


def pick_day(cal: dm.Calendar, now: datetime) -> int | None:
    """按 §5 的规则确定最近一个交易日 D；不在允许的时段内时返回 None。

    - 交易日 17:30 之后 → 今天；
    - 交易日 9:15 之前、或非交易日（周末 / 节假日）→ 上一个交易日；
    - 交易日 9:15–17:30 → None（当天收盘数据还没就绪）。
    """
    local = now.astimezone(ZoneInfo(config.TZ))
    today = int(local.strftime("%Y%m%d"))
    hhmm = local.strftime("%H:%M")
    if cal.is_open(today):
        if hhmm >= "17:30":
            return today
        if hhmm < "09:15":
            return int(cal.prev_open(today))
        return None
    return int(cal.prev_open(today))


# ---------------------------------------------------------------------------
# 解析（纯函数，供离线测试）：腾讯 / 新浪的原始响应 → 标准行
# ---------------------------------------------------------------------------


def _tx_time_ok(stamp: str, day: int) -> bool:
    """腾讯时间戳 ``yyyymmddHHMMSS`` 是否为 ``day`` 日 15:00 之后。"""
    text = str(stamp or "").strip()
    return len(text) >= 12 and text[:8] == str(int(day)) and text[8:12] >= "1500"


def _sina_time_ok(day_text: str, time_text: str, day: int) -> bool:
    """新浪的日期 ``YYYY-MM-DD`` + 时间 ``HH:MM:SS`` 是否为 ``day`` 日 15:00 之后。"""
    date = str(day_text or "").strip().replace("-", "")
    return date == str(int(day)) and str(time_text or "").strip()[:5] >= "15:00"


def parse_tx_text(text: str, day: int) -> tuple[list[dict], int]:
    """解析腾讯 ``qt.gtimg.cn`` 的响应（``~`` 分隔）。

    字段位置（已用 3 只股票与 BaoStock 的 D 日数据逐项核对）：
    1 名称、2 代码、3 现价、4 昨收、5 今开、6 成交量（手）、30 时间（yyyymmddHHMMSS）、
    33 最高、34 最低、37 成交额（万元）。
    返回 ``(标准行列表, 时间戳早于 D 日 15:00 或无效的行数)``。
    """
    rows: list[dict] = []
    stale = 0
    for line in str(text or "").splitlines():
        if "~" not in line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        parts = value.strip().strip('";').split("~")
        if len(parts) < 38:
            continue
        raw_code = key.strip().removeprefix("v_")
        code_text = parts[2].strip() or raw_code[-6:]
        if not code_text.isdigit() or not dm.is_main_board(code_text):
            continue
        try:
            close = float(parts[3])
            preclose = float(parts[4])
            open_ = float(parts[5])
            volume_hands = float(parts[6])
            high = float(parts[33])
            low = float(parts[34])
            amount_wan = float(parts[37])
        except (TypeError, ValueError):
            continue
        if not _tx_time_ok(parts[30], day):
            stale += 1
            continue
        if volume_hands <= 0 or close <= 0:
            continue  # 停牌 / 无成交
        rows.append(
            {
                "code": int(code_text),
                "name": parts[1].strip(),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "preclose": preclose,
                "volume": volume_hands * 100.0,
                "amount": amount_wan * 10000.0,
                "ts": str(parts[30]),
            }
        )
    return rows, stale


def parse_sina_text(text: str, day: int) -> tuple[list[dict], int]:
    """解析新浪 ``hq.sinajs.cn`` 的响应（``,`` 分隔）。

    字段位置（常见资料，**未用真实响应验证**：东京服务器对该接口返回 403）：
    1 今开、2 昨收、3 现价、4 最高、5 最低、8 成交量（股）、9 成交额（元）、30 日期、31 时间。
    返回 ``(标准行列表, 时间戳无效的行数)``。
    """
    rows: list[dict] = []
    stale = 0
    for line in str(text or "").splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        parts = value.strip().strip('";').split(",")
        if len(parts) < 32:
            continue
        raw_code = key.strip().removeprefix("var hq_str_")
        code_text = raw_code[-6:]
        if not code_text.isdigit() or not dm.is_main_board(code_text):
            continue
        try:
            open_ = float(parts[1])
            preclose = float(parts[2])
            close = float(parts[3])
            high = float(parts[4])
            low = float(parts[5])
            volume = float(parts[8])
            amount = float(parts[9])
        except (TypeError, ValueError):
            continue
        if not _sina_time_ok(parts[30], parts[31], day):
            stale += 1
            continue
        if volume <= 0 or close <= 0:
            continue
        rows.append(
            {
                "code": int(code_text), "name": parts[0].strip(), "open": open_, "high": high, "low": low,
                "close": close, "preclose": preclose, "volume": volume, "amount": amount,
                "ts": f"{parts[30]} {parts[31]}",
            }
        )
    return rows, stale


def frame_from_rows(rows: list[dict], day: int) -> pd.DataFrame:
    """标准列 DataFrame（与 ``fetch_snapshot_em`` 的输出列一致 + ``name``），按 code 升序。"""
    if not rows:
        return pd.DataFrame(columns=list(dm.SNAPSHOT_COLUMNS))
    frame = pd.DataFrame(rows)
    frame["date"] = int(day)
    frame["is_st"] = frame["name"].map(dm._is_st_name).astype(np.int8)
    frame["code"] = frame["code"].astype(np.int64).astype(np.int32)
    frame = frame.loc[:, list(dm.SNAPSHOT_COLUMNS)]
    return frame.sort_values("code", kind="stable").reset_index(drop=True)



def summarize_times(times: list[float]) -> dict:
    """单次请求耗时的中位数、90 分位、最大值（秒）。"""
    if not times:
        return {"n": 0, "median": None, "p90": None, "max": None}
    arr = np.asarray(times, dtype=np.float64)
    return {
        "n": int(arr.size),
        "median": round(float(np.median(arr)), 4),
        "p90": round(float(np.percentile(arr, 90)), 4),
        "max": round(float(arr.max()), 4),
    }


def extrapolate(median_s: float, n_codes: int = MARKET_SIZE, overhead_s: float = REQUEST_OVERHEAD_S) -> dict:
    """§7：单日全市场拉取耗时 ``T = 3,300 × (单次请求耗时中位数 + 0.05 秒)``。"""
    per_code = float(median_s) + float(overhead_s)
    total_s = float(n_codes) * per_code
    return {
        "per_code_s": round(per_code, 4),
        "n_codes": int(n_codes),
        "seconds": round(total_s, 1),
        "minutes": round(total_s / 60.0, 1),
    }


def web_source_available(metrics: dict | None) -> bool:
    """§7 的“可用”判定：120 秒内 ≥ 3,000 只主板、时间戳为 D 日 15:00 后、OHLC 完全相等 ≥ 99.9%。"""
    if not metrics or metrics.get("error") or not metrics.get("ok"):
        return False
    if float(metrics.get("seconds", 1e9)) > WEB_TIMEOUT_S:
        return False
    if int(metrics.get("main_board_rows", 0)) < MIN_WEB_ROWS:
        return False
    if int(metrics.get("stale_rows", 0)) > 0:
        return False
    compare = metrics.get("compare") or {}
    ratio = compare.get("ohlc_equal_ratio")
    return ratio is not None and float(ratio) >= MIN_OHLC_EQUAL_RATIO


# ---------------------------------------------------------------------------
# 网页数据源的抓取（em / tx / sina）
# ---------------------------------------------------------------------------


def _http_get(url: str, *, headers: dict | None = None, params: dict | None = None):
    return requests.get(
        url, headers={"User-Agent": UA, **(headers or {})}, params=params, timeout=config.HTTP_TIMEOUT
    )


def fetch_em_frame(day: int) -> pd.DataFrame:
    """东财快照：akshare 一次调用（失败直接抛出，由调用方记录）。"""
    raw = dm._akshare().stock_zh_a_spot_em()
    return dm.normalize_snapshot_em(raw, day)


def _chunks(codes: list[int], size: int):
    for i in range(0, len(codes), size):
        yield codes[i: i + size]


def _main_board_codes() -> list[int]:
    meta = dm.refresh_meta_safe()
    if meta is None or len(meta) == 0:
        meta = dm._load_meta()
    if meta is None or len(meta) == 0:
        raise RuntimeError("没有股票元数据（meta.parquet 为空）")
    active = meta.loc[meta["out_date"].astype("int64") == 0, "code"].astype(int).tolist()
    return sorted(int(c) for c in active if dm.is_main_board(c))



def _fetch_quote_batches(
    codes: list[int], *, url_of, parse, day: int, batch: int, interval: float, limit: int,
    headers: dict | None = None, raw_path: Path | None = None,
) -> dict:
    """分批请求行情接口并解析；返回标准表、请求数、失败数、耗时和原始响应样本。"""
    rows: list[dict] = []
    requests_made = 0
    failures: list[str] = []
    stale = 0
    raw_texts: list[str] = []
    started = time.perf_counter()
    for group in _chunks(codes, batch):
        if requests_made >= limit:
            break
        if requests_made > 0:
            _wait(interval)
        requests_made += 1
        try:
            response = _http_get(url_of(group), headers=headers)
        except Exception as exc:  # noqa: BLE001 - 网络异常记为失败
            failures.append(_short(exc))
            continue
        if response.status_code != 200:
            failures.append(f"HTTP {response.status_code}")
            continue
        response.encoding = "gbk"
        text = response.text
        if raw_path is not None and len(raw_texts) < 3:
            raw_texts.append(text)
        try:
            parsed, stale_count = parse(text, day)
        except Exception as exc:  # noqa: BLE001 - 解析异常记为失败
            failures.append(_short(exc))
            continue
        rows.extend(parsed)
        stale += stale_count
    if raw_path is not None:
        RAW_DIR.mkdir(parents=True, exist_ok=True)
        raw_path.write_text("\n".join(raw_texts), encoding="utf-8")
    return {
        "frame": frame_from_rows(rows, day),
        "requests": requests_made,
        "failures": failures[:5],
        "n_failures": len(failures),
        "stale_rows": stale,
        "seconds": round(time.perf_counter() - started, 2),
    }


def fetch_tx(day: int, codes: list[int] | None = None) -> dict:
    """腾讯行情：每次 60 只、间隔 0.2 秒，覆盖全部主板代码。"""
    picked = list(codes) if codes is not None else _main_board_codes()
    return _fetch_quote_batches(
        picked,
        url_of=lambda group: "https://qt.gtimg.cn/q=" + ",".join(bs_symbol(c) for c in group),
        parse=parse_tx_text, day=day, batch=TX_BATCH, interval=TX_INTERVAL, limit=TX_MAX_REQUESTS,
        raw_path=RAW_DIR / "tx_sample.txt",
    )


def fetch_sina(day: int, codes: list[int] | None = None) -> dict:
    """新浪行情：每次 200 只、间隔 0.5 秒，必须带 Referer。"""
    picked = list(codes) if codes is not None else _main_board_codes()
    return _fetch_quote_batches(
        picked,
        url_of=lambda group: "https://hq.sinajs.cn/list=" + ",".join(bs_symbol(c) for c in group),
        parse=parse_sina_text, day=day, batch=SINA_BATCH, interval=SINA_INTERVAL, limit=SINA_MAX_REQUESTS,
        headers={"Referer": "https://finance.sina.com.cn"}, raw_path=RAW_DIR / "sina_sample.txt",
    )


def _em_direct_probe() -> dict:
    """东财失败后直接请求行情列表接口第 1 页，记录 HTTP 状态码和响应前 200 字符。"""
    try:
        response = _http_get(EM_URL, params=EM_PARAMS)
        return {"status": response.status_code, "head": response.text[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "head": "", "error": _short(exc)}



# ---------------------------------------------------------------------------
# 测试项（em / tx / sina / compare / bs_day / bs_parallel）
# ---------------------------------------------------------------------------

RETRY_WAIT_SECONDS = 300.0  # §5：失败后 5 分钟自动再试 1 次


def _safe_call(func) -> dict:
    """执行一个测试项；任何异常都转成 ``{"error": ...}``，不影响其他测试项。"""
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 - 单个测试失败不影响其他测试
        logger.warning("测试项异常：%s", _short(exc))
        return {"ok": False, "error": _short(exc)}


def _web_metrics(kind: str, day: int, out: dict, seconds: float) -> dict:
    frame = out["frame"]
    return {
        "source": kind,
        "day": int(day),
        "ok": len(frame) > 0 and out["n_failures"] == 0,
        "rows": int(len(frame)),
        "main_board_rows": int(len(frame)),
        "requests": int(out["requests"]),
        "n_failures": int(out["n_failures"]),
        "failures": out["failures"],
        "stale_rows": int(out["stale_rows"]),
        "seconds": round(float(seconds), 2),
    }


def test_em(day: int, ctx: dict, sample: int) -> dict:
    """东财快照：1 次调用；失败时再直接请求行情列表接口第 1 页。"""
    started = time.perf_counter()
    try:
        frame = fetch_em_frame(day)
    except Exception as exc:  # noqa: BLE001
        seconds = round(time.perf_counter() - started, 2)
        return {
            "source": "em", "day": int(day), "ok": False, "error": _short(exc),
            "seconds": seconds, "direct": _em_direct_probe(),
        }
    ctx.setdefault("frames", {})["em"] = frame
    return {
        "source": "em", "day": int(day), "ok": len(frame) > 0, "rows": int(len(frame)),
        "main_board_rows": int(len(frame)), "requests": 1, "n_failures": 0, "failures": [],
        "stale_rows": 0, "seconds": round(time.perf_counter() - started, 2),
    }


def test_tx(day: int, ctx: dict, sample: int) -> dict:
    """腾讯行情：覆盖全部主板代码。"""
    started = time.perf_counter()
    out = fetch_tx(day)
    if len(out["frame"]):
        ctx.setdefault("frames", {})["tx"] = out["frame"]
    return _web_metrics("tx", day, out, time.perf_counter() - started)


def test_sina(day: int, ctx: dict, sample: int) -> dict:
    """新浪行情：覆盖全部主板代码（每次 200 只、间隔 0.5 秒、带 Referer）。"""
    started = time.perf_counter()
    out = fetch_sina(day)
    if len(out["frame"]):
        ctx.setdefault("frames", {})["sina"] = out["frame"]
    metrics = _web_metrics("sina", day, out, time.perf_counter() - started)
    if out["n_failures"]:
        metrics["error"] = "；".join(out["failures"][:2])
    return metrics


def _fetch_baostock_day(codes: list[int], day: int) -> pd.DataFrame:
    """BaoStock 的 D 日日线（标准列，元），用于与网页源对比。"""
    with dm.bs_session():
        frame = dm.fetch_bars_baostock([int(c) for c in codes], int(day), int(day))
    return frame


def compare_frames(web: pd.DataFrame, bao: pd.DataFrame) -> dict:
    """比较网页快照与 BaoStock：OHLC 完全相等（按分）的比例、成交量差、成交额相对误差。"""
    fields = ["open", "high", "low", "close"]
    if web is None or len(web) == 0 or bao is None or len(bao) == 0:
        return {"n": 0, "ohlc_equal_ratio": None}
    merged = web.loc[:, ["code"] + fields + ["volume", "amount"]].merge(
        bao.loc[:, ["code"] + fields + ["volume", "amount"]], on="code", how="inner", suffixes=("_w", "_b")
    )
    if len(merged) == 0:
        return {"n": 0, "ohlc_equal_ratio": None}
    equal = np.ones(len(merged), dtype=bool)
    for name in fields:
        web_c = np.round(merged[f"{name}_w"].to_numpy(np.float64) * 100).astype(np.int64)
        bao_c = np.round(merged[f"{name}_b"].to_numpy(np.float64) * 100).astype(np.int64)
        equal &= web_c == bao_c
    vol_diff = np.abs(merged["volume_w"].to_numpy(np.float64) - merged["volume_b"].to_numpy(np.float64))
    amount_b = merged["amount_b"].to_numpy(np.float64)
    amount_w = merged["amount_w"].to_numpy(np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = np.abs(amount_w - amount_b) / amount_b
    rel = rel[np.isfinite(rel)]
    return {
        "n": int(len(merged)),
        "ohlc_equal_ratio": round(float(equal.mean()), 6),
        "volume_diff_median": round(float(np.median(vol_diff)), 1),
        "volume_diff_max": round(float(vol_diff.max()), 1),
        "amount_rel_err_median": round(float(np.median(rel)), 6) if rel.size else None,
        "amount_rel_err_max": round(float(rel.max()), 6) if rel.size else None,
    }


def test_compare(day: int, ctx: dict, sample: int) -> dict:
    """对成功的网页源随机抽 50 只（种子 = D），与 BaoStock 的 D 日数据对比。"""
    frames: dict = ctx.get("frames", {})
    result: dict = {}
    for kind in ("em", "tx", "sina"):
        frame = frames.get(kind)
        if frame is None or len(frame) == 0:
            continue
        rng = np.random.default_rng(int(day))
        codes = np.sort(rng.choice(frame["code"].to_numpy(), size=min(int(sample), len(frame)), replace=False))
        bao = _fetch_baostock_day([int(c) for c in codes], day)
        result[kind] = compare_frames(frame.loc[frame["code"].isin(codes)], bao)
    return {"sources": result}


def _sample_codes(day: int, n: int) -> list[int]:
    pool = _main_board_codes()
    rng = np.random.default_rng(int(day))
    picked = rng.choice(np.asarray(pool, dtype=np.int64), size=min(int(n), len(pool)), replace=False)
    return sorted(int(c) for c in picked)



def _bs_times(codes: list[int], start: int, end: int) -> tuple[list[float], list[dict], int]:
    """在已有会话内对每只代码请求一次日线，返回 (耗时列表, 失败列表, 行数)。"""
    times: list[float] = []
    failures: list[dict] = []
    rows = 0
    for code in codes:
        t0 = time.perf_counter()
        try:
            frame = dm.bs_query(
                "query_history_k_data_plus", dm.to_bs_code(code), dm.BS_DAILY_FIELDS,
                dm._fmt_date(start), dm._fmt_date(end), frequency="d", adjustflag="3",
            )
            rows += len(frame)
        except Exception as exc:  # noqa: BLE001
            failures.append({"code": int(code), "error": _short(exc)})
        times.append(time.perf_counter() - t0)
    return times, failures, rows


def test_bs_day(day: int, ctx: dict, sample: int) -> dict:
    """BaoStock 同样 50 只：各请求 D 日的 1 天日线；再各请求最近 10 个交易日。"""
    cal = dm.get_calendar()
    codes = _sample_codes(day, sample)
    ten_start = int(cal.nth_back(day, 9))
    dm.reset_bs_stats()
    started = time.perf_counter()
    with dm.bs_session():
        times1, fails1, rows1 = _bs_times(codes, day, day)
        times10, fails10, rows10 = _bs_times(codes, ten_start, day)
    stats = dm.bs_stats()
    single = summarize_times(times1)
    ten = summarize_times(times10)
    return {
        "day": int(day),
        "codes": len(codes),
        "single": single,
        "ten_day": ten,
        "single_rows": int(rows1),
        "ten_day_rows": int(rows10),
        "n_failures": len(fails1) + len(fails10),
        "failures": (fails1 + fails10)[:5],
        "relogins": int(stats["relogins"]),
        "requests": int(stats["requests"]),
        "seconds": round(time.perf_counter() - started, 2),
        "extrapolate_day": extrapolate(single["median"]) if single["median"] is not None else None,
        "extrapolate_reconcile": extrapolate(ten["median"]) if ten["median"] is not None else None,
    }


def _parallel_worker(codes: list[int], day: int, queue, index: int) -> None:
    """bs_parallel 的子进程：独立登录 BaoStock，各自处理分到的代码。"""
    dm.reset_bs_stats()
    started = time.perf_counter()
    failures: list[dict] = []
    rows = 0
    with dm.bs_session():
        _, fails, got = _bs_times(codes, day, day)
        failures.extend(fails)
        rows += got
    stats = dm.bs_stats()
    queue.put(
        {
            "index": index,
            "codes": len(codes),
            "rows": rows,
            "failures": failures,
            "n_failures": len(failures),
            "relogins": int(stats["relogins"]),
            "seconds": round(time.perf_counter() - started, 2),
        }
    )


def _run_parallel(codes: list[int], day: int, workers: int) -> dict:
    """用 ``workers`` 个 spawn 子进程并行处理 ``codes``；父进程不登录 BaoStock。"""
    context = mp.get_context("spawn")
    queue = context.Queue()
    groups = [codes[i::workers] for i in range(workers)]
    started = time.perf_counter()
    procs = [
        context.Process(target=_parallel_worker, args=(group, int(day), queue, idx))
        for idx, group in enumerate(groups)
    ]
    for proc in procs:
        proc.start()
    results = [queue.get(timeout=600) for _ in procs]
    for proc in procs:
        proc.join(timeout=60)
    return {
        "workers": workers,
        "seconds": round(time.perf_counter() - started, 2),
        "n_failures": int(sum(item["n_failures"] for item in results)),
        "rows": int(sum(item["rows"] for item in results)),
        "relogins": int(sum(item["relogins"] for item in results)),
        "children": results,
    }


def test_bs_parallel(day: int, ctx: dict, sample: int) -> dict:
    """单进程 / 2 进程 / 3 进程（各自独立登录）处理同一批 60 只单日请求。"""
    codes = _sample_codes(day, 60)
    dm.reset_bs_stats()
    started = time.perf_counter()
    with dm.bs_session():
        times, fails, rows = _bs_times(codes, day, day)
    single_seconds = round(time.perf_counter() - started, 2)
    stats = dm.bs_stats()
    single = {
        "workers": 1, "codes": len(codes), "rows": int(rows), "n_failures": len(fails),
        "relogins": int(stats["relogins"]), "seconds": single_seconds,
        "median_ms": round(float(np.median(times)) * 1000, 1) if times else None,
    }
    runs = {}
    for workers in (2, 3):
        result = _run_parallel(codes, day, workers)
        result["speedup"] = round(single_seconds / result["seconds"], 2) if result["seconds"] else None
        runs[str(workers)] = result
    return {"day": int(day), "codes": len(codes), "single": single, "by_workers": runs}



# ---------------------------------------------------------------------------
# 决策（§7 的两张表）
# ---------------------------------------------------------------------------

WEB_ORDER = ("em", "tx", "sina")


def _parallel_qualifies(probe: dict) -> bool:
    """§7 表 2：3 个进程的速度 ≥ 单进程的 2.5 倍，且失败数没有增加。"""
    parallel = probe.get("bs_parallel") or {}
    three = (parallel.get("by_workers") or {}).get("3") or {}
    single = parallel.get("single") or {}
    speedup = three.get("speedup")
    if speedup is None:
        return False
    return float(speedup) >= 2.5 and int(three.get("n_failures", 0)) <= int(single.get("n_failures", 0))


def decide(probe: dict) -> dict:
    """把一次实测结果按 §7 的两张表转成结论与参数（纯函数，供离线测试）。"""
    sources = probe.get("sources") or {}
    available = [name for name in WEB_ORDER if web_source_available(sources.get(name))]
    unavailable = [name for name in WEB_ORDER if name not in available]
    snapshot_sources = available + unavailable + ["bs"]
    web_any = bool(available)
    bs_day = probe.get("bs_day") or {}
    single = bs_day.get("single") or {}
    median = single.get("median")
    codes = int(bs_day.get("codes") or 0)
    failures = int(bs_day.get("n_failures") or 0)
    result: dict = {
        "available_web": available,
        "unavailable_web": unavailable,
        "snapshot_sources": snapshot_sources,
        "daily_hhmm": "16:30" if web_any else "18:15",
        "tokyo_hhmm": "17:30" if web_any else "19:15",
        "run_not_before": "15:30" if web_any else "18:15",
        "bs_median_s": median,
        "steps": ["D4"],
    }
    if median is None or (codes > 0 and failures >= codes):
        result.update(
            {
                "fatal": True,
                "message": "BaoStock 单日请求全部失败：系统无法获取数据，停止实施并按 §12 推送告警",
                "steps": [],
            }
        )
        return result
    t = extrapolate(float(median))
    t_minutes = float(t["seconds"]) / 60.0  # 用未四舍五入的分钟数判断档位
    result.update(
        {
            "fatal": False,
            "bs_per_code_s": t["per_code_s"],
            "T_seconds": t["seconds"],
            "T_minutes": t_minutes,
            "bs_sec_per_code": round(float(median) + REQUEST_OVERHEAD_S, 4),
        }
    )
    if t_minutes <= 40.0:
        result.update({"bs_workers": 1, "reconcile_groups": 1, "push_estimate": False, "tier": "T<=40min"})
    elif t_minutes <= 180.0:
        result.update({"bs_workers": 1, "reconcile_groups": 5, "push_estimate": True, "tier": "40min<T<=3h"})
    else:
        workers = 3 if _parallel_qualifies(probe) else 1
        result.update({"bs_workers": workers, "reconcile_groups": 5, "push_estimate": True, "tier": "T>3h"})
    result["steps"] = ["D4", "D6"] if web_any else ["D4", "D5", "D6"]
    return result


def _fmt(value, spec: str = ".2f", unit: str = "") -> str:
    if value is None:
        return "—"
    return f"{float(value):{spec}}{unit}"


def _ms(summary: dict | None) -> str:
    if not summary:
        return "—"
    values = [summary.get("median"), summary.get("p90"), summary.get("max")]
    if all(v is None for v in values):
        return "—"
    return " / ".join(f"{float(v) * 1000:.1f}" if v is not None else "—" for v in values)


def _parallel_text(probe: dict) -> str:
    parallel = probe.get("bs_parallel") or {}
    single = parallel.get("single") or {}
    by_workers = parallel.get("by_workers") or {}
    parts = [f"单进程 {single.get('seconds', '—')} 秒"]
    for key in ("2", "3"):
        item = by_workers.get(key)
        if item:
            parts.append(
                f"{key} 进程 {item.get('seconds')} 秒（加速 {item.get('speedup')}×，失败 {item.get('n_failures')}）"
            )
    return "；".join(parts)



def decision_md(probe: dict, decision: dict | None = None) -> str:
    """生成 DECISION.md 的内容（§7：两张表的结论和依据的数字、要执行的步骤、参数取值）。"""
    d = decide(probe) if decision is None else decision
    sources = probe.get("sources") or {}
    lines = [
        "# 数据源实测结论（DECISION）",
        "",
        f"- 实测日期 D：{probe.get('day')}；采样数：{probe.get('sample')}；开始时间：{probe.get('started')}",
        f"- 可用网页源：{', '.join(d['available_web']) or '无'}；不可用：{', '.join(d['unavailable_web']) or '无'}",
        "",
        "## 表 1：每日快照数据源链",
        "",
        "| 数据源 | 可用 | 耗时（秒） | 主板行数 | 失败请求 | 过期行 | OHLC 完全相等比例 | 依据 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name in WEB_ORDER:
        item = sources.get(name) or {}
        compare = item.get("compare") or {}
        available = name in d["available_web"]
        reason = item.get("error") or item.get("failures") or ""
        if available:
            reason = "满足全部条件（≤120 秒、≥3,000 只、时间戳为 D 日 15:00 后、OHLC 相等 ≥99.9%）"
        elif not reason:
            reason = "条件不满足"
        lines.append(
            f"| {name} | {'是' if available else '否'} | {_fmt(item.get('seconds'))} | "
            f"{item.get('main_board_rows', '—')} | {item.get('n_failures', '—')} | {item.get('stale_rows', '—')} | "
            f"{_fmt(compare.get('ohlc_equal_ratio'), '.4f')} | {str(reason)[:120]} |"
        )
    daily_note = (
        "（至少一个网页源可用 → 保持 16:30）"
        if d["available_web"]
        else "（网页源都不可用 → 每天都会落到 BaoStock，改为 18:15，并跳过每日抽检）"
    )
    lines += [
        "",
        f"- 结论：`SNAPSHOT_SOURCES = {json.dumps(d['snapshot_sources'])}`"
        "（可用的网页源在前，按 东财、腾讯、新浪 的顺序；不可用的网页源保留在后面；BaoStock 永远最后）",
        f"- `daily` 运行时刻：北京时间 {d['daily_hhmm']}（东京时间 {d['tokyo_hhmm']}），"
        f"`config.RUN_NOT_BEFORE = \"{d['run_not_before']}\"`{daily_note}",
        "",
        "## 表 2：BaoStock 调度",
        "",
        "| 项 | 实测 / 推算 |",
        "| --- | --- |",
        f"| 单次 1 天请求耗时（中位数 / 90 分位 / 最大，毫秒） | {_ms((probe.get('bs_day') or {}).get('single'))} |",
        f"| 单次 10 天请求耗时（中位数 / 90 分位 / 最大，毫秒） | {_ms((probe.get('bs_day') or {}).get('ten_day'))} |",
        f"| 全市场单日拉取估算 T = 3,300 × (中位数 + 0.05 秒) | "
        f"{_fmt(d.get('T_minutes'), '.1f', ' 分钟')}（{_fmt(d.get('T_seconds'), '.0f', ' 秒')}） |",
        f"| 重新登录次数（bs_day） | {(probe.get('bs_day') or {}).get('relogins', '—')} |",
        f"| 多进程（bs_parallel） | {_parallel_text(probe)} |",
        f"| 档位 | {d.get('tier', '—')} |",
        f"| `BS_SEC_PER_CODE` | {d.get('bs_sec_per_code', '—')} |",
        f"| `BS_WORKERS` | {d.get('bs_workers', '—')} |",
        f"| `RECONCILE_GROUPS` | {d.get('reconcile_groups', '—')} |",
        f"| 拉取开始前推送预计完成时间 | {'是（T > 40 分钟）' if d.get('push_estimate') else '否（T ≤ 40 分钟）'} |",
        "",
        f"## 需要执行的步骤：{', '.join(d['steps']) or '无（停止实施）'}",
        "",
        "- D4：快照数据源链与适配器（`SNAPSHOT_SOURCES`、`fetch_snapshot`、`daily_update(source=\"auto\")`）",
    ]
    if "D5" in d["steps"]:
        lines.append("- D5：网页源都不可用 → `RUN_NOT_BEFORE = 18:15`，cron 改为北京时间 18:15，跳过每日抽检")
    if "D6" in d["steps"]:
        lines.append(
            f"- D6：`BS_SEC_PER_CODE={d.get('bs_sec_per_code')}`、`BS_WORKERS={d.get('bs_workers')}`、"
            f"`RECONCILE_GROUPS={d.get('reconcile_groups')}`、就绪检查 `bs_wait_ready`"
        )
    if d.get("fatal"):
        lines += ["", f"**{d.get('message')}**"]
    lines.append("")
    return "\n".join(lines)


def summary_md(probe: dict) -> str:
    """reports/probe/SUMMARY.md 的内容（汇总表 + §7 决策所需的数字）。"""
    d = decide(probe)
    lines = [
        "# 数据源实测汇总（SUMMARY）",
        "",
        f"- 实测日期 D：{probe.get('day')}；开始：{probe.get('started')}；采样数：{probe.get('sample')}",
        "",
        "| 测试项 | 结果 | 耗时（秒） | 请求数 | 失败数 | 行数 | 备注 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name in WEB_ORDER:
        item = (probe.get("sources") or {}).get(name) or {}
        note = item.get("error") or "；".join(item.get("failures") or [])
        lines.append(
            f"| {name} | {'成功' if item.get('ok') else '失败'} | {_fmt(item.get('seconds'))} | "
            f"{item.get('requests', '—')} | {item.get('n_failures', '—')} | {item.get('rows', '—')} | {str(note)[:80]} |"
        )
    compare = (probe.get("compare") or {}).get("sources") or {}
    for name, item in compare.items():
        lines.append(
            f"| compare:{name} | 完成 | — | — | — | {item.get('n', '—')} | "
            f"OHLC 完全相等 {_fmt(item.get('ohlc_equal_ratio'), '.4f')}；成交量差中位数 {item.get('volume_diff_median', '—')}；"
            f"成交额相对误差中位数 {item.get('amount_rel_err_median', '—')} |"
        )
    bs_day = probe.get("bs_day") or {}
    lines.append(
        f"| bs_day | {'成功' if bs_day.get('single') else '失败'} | {bs_day.get('seconds', '—')} | "
        f"{bs_day.get('requests', '—')} | {bs_day.get('n_failures', '—')} | {bs_day.get('single_rows', '—')} | "
        f"单日中位数 {_ms(bs_day.get('single'))} ms；10 日 {_ms(bs_day.get('ten_day'))} ms；"
        f"重新登录 {bs_day.get('relogins', '—')} 次 |"
    )
    parallel = probe.get("bs_parallel") or {}
    lines.append(
        f"| bs_parallel | {'完成' if parallel.get('by_workers') else '失败'} | — | — | "
        f"{(parallel.get('single') or {}).get('n_failures', '—')} | {(parallel.get('single') or {}).get('rows', '—')} | "
        f"{_parallel_text(probe)} |"
    )
    lines += [
        "",
        "## §7 决策所需的数字",
        "",
        f"- 全市场单日拉取估算 T：{_fmt(d.get('T_minutes'), '.1f', ' 分钟')}（单次请求中位数 {d.get('bs_median_s', '—')} 秒）",
        f"- 数据源链：`{json.dumps(d.get('snapshot_sources'))}`",
        f"- daily 运行时刻：北京时间 {d.get('daily_hhmm')}",
        f"- `BS_SEC_PER_CODE`={d.get('bs_sec_per_code', '—')}、`BS_WORKERS`={d.get('bs_workers', '—')}、"
        f"`RECONCILE_GROUPS`={d.get('reconcile_groups', '—')}",
        f"- 要执行的步骤：{', '.join(d.get('steps') or []) or '无'}",
        "",
    ]
    return "\n".join(lines)



# ---------------------------------------------------------------------------
# 运行与输出
# ---------------------------------------------------------------------------

WEB_TESTS = {"em": test_em, "tx": test_tx, "sina": test_sina}
RUN_ORDER = ("em", "tx", "sina", "compare", "bs_day", "bs_parallel")


def _resolve_names(names: list[str]) -> list[str]:
    wanted = set()
    for name in names:
        if name == "all":
            wanted.update(RUN_ORDER)
        elif name in RUN_ORDER:
            wanted.add(name)
        elif name != "decide":
            raise ValueError(f"未知测试名：{name}（可用：all、decide、{'、'.join(RUN_ORDER)}）")
    return [name for name in RUN_ORDER if name in wanted]


def _run_web(name: str, day: int, ctx: dict, sample: int, wait_fn, retry: bool) -> dict:
    """网页源测试：失败时等待后重试 1 次，两次结果都记录（§5）。"""
    runner = WEB_TESTS[name]
    attempts = [_safe_call(lambda: runner(day, ctx, sample))]
    if retry and not attempts[0].get("ok"):
        wait_fn(RETRY_WAIT_SECONDS)
        attempts.append(_safe_call(lambda: runner(day, ctx, sample)))
    result = dict(attempts[-1])
    result["attempts"] = attempts
    result["retried"] = len(attempts) > 1
    return result


def run_probe(
    names: list[str], *, sample: int = 50, wait_fn=_wait, retry: bool = True,
    day: int | None = None, now: datetime | None = None,
) -> dict:
    """执行指定的测试项，返回实测结果字典（单个测试失败不影响其他测试）。"""
    wanted = _resolve_names(names)
    picked_day = int(day) if day is not None else pick_day(dm.get_calendar(), now or _beijing_now())
    if picked_day is None:
        raise RuntimeError("当前不在允许的时段内（交易日 17:30 之后 / 下一个交易日 9:15 之前 / 非交易日）")
    ctx: dict = {"frames": {}}
    probe: dict = {
        "started": (now or _beijing_now()).strftime("%Y-%m-%d %H:%M:%S"),
        "day": picked_day,
        "sample": int(sample),
        "sources": {},
        "tests": wanted,
    }
    for name in ("em", "tx", "sina"):
        if name in wanted:
            probe["sources"][name] = _run_web(name, picked_day, ctx, sample, wait_fn, retry)
    if "compare" in wanted:
        probe["compare"] = _safe_call(lambda: test_compare(picked_day, ctx, sample))
        for kind, item in (probe["compare"].get("sources") or {}).items():
            if kind in probe["sources"]:
                probe["sources"][kind]["compare"] = item
    if "bs_day" in wanted:
        probe["bs_day"] = _safe_call(lambda: test_bs_day(picked_day, ctx, sample))
    if "bs_parallel" in wanted:
        probe["bs_parallel"] = _safe_call(lambda: test_bs_parallel(picked_day, ctx, sample))
    return probe


def save_probe(probe: dict, *, out_dir: Path | None = None, stamp: str | None = None) -> dict:
    """写出 ``probe_<时间>.json`` 并重新生成 ``SUMMARY.md``。"""
    directory = Path(out_dir) if out_dir is not None else PROBE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    name = stamp or datetime.now(ZoneInfo(config.TZ)).strftime("%Y%m%d_%H%M%S")
    json_path = directory / f"probe_{name}.json"
    json_path.write_text(json.dumps(probe, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    summary_path = directory / "SUMMARY.md"
    summary_path.write_text(summary_md(probe), encoding="utf-8")
    return {"json": json_path, "summary": summary_path}


def load_latest_probe(directory: Path | None = None) -> dict:
    """读取最近一次 probe_*.json。"""
    folder = Path(directory) if directory is not None else PROBE_DIR
    files = sorted(folder.glob("probe_*.json"))
    if not files:
        raise FileNotFoundError(f"{folder} 下没有 probe_*.json，请先运行实测")
    return json.loads(files[-1].read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="probe_sources.py", description="数据源实测与决策（TEST-PLAN 附录 D）")
    parser.add_argument("tests", nargs="+", help="测试名（可多个）：em tx sina compare bs_day bs_parallel all decide")
    parser.add_argument("--sample", type=int, default=50, help="compare / bs_day 的采样股票数（默认 50）")
    parser.add_argument("--from", dest="from_file", default=None, help="decide：指定 probe_*.json")
    parser.add_argument("--write", action="store_true", help="decide：写入 reports/probe/DECISION.md")
    parser.add_argument("--wait", type=float, default=RETRY_WAIT_SECONDS, help="失败后重试前的等待秒数")
    parser.add_argument("--no-retry", action="store_true", help="网页源失败后不重试")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if "decide" in args.tests:
        probe = (
            json.loads(Path(args.from_file).read_text(encoding="utf-8"))
            if args.from_file
            else load_latest_probe()
        )
        decision = decide(probe)
        md = decision_md(probe, decision)
        if args.write:
            PROBE_DIR.mkdir(parents=True, exist_ok=True)
            (PROBE_DIR / "DECISION.md").write_text(md, encoding="utf-8")
        print(json.dumps(decision, ensure_ascii=False, indent=1))
        print(md)
        return 0
    try:
        probe = run_probe(
            args.tests, sample=args.sample, wait_fn=lambda seconds: _wait(seconds), retry=not args.no_retry
        )
    except (RuntimeError, ValueError) as exc:
        print(f"无法运行实测：{exc}")
        return 2
    paths = save_probe(probe)
    print(json.dumps({"json": str(paths["json"]), "summary": str(paths["summary"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

