"""数据层：交易日历、BaoStock 会话、股票元数据、Parquet 存储、复权面板、每日快照与冷启动。

对应 DESIGN_SPEC §2.3、§2.4、§3.1–§3.6、§3.7、§3.8；本文件覆盖 T02（会话与
元数据）、T03（Parquet 存储层）、T04（复权推导与 ``load_panel``）、T05（冷启动建库与
首次数据核对）与 T06（每日快照获取与校验），并按 §8 的契约先定义 ``Panel`` /
``UpdateReport``，供后续任务（T07、T08）直接使用。

约定：
- 所有 BaoStock 调用都必须经过 ``bs_query()``，禁止直接调用 baostock 的查询函数。
- 只存有成交的 K 线（价格单位：分，volume：股，amount：元）。
- 只用 logging，不 print；数值参数一律在调用时从 ``config`` 读取（便于测试替换）。
"""

from __future__ import annotations

import csv
import itertools
import json
import logging
import os
import shutil
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import baostock as bs
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import requests

import config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class DataSourceError(Exception):
    """数据源不可用、请求失败或返回不完整时抛出。"""


class DataIntegrityError(Exception):
    """数据通过校验失败（例如快照行数不足、字段非法）时抛出。"""


class _BsQueryError(Exception):
    """BaoStock 单次请求失败（错误码非 0 / 网络异常），内部使用。"""


# ---------------------------------------------------------------------------
# 基础日期工具
# ---------------------------------------------------------------------------

MAIN_BOARD_PREFIXES: tuple[str, ...] = ("600", "601", "603", "605", "000", "001", "002", "003")

_BS_BACKOFF_BASE = 1.0  # §2.4 B4：退避 1s、2s、4s（第 k 次重试等待 base × 2^(k-1)）
_CALENDAR_HISTORY_DAYS = 2555  # 回看约 7 年自然日，覆盖 RETENTION_BARS=1250 个交易日
_CALENDAR_FORWARD_DAYS = 30  # §3.2：日历至少覆盖到今天 + 30 个自然日
# 数据源只返回到当年年底（跨年休市安排未发布）时，向后外推"暂定交易日"时排除的固定节假日（月, 日）
_CALENDAR_FIXED_HOLIDAYS: tuple[tuple[int, int], ...] = (
    (1, 1), (5, 1), (5, 2), (5, 3), (10, 1), (10, 2), (10, 3), (10, 4), (10, 5), (10, 6), (10, 7),
)


def _today() -> int:
    """北京时间今天的 yyyymmdd（测试可替换）。"""
    return int(datetime.now(ZoneInfo(config.TZ)).strftime("%Y%m%d"))


def _shift_days(day: int, delta: int) -> int:
    """yyyymmdd 加减自然日。"""
    moved = datetime.strptime(str(day), "%Y%m%d").date() + timedelta(days=delta)
    return int(moved.strftime("%Y%m%d"))


def _fmt_date(day: int) -> str:
    """yyyymmdd → 'YYYY-MM-DD'（BaoStock / AKShare 接口格式）。"""
    return datetime.strptime(str(day), "%Y%m%d").strftime("%Y-%m-%d")


def _parse_int_date(text: object) -> int:
    """把 'YYYY-MM-DD' / 'yyyymmdd' / date 转成 int yyyymmdd；空值返回 0。"""
    if text is None:
        return 0
    if isinstance(text, (datetime, date)):
        return int(text.strftime("%Y%m%d"))
    raw = str(text).strip()
    if not raw or raw in ("0", "None", "nan"):
        return 0
    digits = raw.replace("-", "").replace("/", "")[:8]
    if not digits.isdigit():
        return 0
    return int(digits)


def _short_error(exc: BaseException, limit: int = 160) -> str:
    """把异常压成简短文本用于日志和报告（不泄露额外信息）。"""
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# BaoStock 会话（§2.4 B1–B6）
# ---------------------------------------------------------------------------


def _sleep(seconds: float) -> None:
    """退避等待（单独封装，测试可替换为 no-op）。"""
    if seconds > 0:
        time.sleep(seconds)


@dataclass
class BsStats:
    """BaoStock 会话统计（B6）：登录/重新登录次数、原因和请求数。"""

    logins: int = 0
    relogins: int = 0
    reasons: list[str] = field(default_factory=list)
    requests: int = 0
    last_request: float = 0.0


class _BsConnection:
    """BaoStock 单连接状态机：串行、限速、超时、重新登录计数（B1、B2、B5、B6）。"""

    def __init__(self) -> None:
        self.stats = BsStats()
        self.logged_in = False
        self.depth = 0  # bs_session 嵌套深度
        self.lock = threading.Lock()
        self._prev_timeout: float | None = None
        self._timeout_saved = False

    def throttle(self) -> None:
        """B1：相邻请求间隔 ≥ config.BS_MIN_INTERVAL。"""
        interval = float(config.BS_MIN_INTERVAL)
        last = self.stats.last_request
        if last > 0 and interval > 0:
            wait = last + interval - time.monotonic()
            if wait > 0:
                _sleep(wait)
        self.stats.last_request = time.monotonic()

    def login(self, reason: str) -> None:
        """B2：登录前设置 socket 默认超时；失败抛 DataSourceError。"""
        if not self._timeout_saved:
            self._prev_timeout = socket.getdefaulttimeout()
            self._timeout_saved = True
        socket.setdefaulttimeout(float(config.BS_TIMEOUT))
        result = bs.login()
        code = str(getattr(result, "error_code", ""))
        if code != "0":
            message = getattr(result, "error_msg", "")
            raise DataSourceError(f"BaoStock 登录失败：error_code={code} {message}")
        self.stats.logins += 1
        self.logged_in = True
        logger.info("BaoStock 登录成功（累计 %d 次，原因：%s）", self.stats.logins, reason)

    def logout(self) -> None:
        """登出并恢复 socket 默认超时；忽略登出时的任何异常（B4）。"""
        try:
            bs.logout()
        except Exception:  # noqa: BLE001 - 登出异常一律忽略
            logger.debug("BaoStock 登出异常（已忽略）", exc_info=True)
        finally:
            self.logged_in = False
            if self._timeout_saved:
                socket.setdefaulttimeout(self._prev_timeout)
                self._prev_timeout = None
                self._timeout_saved = False

    def relogin(self, reason: str) -> None:
        """登出后重新登录并记录次数与原因（B4、B5、B6）。"""
        self.stats.relogins += 1
        self.stats.reasons.append(reason)
        self.logout()
        self.login(reason)

    def ensure_login(self) -> None:
        """没有活动会话时按需登录（直接调用 bs_query 的场景）。"""
        if not self.logged_in:
            self.login("initial")


_BS = _BsConnection()


@contextmanager
def bs_session():
    """BaoStock 会话上下文：进入时登录，退出时登出；支持嵌套复用同一连接。

    yield 的是 ``BsStats``（登录次数、重新登录次数与原因、请求数）。
    """
    conn = _BS
    if conn.depth == 0 and not conn.logged_in:
        conn.login("session")
    conn.depth += 1
    try:
        yield conn.stats
    finally:
        conn.depth -= 1
        if conn.depth == 0:
            conn.logout()


def bs_stats() -> dict:
    """返回会话统计快照（供任务报告写入 B6 的记录）。"""
    stats = _BS.stats
    return {
        "logins": stats.logins,
        "relogins": stats.relogins,
        "reasons": list(stats.reasons),
        "requests": stats.requests,
    }


def reset_bs_stats() -> None:
    """清空会话统计并复位连接状态（供测试隔离使用）。"""
    conn = _BS
    conn.logged_in = False
    conn.depth = 0
    conn._prev_timeout = None
    conn._timeout_saved = False
    conn.stats = BsStats()


def _bs_method(method: str):
    """按名字取 baostock 的查询函数；不存在时抛 DataSourceError。"""
    func = getattr(bs, str(method), None)
    if not callable(func):
        raise DataSourceError(f"baostock 没有查询方法：{method!r}")
    return func


def _check_error(result: object) -> None:
    """B3：error_code 非 '0' 一律视为失败。"""
    code = str(getattr(result, "error_code", ""))
    if code != "0":
        raise _BsQueryError(f"error_code={code} {getattr(result, 'error_msg', '')}")


def _fetch_rows(func, args: tuple, kwargs: dict) -> tuple[list[list[str]], list[str]]:
    """执行一次查询并读完全部分页；开始前、每页后和读完后再检查错误码（B3）。"""
    result = func(*args, **kwargs)
    if result is None:
        raise _BsQueryError("查询返回 None")
    fields = list(getattr(result, "fields", None) or [])
    _check_error(result)
    rows: list[list[str]] = []
    while True:
        has_row = result.next()
        _check_error(result)
        if not has_row:
            break
        rows.append(list(result.get_row_data()))
    _check_error(result)
    return rows, fields


def _fetch_frame(func, args: tuple, kwargs: dict) -> pd.DataFrame:
    """把一次完整的 BaoStock 查询结果转成 DataFrame。"""
    rows, fields = _fetch_rows(func, args, kwargs)
    if not fields:
        if rows:
            raise _BsQueryError("返回了数据但缺少字段名")
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=fields)


def bs_query(method: str, *args, **kwargs) -> pd.DataFrame:
    """统一的 BaoStock 查询封装（§2.4 B1–B6）。

    任何网络错误、超时或非 0 错误码都按失败处理：登出 → 重新登录 → 1s/2s/4s 退避重试，
    最多 ``config.BS_RETRIES`` 次；仍失败抛出 ``DataSourceError``，绝不返回空结果。
    """
    func = _bs_method(method)
    conn = _BS
    every = int(config.BS_RELOGIN_EVERY)
    retries = int(config.BS_RETRIES)
    last_error = ""
    with conn.lock:
        for attempt in range(retries + 1):
            if attempt == 0:
                conn.ensure_login()
            else:
                _sleep(_BS_BACKOFF_BASE * (2 ** (attempt - 1)))
                conn.relogin(f"{method} 重试（{last_error}）")
            conn.throttle()
            conn.stats.requests += 1
            try:
                frame = _fetch_frame(func, args, kwargs)
            except Exception as exc:  # noqa: BLE001 - 任何异常都按请求失败处理（B4）
                last_error = _short_error(exc)
                logger.warning("BaoStock %s 第 %d 次请求失败：%s", method, attempt + 1, last_error)
                conn.logout()
                continue
            if every > 0 and conn.stats.requests % every == 0:
                try:
                    conn.relogin(f"每 {every} 次请求主动重新登录")
                except DataSourceError as exc:  # 主动重新登录失败不丢弃已取得的结果
                    logger.warning("BaoStock 主动重新登录失败：%s", _short_error(exc))
            return frame
    raise DataSourceError(f"BaoStock {method} 连续 {retries + 1} 次失败：{last_error}")


# ---------------------------------------------------------------------------
# 股票代码工具（§3.1）
# ---------------------------------------------------------------------------


def is_main_board(code: int | str) -> bool:
    """是否为主板代码：600/601/603/605（沪）或 000/001/002/003（深）。"""
    text = str(code).strip().split(".")[-1].zfill(6)
    return text[:3] in MAIN_BOARD_PREFIXES


def parse_bs_code(bs_code: str) -> int:
    """'sh.600000' → 600000；格式非法时抛 ValueError。"""
    text = str(bs_code).strip().lower()
    parts = text.split(".")
    if len(parts) != 2 or parts[0] not in ("sh", "sz", "bj") or not parts[1].isdigit():
        raise ValueError(f"非法的 BaoStock 代码：{bs_code!r}")
    return int(parts[1])


def to_bs_code(code: int) -> str:
    """600000 → 'sh.600000'；000001 → 'sz.000001'。"""
    text = f"{int(code):06d}"
    if text.startswith("6") or text.startswith("900"):
        return f"sh.{text}"
    if text.startswith(("0", "3")) or text.startswith("200"):
        return f"sz.{text}"
    return f"bj.{text}"


# ---------------------------------------------------------------------------
# 交易日历（§2.3、§3.2）
# ---------------------------------------------------------------------------

CALENDAR_SCHEMA = pa.schema([pa.field("date", pa.int32()), pa.field("is_open", pa.int8())])


@dataclass
class Calendar:
    """交易日历：``dates`` 为升序交易日（int32 yyyymmdd）。

    - ``is_open(d)``：d 是否交易日；
    - ``prev_open(d)`` / ``next_open(d)``：严格早于 / 晚于 d 的最近交易日；
    - ``nth_back(d, n)``：从 d 起（d 为交易日则含 d，否则取 d 之前最近交易日）往回数
      n 个交易日，n=0 返回该日，n=1 返回它的前一个交易日。
    """

    dates: np.ndarray
    covers_until: int = 0  # 日历覆盖到的最后自然日（yyyymmdd）
    source: str = ""
    all_dates: np.ndarray | None = None  # 数据源返回的全部自然日（用于持久化 is_open=0 的行）
    assumed_from: int = 0  # 外推的"暂定交易日"起点（0 = 没有外推，全部由数据源确认）

    def __post_init__(self) -> None:
        self.dates = np.unique(np.asarray(self.dates, dtype=np.int32))
        if self.all_dates is not None:
            self.all_dates = np.unique(np.asarray(self.all_dates, dtype=np.int32))

    def is_open(self, day: int) -> bool:
        """``day`` 是否交易日。"""
        idx = int(np.searchsorted(self.dates, int(day), side="left"))
        return idx < self.dates.size and int(self.dates[idx]) == int(day)

    def prev_open(self, day: int) -> int:
        """严格早于 ``day`` 的最近交易日：跨周末/长假都跳到最后一个交易日。"""
        idx = int(np.searchsorted(self.dates, int(day), side="left")) - 1
        if idx < 0:
            raise DataSourceError(f"交易日历中找不到 {day} 之前的交易日（最早 {self._first()}）")
        return int(self.dates[idx])

    def next_open(self, day: int) -> int:
        """严格晚于 ``day`` 的最近交易日。"""
        idx = int(np.searchsorted(self.dates, int(day), side="right"))
        if idx >= self.dates.size:
            raise DataSourceError(f"交易日历中找不到 {day} 之后的交易日（最晚 {self._last()}）")
        return int(self.dates[idx])

    def nth_back(self, day: int, n: int) -> int:
        """从 ``day`` 往回数第 n 个交易日（含 day，n=0 即 day 或 day 之前最近的交易日）。"""
        if n < 0:
            raise ValueError(f"n 必须 ≥ 0：{n}")
        idx = int(np.searchsorted(self.dates, int(day), side="right")) - 1 - int(n)
        if idx < 0:
            raise DataSourceError(f"交易日历不足以从 {day} 往回数 {n} 个交易日（最早 {self._first()}）")
        return int(self.dates[idx])

    def _first(self) -> int:
        return int(self.dates[0]) if self.dates.size else 0

    def _last(self) -> int:
        return int(self.dates[-1]) if self.dates.size else 0


def _extend_calendar_forward(today: int, dates: np.ndarray, flags: np.ndarray) -> tuple[np.ndarray, np.ndarray, int]:
    """数据源只返回到当年年底时，把日历向后外推到 ``today + _CALENDAR_FORWARD_DAYS``（§3.2）。

    外推规则：周一到周五开市，排除固定节假日（`_CALENDAR_FIXED_HOLIDAYS`）；返回
    ``(全部自然日, is_open 标记, 首个外推日期)``。有外推时第三个返回值 > 0，数据源发布真实日历后会被覆盖。
    """
    raw_dates = np.unique(np.asarray(dates, dtype=np.int32))
    if raw_dates.size == 0:
        return raw_dates, np.zeros(0, dtype=np.int8), 0
    last = int(raw_dates.max())
    target = _shift_days(int(today), int(_CALENDAR_FORWARD_DAYS))
    if last >= target:
        return raw_dates, np.asarray(flags, dtype=np.int8), 0
    open_set = {int(d) for d, f in zip(raw_dates.tolist(), np.asarray(flags).astype(int).tolist()) if f == 1}
    extra_dates: list[int] = []
    extra_open: set[int] = set()
    day = _shift_days(last, 1)
    while day <= target:
        extra_dates.append(day)
        weekday = datetime.strptime(str(day), "%Y%m%d").weekday()
        if weekday < 5 and (day // 100 % 100, day % 100) not in _CALENDAR_FIXED_HOLIDAYS:
            extra_open.add(day)
        day = _shift_days(day, 1)
    all_dates = np.unique(np.concatenate([raw_dates, np.asarray(extra_dates, dtype=np.int32)]))
    open_days = np.asarray(sorted(open_set | extra_open), dtype=np.int32)
    new_flags = np.isin(all_dates, open_days).astype(np.int8)
    return all_dates, new_flags, _shift_days(last, 1)


def _fetch_calendar_baostock(today: int) -> Calendar:
    """BaoStock query_trade_dates：返回区间内每个自然日的 is_trading_day 标记。

    数据源只返回到当年年底（跨年休市安排未发布）时，向后外推"暂定交易日"到 today + 30 个自然日
    （见 ``_extend_calendar_forward``；``Calendar.assumed_from`` 记录外推起点）。
    """
    start = _shift_days(today, -_CALENDAR_HISTORY_DAYS)
    end = _shift_days(today, _CALENDAR_FORWARD_DAYS)
    with bs_session():
        frame = bs_query("query_trade_dates", start_date=_fmt_date(start), end_date=_fmt_date(end))
    if frame.empty:
        raise DataSourceError("query_trade_dates 返回空结果")
    dates = frame["calendar_date"].map(_parse_int_date).to_numpy(dtype=np.int32)
    flags = pd.to_numeric(frame["is_trading_day"], errors="coerce").fillna(0).to_numpy()
    open_days = dates[flags.astype(int) == 1]
    if open_days.size == 0:
        raise DataSourceError("query_trade_dates 没有交易日")
    all_dates, open_flags, assumed_from = _extend_calendar_forward(int(today), dates, flags)
    return Calendar(
        dates=all_dates[open_flags == 1],
        covers_until=int(all_dates.max()),
        source="baostock+assumed" if assumed_from else "baostock",
        all_dates=all_dates,
        assumed_from=int(assumed_from),
    )


def _akshare():
    """延迟导入 akshare（导入耗时较长，且测试需要替换）。"""
    import akshare as ak

    return ak


def _fetch_calendar_sina(today: int) -> Calendar:
    """AKShare tool_trade_date_hist_sina：返回历史全部交易日。"""
    raw = _akshare().tool_trade_date_hist_sina()
    if raw is None or len(raw) == 0:
        raise DataSourceError("tool_trade_date_hist_sina 返回空结果")
    column = "trade_date" if "trade_date" in raw.columns else raw.columns[0]
    days = raw[column].map(_parse_int_date).to_numpy(dtype=np.int32)
    days = np.unique(days[days > 0])
    if days.size == 0:
        raise DataSourceError("tool_trade_date_hist_sina 没有有效交易日")
    return Calendar(dates=days, covers_until=int(days.max()), source="sina")


def _save_calendar(cal: Calendar) -> None:
    """把交易日历原子写入 calendar.parquet（元数据里保存 covers_until / source）。"""
    all_dates = cal.all_dates if cal.all_dates is not None else cal.dates
    is_open = np.fromiter(
        (1 if cal.is_open(int(d)) else 0 for d in all_dates), dtype=np.int8, count=len(all_dates)
    )
    table = pa.table({"date": pa.array(all_dates, pa.int32()), "is_open": pa.array(is_open, pa.int8())})
    table = table.cast(CALENDAR_SCHEMA).replace_schema_metadata(
        {
            "covers_until": str(int(cal.covers_until)),
            "source": str(cal.source),
            "assumed_from": str(int(cal.assumed_from)),
        }
    )
    _write_atomic(table, config.PATHS.calendar_file)


def _load_calendar() -> Calendar | None:
    """读取本地日历缓存；文件不存在或损坏时返回 None。"""
    path = config.PATHS.calendar_file
    if not path.exists():
        return None
    try:
        table = pq.read_table(path)
        days = table.column("date").to_numpy(zero_copy_only=False).astype(np.int32)
        flags = table.column("is_open").to_numpy(zero_copy_only=False)
        meta = {k.decode(): v.decode() for k, v in (table.schema.metadata or {}).items()}
    except Exception as exc:  # noqa: BLE001 - 缓存损坏按“没有缓存”处理
        logger.warning("读取交易日历缓存失败：%s", _short_error(exc))
        return None
    open_days = days[flags.astype(int) == 1]
    if open_days.size == 0:
        return None
    covers_until = int(meta.get("covers_until", int(days.max())))
    assumed_from = int(meta.get("assumed_from", 0) or 0)
    return Calendar(
        dates=open_days, covers_until=covers_until, source=meta.get("source", "cache"), all_dates=days,
        assumed_from=assumed_from,
    )


def is_assumed_trading_day(cal: Calendar | None, day: int) -> bool:
    """``day`` 是否属于外推的"暂定交易日"（日历数据源还没有覆盖到这一天）。"""
    if cal is None:
        return False
    return bool(int(getattr(cal, "assumed_from", 0) or 0)) and int(day) >= int(cal.assumed_from)


def is_no_market_today(exc: BaseException | None) -> bool:
    """异常是否表示"今天没有行情"（快照时间戳不是今天 / 疑似旧数据）。

    用于在"外推的暂定交易日"上区分休市（安静退出）与真正的故障（告警）。
    """
    if exc is None:
        return False
    text = str(exc)
    return any(key in text for key in ("时间戳不是", "疑似旧数据"))


def get_calendar(refresh: bool = True) -> Calendar:
    """获取交易日历（§2.3）：BaoStock → AKShare 新浪 → 本地缓存。

    每次调用都尝试刷新；刷新成功则覆盖缓存。只剩缓存时记录警告，
    缓存覆盖不到今天（covers_until < 今天）时抛出 ``DataSourceError``。
    """
    today = _today()
    if refresh:
        for name, fetcher in (("baostock", _fetch_calendar_baostock), ("sina", _fetch_calendar_sina)):
            try:
                cal = fetcher(today)
            except Exception as exc:  # noqa: BLE001 - 两种数据源都失败时回退到缓存
                logger.warning("交易日历刷新失败（%s）：%s", name, _short_error(exc))
                continue
            _save_calendar(cal)
            logger.info(
                "交易日历已刷新（来源 %s，交易日 %d 个，覆盖到 %d）", cal.source, cal.dates.size, cal.covers_until
            )
            return cal
    cached = _load_calendar()
    if cached is None:
        raise DataSourceError("交易日历不可用：所有数据源都失败，且没有本地缓存")
    logger.warning(
        "交易日历使用本地缓存（来源 %s，交易日 %d 个，覆盖到 %d）",
        cached.source,
        cached.dates.size,
        cached.covers_until,
    )
    if cached.covers_until < today:
        raise DataSourceError(f"交易日历缓存只覆盖到 {cached.covers_until}，未覆盖今天 {today}")
    return cached


# ---------------------------------------------------------------------------
# 股票元数据（§2.3、§3.2）
# ---------------------------------------------------------------------------

META_SCHEMA = pa.schema(
    [
        pa.field("code", pa.int32()),
        pa.field("name", pa.string()),
        pa.field("ipo_date", pa.int32()),
        pa.field("out_date", pa.int32()),
        pa.field("updated", pa.int32()),
    ]
)


def _normalize_meta(raw: pd.DataFrame, updated: int) -> pd.DataFrame:
    """把 query_stock_basic 的原始结果转成 meta 表结构（只保留主板股票，含已退市）。"""
    required = ["code", "code_name", "ipoDate", "outDate"]
    missing = [c for c in required if c not in raw.columns]
    if missing:
        raise DataSourceError(f"query_stock_basic 缺少列：{missing}")
    frame = raw.copy()
    if "type" in frame.columns:  # type == '1' 表示股票
        frame = frame[frame["type"].astype(str).str.strip() == "1"]
    codes = frame["code"].map(parse_bs_code)
    keep = codes.map(is_main_board).to_numpy(dtype=bool)
    frame = frame.loc[keep]
    codes = codes.loc[keep]
    if frame.empty:
        raise DataSourceError("query_stock_basic 没有主板股票")
    out = pd.DataFrame(
        {
            "code": codes.to_numpy(dtype=np.int32),
            "name": frame["code_name"].astype(str).str.strip().to_numpy(),
            "ipo_date": frame["ipoDate"].map(_parse_int_date).to_numpy(dtype=np.int32),
            "out_date": frame["outDate"].map(_parse_int_date).to_numpy(dtype=np.int32),
            "updated": np.full(len(frame), int(updated), dtype=np.int32),
        }
    )
    out = out.sort_values("code", kind="stable").drop_duplicates("code", keep="last").reset_index(drop=True)
    return out


def _meta_to_table(meta: pd.DataFrame) -> pa.Table:
    """DataFrame → META_SCHEMA 表。"""
    table = pa.table(
        {
            "code": pa.array(pd.to_numeric(meta["code"]).to_numpy(np.int64), pa.int32()),
            "name": pa.array(meta["name"].astype(str).to_list(), pa.string()),
            "ipo_date": pa.array(pd.to_numeric(meta["ipo_date"]).to_numpy(np.int64), pa.int32()),
            "out_date": pa.array(pd.to_numeric(meta["out_date"]).to_numpy(np.int64), pa.int32()),
            "updated": pa.array(pd.to_numeric(meta["updated"]).to_numpy(np.int64), pa.int32()),
        }
    )
    return table.cast(META_SCHEMA)


def _meta_from_table(table: pa.Table) -> pd.DataFrame:
    """META_SCHEMA 表 → DataFrame（带标准 dtype）。"""
    frame = table.to_pandas()
    frame = frame.loc[:, ["code", "name", "ipo_date", "out_date", "updated"]]
    return frame


def _load_meta() -> pd.DataFrame | None:
    """读取本地 meta.parquet；不存在或损坏时返回 None。"""
    path = config.PATHS.meta_file
    if not path.exists():
        return None
    try:
        table = pq.read_table(path)
        if not set(META_SCHEMA.names).issubset(set(table.schema.names)):
            raise ValueError("meta.parquet 列不完整")
        return _meta_from_table(table)
    except Exception as exc:  # noqa: BLE001 - 缓存损坏按“没有缓存”处理
        logger.warning("读取股票元数据缓存失败：%s", _short_error(exc))
        return None


def refresh_meta_safe() -> pd.DataFrame:
    """刷新 meta.parquet（含已退市股票）；失败时返回缓存并记录警告（§2.3）。"""
    today = _today()
    try:
        with bs_session():
            raw = bs_query("query_stock_basic")
        meta = _normalize_meta(raw, today)
        _write_atomic(_meta_to_table(meta), config.PATHS.meta_file)
    except Exception as exc:  # noqa: BLE001 - 刷新失败回退到缓存
        logger.warning("刷新股票元数据失败：%s", _short_error(exc))
        cached = _load_meta()
        if cached is None:
            raise DataSourceError("股票元数据不可用：刷新失败且没有本地缓存") from exc
        logger.warning("股票元数据使用本地缓存（%d 只，更新日期 %s）", len(cached), _cache_updated(cached))
        return cached
    n_delisted = int((meta["out_date"] > 0).sum())
    logger.info("股票元数据已刷新：主板 %d 只（其中已退市 %d 只）", len(meta), n_delisted)
    return meta


def _cache_updated(meta: pd.DataFrame) -> int:
    """缓存元数据的更新日期（无数据时返回 0）。"""
    return int(meta["updated"].max()) if len(meta) else 0


# ---------------------------------------------------------------------------
# 共享数据契约（§3.7、§8）
# ---------------------------------------------------------------------------


@dataclass
class Panel:
    """T×N 宽表面板（§3.7）。价格类为 float32，复权因子 float64，涨跌停/复权/ST 按列存。"""

    dates: np.ndarray  # (T,) int32
    codes: np.ndarray  # (N,) int32
    open: np.ndarray  # (T, N) float32 后复权 P^h
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray  # 复权成交量 V^h，float32
    amount: np.ndarray  # 元，float32
    g: np.ndarray  # (T, N) float64 累计复权因子 G
    close_raw: np.ndarray  # (T, N) int32 分
    preclose_raw: np.ndarray  # (T, N) int32 分
    lim: np.ndarray  # (T, N) uint8 涨跌停位标志（§3.7）
    traded: np.ndarray  # (T, N) bool
    is_st: np.ndarray  # (T, N) bool
    listed_days: np.ndarray  # (T, N) int16
    turn: np.ndarray | None = None  # (T, N) float32 换手率 %（T21；data/extras.parquet，缺失为 None）
    industry: np.ndarray | None = None  # (N,) int16 行业编号（-1 = 未知；T21，当前快照）


@dataclass
class UpdateReport:
    """每日更新结果（§8；由 T07 的 daily_update 返回）。"""

    date: int
    source: str
    rows_added: int = 0
    n_stocks: int = 0
    ex_events: list[tuple[int, float]] = field(default_factory=list)
    resumed: list[int] = field(default_factory=list)
    repaired: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parquet 存储层（§3.2、§3.8）
# ---------------------------------------------------------------------------

SCHEMA = pa.schema(
    [
        pa.field("code", pa.int32()),
        pa.field("date", pa.int32()),
        pa.field("open", pa.int32()),
        pa.field("high", pa.int32()),
        pa.field("low", pa.int32()),
        pa.field("close", pa.int32()),
        pa.field("preclose", pa.int32()),
        pa.field("volume", pa.int64()),
        pa.field("amount", pa.int64()),
        pa.field("is_st", pa.int8()),
    ]
)

PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "preclose")
GBASE_SCHEMA = pa.schema([pa.field("code", pa.int32()), pa.field("g_base", pa.float64())])

# §3.2 写入参数；文件超过 MAX_FILE_MB 时 5 个价格列改用 DELTA_BINARY_PACKED（关闭字典编码）
_WRITE_PARAMS: dict = {"compression": "zstd", "compression_level": 9, "row_group_size": 262144}
_COLUMN_ENCODING_DELTA: dict = {col: "DELTA_BINARY_PACKED" for col in PRICE_COLUMNS}
_BAR_REQUIRED: tuple[str, ...] = (
    "code",
    "date",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
)


def _write_atomic(table: pa.Table, path: Path, *, backup: bool = False) -> Path:
    """原子写入：先写 ``<name>.tmp``，可选把旧文件改名 ``.bak``，再 ``os.replace``。

    写入失败时删除 tmp，原文件保持不变。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        pq.write_table(table, tmp, **_WRITE_PARAMS)
        if backup and path.exists():
            os.replace(path, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _as_daily(table: pa.Table) -> pa.Table:
    """校验列名并转换为 SCHEMA（列名不一致或无法转换时抛 ValueError）。"""
    if not isinstance(table, pa.Table):
        raise TypeError(f"需要 pyarrow.Table，收到 {type(table).__name__}")
    if table.schema.names != SCHEMA.names:
        raise ValueError(f"列不匹配：期望 {SCHEMA.names}，收到 {table.schema.names}")
    if table.schema.equals(SCHEMA):
        return table
    return table.cast(SCHEMA)


def _daily_kwargs(delta: bool) -> dict:
    """daily.parquet 的写入参数；``delta=True`` 时价格列用 DELTA_BINARY_PACKED。"""
    params = dict(_WRITE_PARAMS)
    if delta:
        params["column_encoding"] = dict(_COLUMN_ENCODING_DELTA)
        params["use_dictionary"] = [name for name in SCHEMA.names if name not in PRICE_COLUMNS]
    return params


def write_daily(table: pa.Table, *, delta: bool | None = None) -> Path:
    """原子写入 daily.parquet（§3.2）：先写 tmp，旧文件改名 .bak，再 os.replace。

    ``delta=None``（默认）表示自动判断：tmp 超过 ``config.STRATEGY.MAX_FILE_MB``
    时改用 DELTA 编码重写 tmp；``delta=True/False`` 可强制开关（供基准对比测试）。
    """
    table = _as_daily(table)
    path = config.PATHS.daily_file
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    limit_bytes = config.STRATEGY.MAX_FILE_MB * 1024 * 1024
    try:
        pq.write_table(table, tmp, **_daily_kwargs(bool(delta)))
        if delta is None and tmp.stat().st_size > limit_bytes:
            logger.info("daily.parquet 超过 %.0fMB，价格列改用 DELTA 编码重写", config.STRATEGY.MAX_FILE_MB)
            pq.write_table(table, tmp, **_daily_kwargs(True))
        if path.exists():
            os.replace(path, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def read_daily(
    columns: list[str] | None = None,
    date_from: int | None = None,
    date_to: int | None = None,
) -> pa.Table:
    """读取 daily.parquet：pyarrow 列裁剪 + 日期过滤；文件不存在时抛 DataSourceError。"""
    path = config.PATHS.daily_file
    if not path.exists():
        raise DataSourceError(f"数据文件不存在：{path.name}（请先执行冷启动）")
    cols = list(columns) if columns is not None else None
    if cols is not None:
        unknown = [c for c in cols if c not in SCHEMA.names]
        if unknown:
            raise ValueError(f"未知列：{unknown}")
    filters: list[tuple[str, str, int]] = []
    if date_from is not None:
        filters.append(("date", ">=", int(date_from)))
    if date_to is not None:
        filters.append(("date", "<=", int(date_to)))
    table = pq.read_table(path, columns=cols, filters=filters or None)
    return table


def upsert(base: pa.Table, new: pa.Table) -> pa.Table:
    """按 (code, date) 去重合并，新数据优先，结果按 (code, date) 升序（§3.2）。

    只用 pyarrow + numpy：稳定排序后保留每个主键的最后一行（``new`` 的行排在 ``base`` 之后）。
    """
    base = _as_daily(base)
    new = _as_daily(new)
    if new.num_rows == 0:
        return base
    merged = new if base.num_rows == 0 else pa.concat_tables([base, new])
    n = merged.num_rows
    codes = merged.column("code").to_numpy(zero_copy_only=False)
    dates = merged.column("date").to_numpy(zero_copy_only=False)
    order = np.lexsort((np.arange(n), dates, codes))  # 主键升序；同一主键内保持 base 在前、new 在后
    sorted_codes = codes[order]
    sorted_dates = dates[order]
    keep = np.empty(n, dtype=bool)
    keep[-1] = True
    if n > 1:
        keep[:-1] = (sorted_codes[:-1] != sorted_codes[1:]) | (sorted_dates[:-1] != sorted_dates[1:])
    return merged.take(pa.array(order[keep], type=pa.int64()))


def prune(table: pa.Table, min_date: int) -> pa.Table:
    """只保留 ``date >= min_date`` 的行（删除过期数据）。"""
    table = _as_daily(table)
    mask = pc.greater_equal(table.column("date"), pa.scalar(int(min_date), pa.int32()))
    return table.filter(mask)


def _last_per_code(codes: np.ndarray, dates: np.ndarray) -> np.ndarray:
    """返回每只代码最后一行（按 date 最大）在原数组中的下标。"""
    order = np.lexsort((dates, codes))
    sorted_codes = codes[order]
    last = np.empty(order.size, dtype=bool)
    last[-1] = True
    if order.size > 1:
        last[:-1] = sorted_codes[:-1] != sorted_codes[1:]
    return order[last]


def _empty_last_rows() -> pd.DataFrame:
    """空的 last_rows 结果（列与 dtype 固定）。"""
    return pd.DataFrame(
        {
            "code": pd.Series([], dtype="int32"),
            "date": pd.Series([], dtype="int32"),
            "close": pd.Series([], dtype="int32"),
            "volume": pd.Series([], dtype="int64"),
        }
    )


_SCAN_BATCH_ROWS: int = 16384  # 流式扫描 daily.parquet 的批大小（单线程；小批 + 释放内存池，峰值不随文件增大）


def _iter_file_batches(path: Path, columns: list[str] | None = None):
    """按小批单线程流式读取 daily.parquet，用于控制内存峰值（``columns=None`` 时转为 SCHEMA 表）。

    每批之后把 Arrow 内存池中已释放的页还给操作系统：否则内存池只增不减，峰值会随行数上涨。
    """
    reader = pq.ParquetFile(path)
    try:
        for group in range(reader.num_row_groups):
            for batch in reader.iter_batches(
                batch_size=_SCAN_BATCH_ROWS, row_groups=[group], columns=columns, use_threads=False
            ):
                table = pa.Table.from_batches([batch])
                yield table if columns is not None else table.cast(SCHEMA)
                del table, batch
            _release_arrow_memory()
    finally:
        reader.close()


def _oldest_date(path: Path) -> int | None:
    """daily.parquet 的最早日期（读行组统计信息，不加载数据）；统计缺失时返回 None。"""
    metadata = pq.ParquetFile(path).metadata
    index = SCHEMA.get_field_index("date")
    best: int | None = None
    for i in range(metadata.num_row_groups):
        stats = metadata.row_group(i).column(index).statistics
        if stats is not None and stats.has_min_max:
            value = int(stats.min)
            best = value if best is None else min(best, value)
    return best


def _release_arrow_memory() -> None:
    """把 Arrow 内存池中已释放的页还给操作系统（否则 RSS 只增不减，影响内存验收）。"""
    try:
        pa.default_memory_pool().release_unused()
    except Exception:  # noqa: BLE001 - 释放失败不影响功能
        logger.debug("Arrow 内存池释放失败", exc_info=True)


def trim_memory() -> None:
    """回收 Python 引用并让 glibc 把空闲堆页还给操作系统（Linux 的 ``malloc_trim``；其他平台无操作）。

    宽表/特征分阶段分配时会留下已释放但仍驻留的堆页；在分阶段之间调用可以把后续阶段的峰值压下来
    （T04-1 / T12-1 的内存验收）。
    """
    _release_arrow_memory()
    try:
        import gc

        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 - 非 Linux 平台没有 malloc_trim
        pass


def _update_latest(latest: dict[int, tuple[int, int, int]], codes, dates, close, volume) -> None:
    """把一批行按代码归并进 ``latest``（同一代码保留日期更大的那一行）。"""
    if codes.size == 0:
        return
    if codes.size > 1 and np.any(codes[1:] < codes[:-1]):  # 未按 code 排序：逐行更新
        for code, day, close_c, vol in zip(codes.tolist(), dates.tolist(), close.tolist(), volume.tolist()):
            prev = latest.get(code)
            if prev is None or day >= prev[0]:
                latest[code] = (day, close_c, vol)
        return
    ends = np.flatnonzero(np.r_[codes[1:] != codes[:-1], True])
    for idx in ends:
        code = int(codes[idx])
        prev = latest.get(code)
        if prev is None or int(dates[idx]) >= prev[0]:
            latest[code] = (int(dates[idx]), int(close[idx]), int(volume[idx]))


def last_rows(before: int | None = None) -> pd.DataFrame:
    """每只股票最后一行的 code、date、close、volume（供快照校验与缺口判断使用）。

    ``before`` 不为 None 时只考虑 ``date < before`` 的行（同一天 ``--force`` 重跑时看今天之前的状态）。
    按行组分块流式读取（每块约 11MB），内存与股票数成正比而不是行数。
    """
    date_to = None if before is None else int(before) - 1
    path = config.PATHS.daily_file
    if not path.exists():
        raise DataSourceError(f"数据文件不存在：{path.name}（请先执行冷启动）")
    latest: dict[int, tuple[int, int, int]] = {}
    for table in _iter_file_batches(path, ["code", "date", "close", "volume"]):
        codes = table.column("code").to_numpy(zero_copy_only=False)
        dates = table.column("date").to_numpy(zero_copy_only=False)
        close = table.column("close").to_numpy(zero_copy_only=False)
        volume = table.column("volume").to_numpy(zero_copy_only=False)
        if date_to is not None:
            keep = dates <= date_to
            codes, dates, close, volume = codes[keep], dates[keep], close[keep], volume[keep]
        _update_latest(latest, codes, dates, close, volume)
    _release_arrow_memory()
    if not latest:
        return _empty_last_rows()
    ordered = sorted(latest.items())
    return pd.DataFrame(
        {
            "code": np.array([code for code, _ in ordered], dtype=np.int32),
            "date": np.array([item[0] for _, item in ordered], dtype=np.int32),
            "close": np.array([item[1] for _, item in ordered], dtype=np.int32),
            "volume": np.array([item[2] for _, item in ordered], dtype=np.int64),
        }
    )


def _to_cents(values: np.ndarray) -> np.ndarray:
    """元 → 分：四舍五入（半入），加 1e-6 分噪声吸收 10.005 这类浮点误差（N4）。"""
    return np.floor(values * 100.0 + 0.5 + 1e-6).astype(np.int64)


def _round_half_up(values: np.ndarray) -> np.ndarray:
    """非负数值四舍五入为 int64（不用 np.rint 的银行家舍入）。"""
    return np.floor(values + 0.5).astype(np.int64)


def normalize_bars(df: pd.DataFrame) -> pa.Table:
    """把以元为单位的标准列 DataFrame 转成 SCHEMA 表（§3.2）。

    要求列：code、date、open、high、low、close、preclose、volume、amount（is_st 可选，默认 0）。
    价格为元（float）→ 分（int32，四舍五入）；volume 为股（int64）；amount 为元（int64 取整）。
    缺失或非数值的必需字段抛出 ``DataIntegrityError``。
    """
    missing = [c for c in _BAR_REQUIRED if c not in df.columns]
    if missing:
        raise DataIntegrityError(f"缺少标准列：{missing}")
    n = len(df)
    if n == 0:
        return pa.table({name: pa.array([], type=SCHEMA.field(name).type) for name in SCHEMA.names})
    codes = pd.to_numeric(df["code"], errors="raise").to_numpy(dtype=np.int64)
    dates = pd.to_numeric(df["date"], errors="raise").to_numpy(dtype=np.int64)
    prices = {col: pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=np.float64) for col in PRICE_COLUMNS}
    volume = pd.to_numeric(df["volume"], errors="coerce").to_numpy(dtype=np.float64)
    amount = pd.to_numeric(df["amount"], errors="coerce").to_numpy(dtype=np.float64)
    bad = np.zeros(n, dtype=bool)
    for arr in (*prices.values(), volume, amount):
        bad |= ~np.isfinite(arr)
    if bad.any():
        raise DataIntegrityError(f"存在 {int(bad.sum())} 行缺失或非数值的价格/成交数据")
    if "is_st" in df.columns:
        is_st = (pd.to_numeric(df["is_st"], errors="coerce").fillna(0).to_numpy() != 0).astype(np.int8)
    else:
        is_st = np.zeros(n, dtype=np.int8)
    table = pa.table(
        {
            "code": pa.array(codes, pa.int32()),
            "date": pa.array(dates, pa.int32()),
            "open": pa.array(_to_cents(prices["open"]), pa.int32()),
            "high": pa.array(_to_cents(prices["high"]), pa.int32()),
            "low": pa.array(_to_cents(prices["low"]), pa.int32()),
            "close": pa.array(_to_cents(prices["close"]), pa.int32()),
            "preclose": pa.array(_to_cents(prices["preclose"]), pa.int32()),
            "volume": pa.array(_round_half_up(volume), pa.int64()),
            "amount": pa.array(_round_half_up(amount), pa.int64()),
            "is_st": pa.array(is_st, pa.int8()),
        }
    )
    return _sort_daily(table.cast(SCHEMA))


def _sort_daily(table: pa.Table) -> pa.Table:
    """按 (code, date) 升序、同主键保持原顺序（稳定）排序。"""
    if table.num_rows <= 1:
        return table
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    order = np.lexsort((np.arange(table.num_rows), dates, codes))
    return table.take(pa.array(order, type=pa.int64()))


def read_gbase() -> pd.DataFrame:
    """读取 g_base.parquet（code:int32, g_base:float64）；文件不存在时返回空表。"""
    path = config.PATHS.gbase_file
    if not path.exists():
        return pd.DataFrame({"code": pd.Series([], dtype="int32"), "g_base": pd.Series([], dtype="float64")})
    table = pq.read_table(path)
    if table.schema.names != GBASE_SCHEMA.names:
        raise DataSourceError(f"g_base.parquet 列不匹配：{table.schema.names}")
    return table.to_pandas().astype({"code": "int32", "g_base": "float64"})


def write_gbase(df: pd.DataFrame) -> Path:
    """原子写入 g_base.parquet（code:int32, g_base:float64），按 code 升序。"""
    if not isinstance(df, pd.DataFrame) or not {"code", "g_base"}.issubset(df.columns):
        raise ValueError("write_gbase 需要包含 code、g_base 两列的 DataFrame")
    frame = df.loc[:, ["code", "g_base"]].copy()
    frame["code"] = pd.to_numeric(frame["code"], errors="raise").astype(np.int64)
    frame["g_base"] = pd.to_numeric(frame["g_base"], errors="raise").astype(np.float64)
    frame = frame.sort_values("code", kind="stable").reset_index(drop=True)
    table = pa.table(
        {
            "code": pa.array(frame["code"].to_numpy(), pa.int32()),
            "g_base": pa.array(frame["g_base"].to_numpy(), pa.float64()),
        }
    ).cast(GBASE_SCHEMA)
    return _write_atomic(table, config.PATHS.gbase_file)


# ---------------------------------------------------------------------------
# 复权推导与面板加载（§3.3、§3.7；T04）
# ---------------------------------------------------------------------------

G_ANOMALY_MIN: float = 0.999  # §3.3：r < 0.999（参考价高于前收盘）视为数据异常
G_ANOMALY_MAX: float = 11.0  # §3.3：r > 11 视为数据异常
_LIM_YIZI_UP: int = 0b00001
_LIM_YIZI_DOWN: int = 0b00010
_LIM_CLOSE_UP: int = 0b00100
_LIM_CLOSE_DOWN: int = 0b01000
_LIM_TOUCH_UP: int = 0b10000
_PANEL_OHLC: tuple[str, ...] = ("open", "high", "low", "close")
_PANEL_OTHER_COLUMNS: tuple[str, ...] = (
    "code",
    "date",
    "open",
    "high",
    "low",
    "volume",
    "amount",
    "is_st",
)


def _code_runs(codes: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """按 code 分组的下标区间：返回 (starts, ends)。要求 codes 非递减（按 code 升序）。"""
    arr = np.asarray(codes)
    if arr.size == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    if arr.size > 1 and np.any(arr[1:] < arr[:-1]):
        raise ValueError("行必须按 code 升序排列（同一 code 内按 date 升序）")
    starts = np.flatnonzero(np.r_[True, arr[1:] != arr[:-1]])
    ends = np.r_[starts[1:], arr.size]
    return starts.astype(np.int64), ends.astype(np.int64)


def _gbase_array(codes: np.ndarray, g_base) -> np.ndarray:
    """把 g_base（dict / Series / DataFrame / 数组 / 标量 / None）解析成与 codes 对应的 float64。"""
    n = codes.size
    if g_base is None:
        return np.ones(n, dtype=np.float64)
    if isinstance(g_base, pd.DataFrame):
        if len(g_base) == 0:
            return np.ones(n, dtype=np.float64)
        mapping = dict(zip(g_base["code"].astype(np.int64), g_base["g_base"].astype(np.float64)))
        return np.array([float(mapping.get(int(c), 1.0)) for c in codes], dtype=np.float64)
    if isinstance(g_base, pd.Series):
        mapping = {int(k): float(v) for k, v in g_base.items()}
        return np.array([mapping.get(int(c), 1.0) for c in codes], dtype=np.float64)
    if isinstance(g_base, dict):
        return np.array([float(g_base.get(int(c), 1.0)) for c in codes], dtype=np.float64)
    arr = np.asarray(g_base, dtype=np.float64)
    if arr.ndim == 0:
        return np.full(n, float(arr), dtype=np.float64)
    if arr.ndim == 1 and arr.size == n:
        return arr.astype(np.float64, copy=True)
    raise ValueError("g_base 必须是 dict / Series / DataFrame / 与 codes 等长的数组 / 标量 / None")


def _ex_ratios(codes: np.ndarray, close: np.ndarray, preclose: np.ndarray) -> np.ndarray:
    """每行的除权比例 r_s = close_{s-1} / preclose_s（§3.3）。

    每组（同一 code）的第一行没有前收盘，取 1；preclose ≤ 0 或缺失时也取 1（不做调整）。
    """
    n = codes.size
    ratio = np.ones(n, dtype=np.float64)
    if n < 2:
        return ratio
    prev_close = close[:-1]
    pre = preclose[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = prev_close / pre
    ok = (pre > 0) & (prev_close > 0) & np.isfinite(raw)
    ok &= codes[1:] == codes[:-1]  # 排除每组的第一行（同一 code 内才有前收盘）
    ratio[1:][ok] = raw[ok]
    return ratio


def compute_g(codes, close, preclose, g_base) -> np.ndarray:
    """按 §3.3 逐行计算累计复权因子 G（float64，按时间顺序累乘）。

    ``G_0 = g_base``（每只股票在库中第一根 K 线处的因子），``G_s = G_{s-1} × r_s``，
    ``r_s = close_{s-1} / preclose_s``。要求行按 (code, date) 升序；``g_base`` 可为
    dict / Series / 带 code、g_base 两列的 DataFrame / 与 codes 等长的数组 / 标量 / None。
    """
    code_arr = np.asarray(codes)
    close_arr = np.asarray(close, dtype=np.float64)
    pre_arr = np.asarray(preclose, dtype=np.float64)
    if code_arr.ndim != 1 or close_arr.shape != code_arr.shape or pre_arr.shape != code_arr.shape:
        raise ValueError("codes / close / preclose 必须是等长一维数组")
    out = np.empty(code_arr.size, dtype=np.float64)
    if code_arr.size == 0:
        return out
    starts, ends = _code_runs(code_arr)
    ratio = _ex_ratios(code_arr, close_arr, pre_arr)
    arr_base = np.asarray(g_base, dtype=np.float64) if isinstance(g_base, np.ndarray) else None
    if arr_base is not None and arr_base.ndim == 1 and arr_base.size == code_arr.size:
        bases = arr_base[starts]  # 与行等长的数组：取每组第一行的值
    else:
        bases = _gbase_array(code_arr[starts], g_base)
    for base, start, end in zip(bases, starts, ends):
        seg = ratio[start:end].copy()
        seg[0] = float(base)  # G_0 = g_base；之后的 cumprod 严格按时间顺序累乘
        out[start:end] = np.cumprod(seg)
    return out


def find_g_anomalies(codes, close, preclose) -> list[tuple[int, float]]:
    """找出复权比例异常的行（§3.3：r < 0.999 或 r > 11），返回 (code, r) 列表。

    上层（``load_panel`` 记录警告、T07 的 ``pending_verify``）据此重拉该股最近 30 根 K 线。
    """
    code_arr = np.asarray(codes)
    close_arr = np.asarray(close, dtype=np.float64)
    pre_arr = np.asarray(preclose, dtype=np.float64)
    if code_arr.size == 0:
        return []
    starts, _ = _code_runs(code_arr)
    ratio = _ex_ratios(code_arr, close_arr, pre_arr)
    is_first = np.zeros(code_arr.size, dtype=bool)
    is_first[starts] = True
    bad = ~is_first & ((ratio < G_ANOMALY_MIN) | (ratio > G_ANOMALY_MAX))
    return [(int(code_arr[i]), float(ratio[i])) for i in np.flatnonzero(bad)]



def _lim_bits(high_c, low_c, close_c, preclose_c, pct: int) -> np.ndarray:
    """§3.7 的 ``lim`` 标志位（用不复权整数分判断，§4.1）。

    bit0 一字涨停、bit1 一字跌停、bit2 收盘涨停、bit3 收盘跌停、bit4 最高触及涨停；
    涨停价 = (preclose × (100 + pct) + 50) // 100，跌停价同理（主板 pct=10）。
    """
    h = np.asarray(high_c, dtype=np.int64)
    l = np.asarray(low_c, dtype=np.int64)
    c = np.asarray(close_c, dtype=np.int64)
    pre = np.asarray(preclose_c, dtype=np.int64)
    up = (pre * (100 + int(pct)) + 50) // 100
    down = (pre * (100 - int(pct)) + 50) // 100
    valid = pre > 0
    bits = np.zeros(c.shape, dtype=np.uint8)
    bits[valid & (h == up) & (l == up) & (c == up)] |= _LIM_YIZI_UP
    bits[valid & (h == down) & (l == down) & (c == down)] |= _LIM_YIZI_DOWN
    bits[valid & (c == up)] |= _LIM_CLOSE_UP
    bits[valid & (c == down)] |= _LIM_CLOSE_DOWN
    bits[valid & (h >= up)] |= _LIM_TOUCH_UP
    return bits


def _fill_forward(values: np.ndarray, traded: np.ndarray, *, copy: bool = True) -> np.ndarray:
    """停牌日前值填充（§3.7 第 4 步）：``traded=False`` 的行沿用上一行，第 0 行保持不变。

    ``copy=False`` 时就地修改 ``values``（load_panel 用，省掉一份宽表副本）。
    """
    out = np.array(values, copy=True) if copy else values
    for t in range(1, out.shape[0]):
        hold = ~traded[t]
        if hold.any():
            out[t, hold] = out[t - 1, hold]
    return out


def _panel_dates(
    data_dates: np.ndarray, cal: Calendar | None, end_date: int | None, n_bars: int | None
) -> np.ndarray:
    """面板的日期轴（int32）：交易日历中的交易日（与数据日期取并集），截取 end_date 前最后 n_bars 个。"""
    lo = int(data_dates[0])
    hi = int(data_dates[-1]) if end_date is None else int(end_date)
    if hi < lo:
        raise DataSourceError(f"end_date {hi} 早于库中最早日期 {lo}")
    if cal is None or cal.dates.size == 0:
        logger.warning("加载面板时没有交易日历缓存，日期轴退回数据自身的交易日")
        axis = data_dates.astype(np.int64)
    else:
        cal_dates = np.asarray(cal.dates, dtype=np.int64)
        in_cal = cal_dates[(cal_dates >= lo) & (cal_dates <= hi)]
        axis = np.union1d(in_cal, data_dates.astype(np.int64))
    axis = axis[(axis >= lo) & (axis <= hi)]
    if axis.size == 0:
        raise DataSourceError(f"在 {lo}–{hi} 之间没有任何交易日")
    if n_bars is not None and axis.size > int(n_bars):
        axis = axis[-int(n_bars) :]
    return axis.astype(np.int32)


def _listed_days_matrix(dates: np.ndarray, starts: np.ndarray, axis: np.ndarray) -> np.ndarray:
    """listed_days（int16）：每只股票在交易日轴 ``axis`` 上从上市日到当天的交易日数。"""
    pos = np.searchsorted(axis, np.asarray(dates, dtype=np.int64), side="left").astype(np.int32)
    out = pos[:, None] - np.asarray(starts, dtype=np.int32)[None, :] + np.int32(1)
    np.clip(out, 0, np.iinfo(np.int16).max, out=out)
    return out.astype(np.int16)


def _panel_listed_days(
    dates: np.ndarray,
    codes: np.ndarray,
    cal: Calendar | None,
    meta: pd.DataFrame | None,
    first_dates: dict[int, int],
    data_dates: np.ndarray,
) -> np.ndarray:
    """按 §3.1 计算 ``listed_days``：优先用 ``ipo_date`` + 交易日历，缺失时保守地用库中第一根 K 线。

    结果只依赖信号日及之前的信息（R1），且与 ``load_panel`` 的加载长度无关（R6 / Parity）。
    """
    if cal is not None and cal.dates.size:
        axis = np.asarray(cal.dates, dtype=np.int64)
    else:
        axis = np.asarray(data_dates, dtype=np.int64)
    ipo_map: dict[int, int] = {}
    if meta is not None and len(meta):
        ipo_map = {int(c): int(d) for c, d in zip(meta["code"], meta["ipo_date"])}
    starts = []
    for code in codes:
        ipo = int(ipo_map.get(int(code), 0) or 0)
        start_date = ipo if ipo > 0 else int(first_dates.get(int(code), 0))
        starts.append(int(np.searchsorted(axis, start_date, side="left")))
    return _listed_days_matrix(dates, np.asarray(starts, dtype=np.int64), axis)



_PANEL_FILL_COLUMNS: tuple[str, ...] = _PANEL_OHLC + ("g", "close_raw", "preclose_raw", "is_st")
_PANEL_STREAM_COLUMNS: tuple[str, ...] = (
    "date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st",
)


def _gbase_map() -> dict[int, float]:
    """g_base.parquet → ``{code: g_base}``（没有文件时为空字典）。"""
    gbase = read_gbase()
    if len(gbase) == 0:
        return {}
    return {int(c): float(g) for c, g in zip(gbase["code"], gbase["g_base"])}


def _history_dates(path: Path) -> np.ndarray:
    """daily.parquet 中出现过的全部交易日（升序）：按小块读 date 列，内存有界。"""
    parts: list[np.ndarray] = []
    for table in _iter_file_batches(path, ["date"]):
        parts.append(np.unique(table.column("date").to_numpy(zero_copy_only=False)))
    if not parts:
        return np.empty(0, dtype=np.int64)
    return np.unique(np.concatenate(parts))


def _window_codes(path: Path, d0: int, d1: int) -> np.ndarray:
    """窗口 ``[d0, d1]`` 内出现过的代码（升序去重）；按小块流式读取，内存有界。"""
    parts: list[np.ndarray] = []
    for table in _iter_file_batches(path, ["code", "date"]):
        dates = table.column("date").to_numpy(zero_copy_only=False)
        mask = (dates >= d0) & (dates <= d1)
        if mask.any():
            parts.append(np.unique(table.column("code").to_numpy(zero_copy_only=False)[mask]))
    if not parts:
        return np.empty(0, dtype=np.int32)
    return np.unique(np.concatenate(parts)).astype(np.int32)


def _wide_arrays(t_len: int, n_codes: int) -> dict[str, np.ndarray]:
    """面板宽表的初始数组（T × N）；停牌位置由前值填充、成交量为 0。"""
    return {
        "open": np.full((t_len, n_codes), np.nan, dtype=np.float32),
        "high": np.full((t_len, n_codes), np.nan, dtype=np.float32),
        "low": np.full((t_len, n_codes), np.nan, dtype=np.float32),
        "close": np.full((t_len, n_codes), np.nan, dtype=np.float32),
        "volume": np.zeros((t_len, n_codes), dtype=np.float32),
        "amount": np.zeros((t_len, n_codes), dtype=np.float32),
        "g": np.ones((t_len, n_codes), dtype=np.float64),
        "close_raw": np.zeros((t_len, n_codes), dtype=np.int32),
        "preclose_raw": np.zeros((t_len, n_codes), dtype=np.int32),
        "lim": np.zeros((t_len, n_codes), dtype=np.uint8),
        "traded": np.zeros((t_len, n_codes), dtype=bool),
        "is_st": np.zeros((t_len, n_codes), dtype=bool),
    }


def _log_g_anomalies(anomalies: list[tuple[int, float]]) -> None:
    """把复权比例异常写入日志（§3.3：由 pending_verify 重拉校验）。"""
    if not anomalies:
        return
    bad_codes = sorted({code for code, _ in anomalies})
    logger.warning(
        "复权比例异常 %d 行（r < %.3f 或 > %.0f，应由 BaoStock 重拉校验）：代码 %s%s",
        len(anomalies),
        G_ANOMALY_MIN,
        G_ANOMALY_MAX,
        bad_codes[:10],
        "…" if len(bad_codes) > 10 else "",
    )


def _stream_panel(path: Path, dates: np.ndarray, codes: np.ndarray, arrays: dict[str, np.ndarray]):
    """单遍流式读取：推导每行的 ``G``（§3.3）并直接写入宽表，不在内存里保留长表行。

    与 ``compute_g`` 逐位一致：同一 code 内按 ``G_s = G_{s-1} × r_s`` 顺序累乘，跨批次的代码
    用批次末尾的累计值续乘（float64 乘法顺序不变）；后复权 ``P^h = raw × G``、``V^h = volume / G``。
    返回 ``(first_dates, anomalies)``。
    """
    base = _gbase_map()
    first_dates: dict[int, int] = {}
    anomalies: list[tuple[int, float]] = []
    carry_code, carry_close, carry_g = -1, 0.0, 1.0
    columns = ["code", "date", "close", "preclose", "open", "high", "low", "volume", "amount", "is_st"]
    lo, hi = int(dates[0]), int(dates[-1])
    for table in _iter_file_batches(path, columns):
        full_codes = table.column("code").to_numpy(zero_copy_only=False)
        dates_col = table.column("date").to_numpy(zero_copy_only=False)
        close = table.column("close").to_numpy(zero_copy_only=False).astype(np.float64)
        pre = table.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64)
        n = full_codes.size
        if n == 0:
            continue
        if int(full_codes[0]) < carry_code:
            raise DataSourceError("daily.parquet 未按 code 升序排列，无法加载面板")
        prev_close = np.empty(n, dtype=np.float64)
        prev_close[0] = carry_close
        prev_close[1:] = close[:-1]
        same = np.empty(n, dtype=bool)
        same[0] = int(full_codes[0]) == carry_code
        same[1:] = full_codes[1:] == full_codes[:-1]
        if not same[0]:
            first_dates[int(full_codes[0])] = int(dates_col[0])
        for pos in np.flatnonzero(~same[1:]) + 1:
            first_dates[int(full_codes[pos])] = int(dates_col[pos])
        with np.errstate(divide="ignore", invalid="ignore"):
            raw_ratio = prev_close / pre
        ok = same & (pre > 0) & (prev_close > 0) & np.isfinite(raw_ratio)
        ratio = np.where(ok, raw_ratio, 1.0)
        for pos in np.flatnonzero(ok & ((raw_ratio < G_ANOMALY_MIN) | (raw_ratio > G_ANOMALY_MAX))):
            anomalies.append((int(full_codes[pos]), float(raw_ratio[pos])))
        g = np.empty(n, dtype=np.float64)
        starts, ends = _code_runs(full_codes)
        for start, end in zip(starts, ends):
            seg = ratio[start:end].copy()
            if int(start) == 0 and bool(same[0]):
                seg[0] = carry_g * ratio[0]
            else:
                seg[0] = base.get(int(full_codes[start]), 1.0)
            g[start:end] = np.cumprod(seg)
        carry_code, carry_close, carry_g = int(full_codes[-1]), float(close[-1]), float(g[-1])
        mask = (dates_col >= lo) & (dates_col <= hi)
        if not mask.any():
            continue
        t_i = np.searchsorted(dates, dates_col[mask]).astype(np.int32)
        c_j = np.searchsorted(codes, full_codes[mask]).astype(np.int32)
        g_sel = g[mask]
        open_ = table.column("open").to_numpy(zero_copy_only=False)[mask]
        high = table.column("high").to_numpy(zero_copy_only=False)[mask]
        low = table.column("low").to_numpy(zero_copy_only=False)[mask]
        close_sel = table.column("close").to_numpy(zero_copy_only=False)[mask]
        pre_sel = table.column("preclose").to_numpy(zero_copy_only=False)[mask]
        vol = table.column("volume").to_numpy(zero_copy_only=False)[mask]
        amt = table.column("amount").to_numpy(zero_copy_only=False)[mask]
        st = table.column("is_st").to_numpy(zero_copy_only=False)[mask]
        with np.errstate(divide="ignore", invalid="ignore"):
            for name, raw in (("open", open_), ("high", high), ("low", low), ("close", close_sel)):
                arrays[name][t_i, c_j] = (raw.astype(np.float64) * g_sel / 100.0).astype(np.float32)
            arrays["volume"][t_i, c_j] = (vol.astype(np.float64) / g_sel).astype(np.float32)
        arrays["amount"][t_i, c_j] = amt.astype(np.float32)
        arrays["g"][t_i, c_j] = g_sel
        arrays["close_raw"][t_i, c_j] = close_sel
        arrays["preclose_raw"][t_i, c_j] = pre_sel
        arrays["lim"][t_i, c_j] = _lim_bits(high, low, close_sel, pre_sel, int(config.RISK.LIMIT_PCT))
        arrays["traded"][t_i, c_j] = True
        arrays["is_st"][t_i, c_j] = st != 0
    return first_dates, anomalies


def load_panel(n_bars: int | None = None, end_date: int | None = None, with_extras: bool = False) -> Panel:
    """加载 T×N 宽表面板（§3.3、§3.7；T04）。

    - 按小块流式读取全历史推导每行的累计复权因子 ``G``（固定锚点 ``g_base``、float64 顺序累乘），
      边推导边写入宽表，不在内存里保留长表行；结果与一次性读取再截取逐位相同，峰值内存远低于预算
      （T04-1 的 300MB、T12-1 / T14-1 的 480MB）。
    - 日期轴取交易日历中的交易日（没有日历缓存时退回数据自身）；代码为窗口内有数据的股票。
    - 长表用 ``np.searchsorted`` 写入宽表（不用 ``pivot_table``）；停牌日价格沿用前值、
      成交量与成交额填 0、``traded=False``；后复权 OHLC 与复权成交量 ``V^h = volume / G``。
    """
    if n_bars is not None and int(n_bars) < 1:
        raise ValueError(f"n_bars 必须 ≥ 1：{n_bars}")
    path = Path(config.PATHS.daily_file)
    if not path.exists():
        raise DataSourceError(f"数据文件不存在：{path.name}（请先执行冷启动）")
    data_dates = _history_dates(path)
    if data_dates.size == 0:
        raise DataSourceError("daily.parquet 为空，无法加载面板")
    cal = _load_calendar()
    dates = _panel_dates(data_dates, cal, end_date, n_bars)
    d0, d1 = int(dates[0]), int(dates[-1])
    codes = _window_codes(path, d0, d1)
    if codes.size == 0:
        raise DataSourceError(f"日期范围 {d0}–{d1} 内没有行情数据")
    t_len, n_codes = dates.size, codes.size
    arrays = _wide_arrays(t_len, n_codes)
    first_dates, anomalies = _stream_panel(path, dates, codes, arrays)
    _log_g_anomalies(anomalies)
    traded = arrays["traded"]
    for name in _PANEL_FILL_COLUMNS:
        arrays[name] = _fill_forward(arrays[name], traded, copy=False)
    listed_days = _panel_listed_days(dates, codes, cal, _load_meta(), first_dates, data_dates)
    # T21 扩展数据（换手率 / 行业）：只在调用方明确需要时加载（默认不加载，实盘 400 根面板的内存预算不变）
    extras = _load_extras_wide(dates, codes) if with_extras else None
    industry = _industry_ids(codes) if with_extras else None
    logger.info("面板已加载：%d 个交易日 × %d 只股票（%d–%d，n_bars=%s）", t_len, n_codes, d0, d1, n_bars)
    trim_memory()  # 把读取阶段的空闲堆页还给系统（后续特征计算沿用同一进程）
    return Panel(
        dates=dates,
        codes=codes,
        open=arrays["open"],
        high=arrays["high"],
        low=arrays["low"],
        close=arrays["close"],
        volume=arrays["volume"],
        amount=arrays["amount"],
        g=arrays["g"],
        close_raw=arrays["close_raw"],
        preclose_raw=arrays["preclose_raw"],
        lim=arrays["lim"],
        traded=traded,
        is_st=arrays["is_st"],
        listed_days=listed_days,
        turn=None if extras is None else extras.get("turn"),
        industry=industry,
    )



# ---------------------------------------------------------------------------
# 每日快照获取与校验（§2.3、§3.5 第 2 步；T06）
# ---------------------------------------------------------------------------

# 东财 ``stock_zh_a_spot_em`` 的原始列名 → 标准列（§3.2）
EM_COLUMN_MAP: dict[str, str] = {
    "代码": "code",
    "名称": "name",
    "今开": "open",
    "最高": "high",
    "最低": "low",
    "最新价": "close",
    "昨收": "preclose",
    "成交量": "volume",
    "成交额": "amount",
}
# 快照输出列（标准列 + 仅供展示的 name）；``normalize_bars`` 会忽略多余的 name
SNAPSHOT_COLUMNS: tuple[str, ...] = (
    "code",
    "date",
    "name",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "is_st",
)
_SNAPSHOT_REQUIRED: tuple[str, ...] = ("code", "open", "high", "low", "close", "preclose", "volume", "amount")
_SNAPSHOT_MIN_ROW_RATIO = 0.90  # §3.5 2a：行数 ≥ 0.9 × 最近 5 日平均成交股票数
_SNAPSHOT_SAME_RATIO = 0.50  # §3.5 2b：≥ 50% 的 (close, volume) 与库中最后一行相同 → 旧数据
_SNAPSHOT_MAX_REMOVE_RATIO = 0.01  # §3.5 2c：不合理行剔除超过 1% 则报错
_SNAPSHOT_PRICE_LIMIT = 0.105  # §3.5 2c：非 ST、非新股的 |close/preclose − 1| ≤ 10.5%
_SNAPSHOT_RECENT_DAYS = 5  # §3.5 2a：最近 5 日
_NEW_STOCK_DAYS = 10  # 新股：上市日期距今不足 10 个自然日（不检查涨跌幅）


def _is_st_name(name: object) -> bool:
    """按名称判断 ST / 退市整理（§3.1）：包含 ``ST`` 或 ``退`` 即标记。"""
    text = str(name or "").upper().replace(" ", "")
    return "ST" in text or "退" in text


def normalize_snapshot_em(raw: pd.DataFrame, today: int) -> pd.DataFrame:
    """把 AKShare ``stock_zh_a_spot_em`` 的原始表转成标准列（§3.2、§3.5 第 2 步）。

    - 只保留主板代码（§3.1）；剔除停牌股（成交量 ≤ 0 或最新价 ≤ 0 / 缺失）；
    - 成交量：手 → 股（× 100）；价格与成交额单位为元；``date`` 统一为 ``today``；
    - ``is_st`` 按名称判断（包含 ``ST`` 或 ``退``）；``name`` 列仅供展示；
    - 缺少必需列时抛 ``DataIntegrityError``；结果按 ``code`` 升序。
    """
    required = list(EM_COLUMN_MAP)
    missing = [col for col in required if col not in raw.columns]
    if missing:
        raise DataIntegrityError(f"东财快照缺少列：{missing}")
    codes = pd.to_numeric(raw["代码"], errors="coerce")
    names = raw["名称"].astype(str).str.strip()
    frame = pd.DataFrame(
        {
            "code": codes,
            "name": names,
            "open": pd.to_numeric(raw["今开"], errors="coerce").to_numpy(dtype=np.float64),
            "high": pd.to_numeric(raw["最高"], errors="coerce").to_numpy(dtype=np.float64),
            "low": pd.to_numeric(raw["最低"], errors="coerce").to_numpy(dtype=np.float64),
            "close": pd.to_numeric(raw["最新价"], errors="coerce").to_numpy(dtype=np.float64),
            "preclose": pd.to_numeric(raw["昨收"], errors="coerce").to_numpy(dtype=np.float64),
            "volume": pd.to_numeric(raw["成交量"], errors="coerce").to_numpy(dtype=np.float64) * 100.0,
            "amount": pd.to_numeric(raw["成交额"], errors="coerce").to_numpy(dtype=np.float64),
        }
    )
    if len(frame) == 0:
        empty = {col: pd.Series([], dtype="float64") for col in SNAPSHOT_COLUMNS}
        return pd.DataFrame(empty)
    frame["code"] = frame["code"].round().astype("Int64")
    keep = frame["code"].notna()
    code_int = frame["code"].fillna(0).astype(np.int64).to_numpy()
    main_board = np.fromiter((is_main_board(int(c)) for c in code_int), dtype=bool, count=code_int.size)
    traded = (frame["volume"].to_numpy() > 0) & (frame["close"].to_numpy() > 0)
    frame = frame.loc[keep.to_numpy() & main_board & traded].copy()
    frame["code"] = frame["code"].astype(np.int64).astype(np.int32)
    frame["date"] = np.full(len(frame), int(today), dtype=np.int32)
    frame["is_st"] = frame["name"].map(_is_st_name).astype(np.int8)
    frame = frame.loc[:, list(SNAPSHOT_COLUMNS)]
    frame = frame.sort_values("code", kind="stable").reset_index(drop=True)
    return frame


def _fetch_em_raw() -> pd.DataFrame:
    """调用 AKShare ``stock_zh_a_spot_em``（§2.3：失败按 ``config.RETRIES`` 重试，退避 2s/4s/8s）。"""
    retries = int(config.RETRIES)
    last_error = ""
    for attempt in range(retries + 1):
        if attempt > 0:
            _sleep(float(2**attempt))
        try:
            raw = _akshare().stock_zh_a_spot_em()
        except Exception as exc:  # noqa: BLE001 - 任何异常都按请求失败重试
            last_error = _short_error(exc)
            logger.warning("东财快照第 %d 次请求失败：%s", attempt + 1, last_error)
            continue
        if raw is None or len(raw) == 0:
            last_error = "返回空结果"
            logger.warning("东财快照第 %d 次返回空结果", attempt + 1)
            continue
        return raw
    raise DataSourceError(f"东财快照连续 {retries + 1} 次失败：{last_error}")


def fetch_snapshot_em(today: int) -> pd.DataFrame:
    """获取东财全市场快照并标准化为标准列（§2.3、§3.5 第 2 步；T06）。

    请求失败抛 ``DataSourceError``（由 18:15 的 BaoStock 补跑兜底）；没有可用的主板股票时同样抛错。
    """
    started = time.perf_counter()
    snap = normalize_snapshot_em(_fetch_em_raw(), today)
    if len(snap) == 0:
        raise DataSourceError("东财快照没有可用的主板股票")
    logger.info(
        "东财快照已获取：主板有成交 %d 只，耗时 %.2f 秒（日期 %d）",
        len(snap),
        time.perf_counter() - started,
        int(today),
    )
    return snap


# ---------------------------------------------------------------------------
# 每日快照：腾讯适配器、数据源链与 BaoStock 兜底（T07A / D§8、D§10）
# ---------------------------------------------------------------------------

_TX_URL: str = "https://qt.gtimg.cn/q="
_HTTP_UA: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"
)


def _quote_symbol(code: int) -> str:
    """600000 → ``sh600000``；000681 → ``sz000681``（先补足 6 位再判断交易所）。"""
    text = f"{int(code):06d}"
    return ("sh" if text.startswith("6") else "sz") + text


def _tx_stamp_ok(stamp: object, today: int) -> bool:
    """腾讯时间戳 ``yyyymmddHHMMSS`` 是否为 ``today`` 日 15:00 之后。"""
    text = str(stamp or "").strip()
    return len(text) >= 12 and text[:8] == str(int(today)) and text[8:12] >= "1500"


def _empty_snapshot() -> pd.DataFrame:
    """空的快照表（标准列）。"""
    return pd.DataFrame({col: pd.Series([], dtype="float64") for col in SNAPSHOT_COLUMNS})


def snapshot_from_rows(rows: list[dict], today: int) -> pd.DataFrame:
    """把标准行（元、股）组成快照表：只保留主板、剔除停牌、按 code 升序。"""
    if not rows:
        return _empty_snapshot()
    frame = pd.DataFrame(rows)
    frame["date"] = np.full(len(frame), int(today), dtype=np.int32)
    frame["is_st"] = frame["name"].map(_is_st_name).astype(np.int8)
    frame["code"] = pd.to_numeric(frame["code"], errors="coerce").fillna(0).astype(np.int64)
    keep = np.fromiter((is_main_board(int(c)) for c in frame["code"]), dtype=bool, count=len(frame))
    traded = (frame["volume"].to_numpy(np.float64) > 0) & (frame["close"].to_numpy(np.float64) > 0)
    frame = frame.loc[keep & traded].copy()
    frame["code"] = frame["code"].astype(np.int32)
    frame = frame.loc[:, list(SNAPSHOT_COLUMNS)]
    return frame.sort_values("code", kind="stable").reset_index(drop=True)


def parse_tx_quotes(text: str, today: int) -> pd.DataFrame:
    """腾讯行情原始响应 → 标准列（手 → 股、万元 → 元；剔除停牌与主板之外的代码）。

    字段位置（已用真实响应与 BaoStock 的 D 日数据逐项核对）：
    1 名称、2 代码、3 现价、4 昨收、5 今开、6 成交量（手）、30 时间（yyyymmddHHMMSS）、
    33 最高、34 最低、37 成交额（万元）。有成交的股票时间戳不是 ``today`` 日 15:00 之后时
    抛出 ``DataIntegrityError``（D§8）。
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
        code_text = parts[2].strip() or key.strip().removeprefix("v_")[-6:]
        if not code_text.isdigit():
            continue
        try:
            close, preclose, open_ = float(parts[3]), float(parts[4]), float(parts[5])
            volume_hands = float(parts[6])
            high, low, amount_wan = float(parts[33]), float(parts[34]), float(parts[37])
        except (TypeError, ValueError):
            continue
        if volume_hands <= 0 or close <= 0:
            continue  # 停牌 / 无成交
        if not _tx_stamp_ok(parts[30], today):
            stale += 1
            continue
        rows.append(
            {
                "code": int(code_text), "name": parts[1].strip(), "open": open_, "high": high, "low": low,
                "close": close, "preclose": preclose, "volume": volume_hands * 100.0, "amount": amount_wan * 10000.0,
            }
        )
    if stale:
        raise DataIntegrityError(f"腾讯行情有 {stale} 只股票的时间戳不是 {today} 日 15:00 之后")
    return snapshot_from_rows(rows, int(today))


def _http_get_checked(url: str, headers: dict | None = None) -> requests.Response:
    """带超时与重试的 HTTP GET（§2.3：重试 config.RETRIES 次，退避 2s/4s/8s）。"""
    retries = int(config.RETRIES)
    last_error = ""
    for attempt in range(retries + 1):
        if attempt:
            _sleep(float(2 ** attempt))
        try:
            response = requests.get(
                url, headers={"User-Agent": _HTTP_UA, **(headers or {})}, timeout=config.HTTP_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 - 任何异常都按请求失败重试
            last_error = _short_error(exc)
            logger.warning("HTTP 请求第 %d 次失败：%s", attempt + 1, last_error)
            continue
        if response.status_code != 200:
            last_error = f"HTTP {response.status_code}"
            logger.warning("HTTP 请求第 %d 次返回 %s", attempt + 1, last_error)
            continue
        return response
    raise DataSourceError(f"HTTP 请求失败（{url.split('?')[0]}）：{last_error}")


def fetch_snapshot_tx(today: int) -> pd.DataFrame:
    """腾讯全市场快照适配器（D§8）：每批 ``config.TX_BATCH`` 只、间隔 ``config.TX_INTERVAL`` 秒。"""
    started = time.perf_counter()
    codes = _active_codes(_load_meta(), int(today), int(today))
    if not codes:
        raise DataSourceError("腾讯快照：没有可请求的主板代码（meta 为空）")
    batch = max(int(config.TX_BATCH), 1)
    frames: list[pd.DataFrame] = []
    for i in range(0, len(codes), batch):
        if i:
            _sleep(float(config.TX_INTERVAL))
        group = codes[i:i + batch]
        response = _http_get_checked(_TX_URL + ",".join(_quote_symbol(c) for c in group))
        response.encoding = "gbk"
        frames.append(parse_tx_quotes(response.text, int(today)))
    snap = pd.concat(frames, ignore_index=True) if frames else _empty_snapshot()
    snap = snap.drop_duplicates("code", keep="last").sort_values("code", kind="stable").reset_index(drop=True)
    if len(snap) == 0:
        raise DataSourceError("腾讯快照没有可用的主板股票")
    logger.info(
        "腾讯快照已获取：主板有成交 %d 只，耗时 %.2f 秒（日期 %d）", len(snap), time.perf_counter() - started, int(today)
    )
    return snap


def estimate_bs_minutes(n_codes: int) -> float:
    """BaoStock 全市场拉取的估算耗时（分钟）：``n_codes × BS_SEC_PER_CODE / 60``（D§10）。"""
    return float(int(n_codes)) * float(config.BS_SEC_PER_CODE) / 60.0


def _bs_ready_codes(day: int, n: int) -> list[int]:
    """就绪检查的抽样代码（随机种子 = 当天，可复现）。"""
    pool = np.asarray(_active_codes(_load_meta(), int(day), int(day)), dtype=np.int64)
    if pool.size == 0:
        return []
    rng = np.random.default_rng(int(day))
    picked = rng.choice(pool, size=min(int(n), pool.size), replace=False)
    return sorted(int(c) for c in picked)


def _bs_ready_ratio(codes: list[int], day: int) -> float:
    """抽样请求 ``day`` 的日线（不过滤停牌行），返回有返回数据的代码比例。"""
    if not codes:
        return 0.0
    ready = 0
    with bs_session():
        for code in codes:
            try:
                raw = _fetch_raw_bars(int(code), int(day), int(day))
            except DataSourceError:
                continue
            if len(raw) > 0:
                ready += 1
    return float(ready) / float(len(codes))


def bs_wait_ready(day: int) -> bool:
    """BaoStock 就绪检查（D§10）：抽 ``BS_READY_SAMPLE`` 只请求当天日线。

    就绪比例 < ``BS_READY_MIN`` 时等 ``BS_READY_RETRY_MIN`` 分钟再查；到北京时间
    ``BS_READY_DEADLINE`` 仍未就绪则返回 False，由调用方推送告警。
    """
    codes = _bs_ready_codes(int(day), int(config.BS_READY_SAMPLE))
    if not codes:
        logger.warning("BaoStock 就绪检查：没有可抽样的主板代码")
        return False
    started = time.perf_counter()
    while True:
        ratio = _bs_ready_ratio(codes, int(day))
        if ratio >= float(config.BS_READY_MIN):
            logger.info(
                "BaoStock %d 数据已就绪：抽样 %d 只，就绪 %.0f%%，耗时 %.1f 秒",
                day, len(codes), ratio * 100.0, time.perf_counter() - started,
            )
            return True
        if _now_hhmm() >= str(config.BS_READY_DEADLINE):
            logger.error(
                "BaoStock %d 数据到 %s 仍未就绪（抽样就绪 %.0f%%），放弃",
                day, config.BS_READY_DEADLINE, ratio * 100.0,
            )
            return False
        logger.warning(
            "BaoStock %d 数据未就绪（抽样就绪 %.0f%%），%d 分钟后再查",
            day, ratio * 100.0, int(config.BS_READY_RETRY_MIN),
        )
        _sleep(float(int(config.BS_READY_RETRY_MIN)) * 60.0)


def _notify_bs_estimate(minutes: float) -> None:
    """估算耗时超过 ``BS_PUSH_MINUTES`` 时，拉取开始前推送预计完成时间（D§10）。"""
    try:
        import notifier as nt

        nt.send_report("BaoStock 拉取开始", f"## BaoStock 全市场拉取\n\n预计约 {minutes:.0f} 分钟后完成（估算）。\n")
    except Exception as exc:  # noqa: BLE001 - 推送失败不影响拉取
        logger.warning("推送 BaoStock 预计完成时间失败：%s", _short_error(exc))


def _bs_snapshot_rows(day: int, warnings: list[str]) -> pd.DataFrame:
    """BaoStock 兜底（D§8）：先做就绪检查与耗时估算，再逐只拉取当天日线（D0 修复后的路径）。"""
    if not bs_wait_ready(int(day)):
        raise DataSourceError(f"BaoStock 的 {day} 数据到 {config.BS_READY_DEADLINE} 仍未就绪")
    codes = _active_codes(_load_meta(), int(day), int(day))
    minutes = estimate_bs_minutes(len(codes))
    logger.info(
        "BaoStock 全市场拉取：%d 只，预计约 %.1f 分钟（BS_SEC_PER_CODE=%.3f）",
        len(codes), minutes, float(config.BS_SEC_PER_CODE),
    )
    if minutes > float(config.BS_PUSH_MINUTES):
        _notify_bs_estimate(minutes)
    return _today_rows(int(day), "bs", warnings)


def fetch_snapshot(
    today: int, warnings: list[str] | None = None, last: pd.DataFrame | None = None
) -> tuple[pd.DataFrame, str]:
    """按 ``config.SNAPSHOT_SOURCES`` 的顺序尝试获取全市场快照（D§8）。

    某个源请求失败或没有通过 ``validate_snapshot`` 时记录原因并尝试下一个；全部失败时抛出
    ``DataSourceError``。返回 ``(清洗后的快照, 实际使用的数据源名)``；校验警告追加到 ``warnings``。
    """
    notes: list[str] = [] if warnings is None else warnings
    last_rows_df = last
    reasons: list[str] = []
    for name in config.SNAPSHOT_SOURCES:
        local: list[str] = []
        try:
            if name == "bs":
                frame = _bs_snapshot_rows(int(today), local)
            else:
                adapter = _SNAPSHOT_ADAPTERS.get(name)
                if adapter is None:
                    raise DataSourceError(f"没有 {name} 的快照适配器")
                frame = adapter(int(today))
                if last_rows_df is None:
                    last_rows_df = last_rows(before=int(today))
                local.extend(validate_snapshot(frame, last_rows_df))
        except Exception as exc:  # noqa: BLE001 - 任何失败都换下一个源
            reasons.append(f"{name}：{_short_error(exc)}")
            logger.warning("快照数据源 %s 不可用，尝试下一个：%s", name, _short_error(exc))
            continue
        notes.extend(local)
        if name != "bs":
            notes.append(f"数据源：{name}")
        logger.info("快照数据源链：使用 %s（%d 只）", name, len(frame))
        return frame, name
    raise DataSourceError("所有快照数据源都失败：" + "；".join(reasons))


_SNAPSHOT_ADAPTERS: dict = {}


def _snapshot_source_em(today: int) -> pd.DataFrame:
    """数据源链的 ``em`` 项：调用模块级 ``fetch_snapshot_em``（便于测试替换）。"""
    return fetch_snapshot_em(int(today))


def _snapshot_source_tx(today: int) -> pd.DataFrame:
    """数据源链的 ``tx`` 项：调用模块级 ``fetch_snapshot_tx``（便于测试替换）。"""
    return fetch_snapshot_tx(int(today))


_SNAPSHOT_ADAPTERS.update({"em": _snapshot_source_em, "tx": _snapshot_source_tx})



def _recent_avg_stock_count(today: int) -> float | None:
    """最近 ``_SNAPSHOT_RECENT_DAYS`` 个交易日（今天之前）每天有成交的股票数的平均值。

    没有历史数据时返回 None（由调用方降级为警告）。
    """
    try:
        table = read_daily(columns=["date"], date_to=int(today) - 1)
    except DataSourceError:
        return None
    if table.num_rows == 0:
        return None
    dates = table.column("date").to_numpy(zero_copy_only=False)
    del table
    _, counts = np.unique(dates, return_counts=True)
    tail = counts[-_SNAPSHOT_RECENT_DAYS:]
    return float(tail.mean()) if tail.size else None


def _check_snapshot_rows(snap: pd.DataFrame, today: int, warnings: list[str]) -> None:
    """§3.5 2a：行数 ≥ 0.9 × 最近 5 日平均成交股票数，否则致命。"""
    avg = _recent_avg_stock_count(today)
    if avg is None:
        warnings.append("没有历史成交记录，跳过快照行数检查")
        return
    if len(snap) < _SNAPSHOT_MIN_ROW_RATIO * avg:
        raise DataIntegrityError(
            f"快照行数不足：{len(snap)} 行 < {_SNAPSHOT_MIN_ROW_RATIO:.0%} × 最近 5 日平均 {avg:.0f} 只"
        )


def _check_snapshot_stale(snap: pd.DataFrame, last_rows: pd.DataFrame | None) -> None:
    """§3.5 2b：≥ 50% 股票的 (close, volume) 与库中最后一行完全相同 → 判定为旧数据。"""
    if last_rows is None or len(last_rows) == 0:
        return
    prev = pd.DataFrame(
        {
            "code": pd.to_numeric(last_rows["code"], errors="coerce").to_numpy(np.int64),
            "close_prev": pd.to_numeric(last_rows["close"], errors="coerce").to_numpy(np.int64),
            "volume_prev": pd.to_numeric(last_rows["volume"], errors="coerce").to_numpy(np.int64),
        }
    )
    cur = pd.DataFrame(
        {
            "code": pd.to_numeric(snap["code"], errors="coerce").to_numpy(np.int64),
            "close": _to_cents(pd.to_numeric(snap["close"], errors="coerce").to_numpy(np.float64)),
            "volume": _round_half_up(pd.to_numeric(snap["volume"], errors="coerce").to_numpy(np.float64)),
        }
    )
    merged = cur.merge(prev, on="code", how="inner")
    if len(merged) == 0:
        return
    same = (merged["close"].to_numpy() == merged["close_prev"].to_numpy()) & (
        merged["volume"].to_numpy() == merged["volume_prev"].to_numpy()
    )
    ratio = float(same.mean())
    if ratio >= _SNAPSHOT_SAME_RATIO:
        raise DataIntegrityError(
            f"快照疑似旧数据：{ratio:.0%} 的股票 (close, volume) 与库中最后一行完全相同"
            f"（阈值 {_SNAPSHOT_SAME_RATIO:.0%}）"
        )


def _new_stock_mask(codes: np.ndarray, today: int) -> np.ndarray:
    """新股掩码：上市不足 ``_NEW_STOCK_DAYS`` 个自然日（依据 meta 的 ipo_date；无 meta 视为非新股）。"""
    out = np.zeros(codes.size, dtype=bool)
    meta = _load_meta()
    if meta is None or len(meta) == 0:
        return out
    ipo = dict(zip(meta["code"].astype(np.int64), meta["ipo_date"].astype(np.int64)))
    for i, code in enumerate(codes):
        day = ipo.get(int(code), 0)
        if day and _shift_days(int(day), _NEW_STOCK_DAYS) > int(today):
            out[i] = True
    return out


def _irrational_reason(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    pre: np.ndarray,
    checked: np.ndarray,
) -> np.ndarray:
    """逐行判断是否合理（§3.5 2c），返回每条记录的原因（空字符串表示合理）。"""
    reasons = np.full(close.size, "", dtype=object)
    finite = np.isfinite(open_) & np.isfinite(high) & np.isfinite(low) & np.isfinite(close) & np.isfinite(pre)
    reasons[~finite] = "价格缺失"
    positive = finite & ((low <= 0) | (high <= 0) | (open_ <= 0) | (close <= 0))
    reasons[positive] = "价格非正"
    order_bad = finite & ~positive & ((low > np.minimum(open_, close)) | (np.maximum(open_, close) > high))
    reasons[order_bad] = "价格关系不合理（low > min(open,close) 或 max(open,close) > high）"
    with np.errstate(divide="ignore", invalid="ignore"):
        change = close / pre - 1.0
    limit_bad = finite & ~positive & ~order_bad & checked & ~(np.abs(change) <= _SNAPSHOT_PRICE_LIMIT)
    reasons[limit_bad] = f"涨跌幅超过 {_SNAPSHOT_PRICE_LIMIT:.1%}"
    return reasons


def _drop_irrational_rows(snap: pd.DataFrame, today: int, warnings: list[str]) -> None:
    """§3.5 2c：剔除不合理的行（就地），记录警告；剔除比例超过 1% 时报错。"""
    n = len(snap)
    open_ = pd.to_numeric(snap["open"], errors="coerce").to_numpy(np.float64)
    high = pd.to_numeric(snap["high"], errors="coerce").to_numpy(np.float64)
    low = pd.to_numeric(snap["low"], errors="coerce").to_numpy(np.float64)
    close = pd.to_numeric(snap["close"], errors="coerce").to_numpy(np.float64)
    pre = pd.to_numeric(snap["preclose"], errors="coerce").to_numpy(np.float64)
    codes = pd.to_numeric(snap["code"], errors="coerce").to_numpy(np.int64)
    if "is_st" in snap.columns:
        st = pd.to_numeric(snap["is_st"], errors="coerce").fillna(0).to_numpy() != 0
    else:
        st = np.zeros(n, dtype=bool)
    checked = ~st & ~_new_stock_mask(codes, today)
    reasons = _irrational_reason(open_, high, low, close, pre, checked)
    bad = np.flatnonzero(reasons != "")
    if bad.size == 0:
        return
    ratio = float(bad.size) / float(n)
    by_reason: dict[str, list[int]] = {}
    for i in bad:
        by_reason.setdefault(str(reasons[i]), []).append(int(codes[i]))
    detail = "；".join(
        f"{reason}：{len(items)} 只（{'、'.join(f'{c:06d}' for c in items[:5])}）"
        for reason, items in by_reason.items()
    )
    warnings.append(f"剔除 {bad.size} 行不合理数据（占 {ratio:.2%}）：{detail}")
    logger.warning("快照剔除 %d 行不合理数据（占 %.2f%%）：%s", bad.size, ratio * 100.0, detail)
    snap.drop(index=snap.index[bad], inplace=True)
    snap.reset_index(drop=True, inplace=True)
    if ratio > _SNAPSHOT_MAX_REMOVE_RATIO:
        raise DataIntegrityError(f"快照不合理行占比 {ratio:.2%} 超过 {_SNAPSHOT_MAX_REMOVE_RATIO:.0%}")
    if len(snap) == 0:
        raise DataIntegrityError("快照剔除不合理行后为空")



def validate_snapshot(snap: pd.DataFrame, last_rows: pd.DataFrame | None) -> list[str]:
    """校验每日快照（§3.5 第 2 步；T06）。

    致命问题抛 ``DataIntegrityError``：缺少标准列、快照为空、行数不足（2a）、
    与上一日完全相同（2b）、不合理行占比过高（2c）。
    非致命问题以警告列表返回（被剔除的行及原因、跳过的检查）。
    不合理的行会**就地**从 ``snap`` 中剔除并重置索引，调用方随后写入的就是清洗后的数据。
    """
    missing = [col for col in _SNAPSHOT_REQUIRED if col not in snap.columns]
    if missing:
        raise DataIntegrityError(f"快照缺少标准列：{missing}")
    if len(snap) == 0:
        raise DataIntegrityError("快照为空，没有可写入的数据")
    today = _today()
    if "date" in snap.columns:
        dates = pd.to_numeric(snap["date"], errors="coerce").dropna()
        if len(dates):
            today = int(dates.iloc[0])
    warnings: list[str] = []
    _check_snapshot_rows(snap, today, warnings)
    _check_snapshot_stale(snap, last_rows)
    _drop_irrational_rows(snap, today, warnings)
    return warnings


# ---------------------------------------------------------------------------
# 冷启动建库、批次合并与首次数据核对（§2.4、§3.4、§3.6；T05）
# ---------------------------------------------------------------------------

BS_DAILY_FIELDS: str = "date,code,open,high,low,close,preclose,volume,amount,tradestatus,isST"
_BS_ADJUST_NONE: str = "3"  # 不复权（入库用）
_BS_ADJUST_FRONT: str = "2"  # 前复权（只用于复权校验）
_BS_RETURNS_SUSPEND_ROWS: bool = True  # 实测：BaoStock 停牌日返回 tradestatus=0 的行（§3.4）
_BARS_MAX_ATTEMPTS: int = 3  # §3.4：完整性检查不一致时重新请求，最多 3 次
_BATCH_PREFIX: str = "batch_"  # §3.2：data/coldstart/batch_XXXX.parquet
_MERGE_ROW_GROUP: int = 262144  # 与 _WRITE_PARAMS 的 row_group_size 一致
_MERGE_CACHE_FILES: int = 4  # 合并时缓存的批次文件数（每批 200 只 × 1,250 行 ≈ 11MB）
_CROSSCHECK_MAX_RATIO: float = 0.001  # §3.6：不一致行占比 > 0.1% 时告警
_CROSSCHECK_VOL_TOL: int = 100  # §3.6：volume 差 ≤ 1 手（100 股）视为一致
_CROSSCHECK_INTERVAL: float = 0.5  # §2.3：跨源核对请求间隔 ≥ 0.5 秒
_ADJUST_CHECK_CODES: tuple[int, ...] = (600519, 1, 600036)  # 验收指定的复权校验样本
_ADJUST_MAX_REL_ERR: float = 0.002  # §3.3：与 BaoStock adjustflag=2 的相对误差 ≤ 0.2%
_BAR_STANDARD_COLUMNS: tuple[str, ...] = (
    "code",
    "date",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "is_st",
)

# §3.2 的 state.json 结构；T07 / T08 / T17 在此基础上读写各自字段
_STATE_DEFAULTS: dict = {
    "last_update_date": 0,
    "last_push_date": 0,
    "last_push_digest": "",
    "last_source": "",
    "cold_start": {"done": False, "codes_done": [], "retry": [], "failed": []},
    "pending_verify": [],
    "last_reconcile_date": 0,
    "last_crosscheck_month": "",
}


def _now_hhmm() -> str:
    """北京时间的 HH:MM（单独封装，测试可替换）。"""
    return datetime.now(ZoneInfo(config.TZ)).strftime("%H:%M")


def _state_template() -> dict:
    """state.json 的初始结构（深拷贝，避免调用方改到模板）。"""
    return json.loads(json.dumps(_STATE_DEFAULTS))


def load_state() -> dict:
    """读取 state.json；缺失或损坏时返回初始结构（损坏时记录警告），缺失的键用默认值补齐。"""
    state = _state_template()
    path = config.PATHS.state_file
    if not path.exists():
        return state
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("state.json 顶层不是对象")
    except Exception as exc:  # noqa: BLE001 - 损坏按初始状态处理
        logger.warning("读取 state.json 失败，按初始状态处理：%s", _short_error(exc))
        return state
    for key, value in raw.items():
        if key == "cold_start" and isinstance(value, dict):
            state["cold_start"].update({k: value[k] for k in state["cold_start"] if k in value})
        elif key in state:
            state[key] = value
    return state


def save_state(state: dict) -> Path:
    """原子写入 state.json（先写 ``.tmp``，再 ``os.replace``）。"""
    path = config.PATHS.state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _cold_start_window(cal: Calendar) -> tuple[int, int]:
    """§3.4 第 2 步：start = 倒数第 RETENTION_BARS 个交易日；end = 上一个交易日（17:30 之后可以是今天）。"""
    today = _today()
    if cal.is_open(today) and _now_hhmm() >= str(config.BS_DATA_READY_AFTER):
        end = today
    else:
        end = cal.prev_open(today)
    try:
        start = cal.nth_back(end, int(config.STRATEGY.RETENTION_BARS) - 1)
    except DataSourceError:
        start = int(cal.dates[0])
        logger.warning("交易日历不足 %d 个交易日，冷启动起点改用日历首日 %d", config.STRATEGY.RETENTION_BARS, start)
    return int(start), int(end)


def _cold_start_codes(meta: pd.DataFrame, start: int, end: int, limit: int | None = None) -> list[int]:
    """§3.1 / §3.4 第 1 步：主板 + 上市日 ≤ end + 退市日落在保留窗口内（含未退市），按代码升序。"""
    codes = pd.to_numeric(meta["code"], errors="coerce").to_numpy(np.int64)
    ipo = pd.to_numeric(meta["ipo_date"], errors="coerce").fillna(0).to_numpy(np.int64)
    out = pd.to_numeric(meta["out_date"], errors="coerce").fillna(0).to_numpy(np.int64)
    keep = np.fromiter((is_main_board(int(c)) for c in codes), dtype=bool, count=codes.size)
    keep &= (ipo <= 0) | (ipo <= int(end))
    keep &= (out <= 0) | (out >= int(start))
    picked = sorted(int(c) for c in codes[keep])
    if limit is not None:
        picked = picked[: max(int(limit), 0)]
    return picked


def _meta_int(value: object) -> int:
    """把 meta 中的日期字段转成 int；缺失/非数值返回 0。"""
    num = pd.to_numeric(value, errors="coerce")
    try:
        if num is None or pd.isna(num):
            return 0
    except (TypeError, ValueError):
        return 0
    return max(int(num), 0)


def _meta_dates(meta: pd.DataFrame | None, code: int) -> tuple[int, int]:
    """从 meta 表取 ``(ipo_date, out_date)``（按 code 升序，二分查找）；不存在返回 (0, 0)。"""
    if meta is None or len(meta) == 0:
        return 0, 0
    codes = pd.to_numeric(meta["code"], errors="coerce").to_numpy(np.int64)
    idx = int(np.searchsorted(codes, int(code)))
    if codes.size > 1 and np.any(codes[1:] < codes[:-1]):  # meta 未排序时退化为线性查找
        hits = np.flatnonzero(codes == int(code))
        idx = int(hits[0]) if hits.size else codes.size
    if idx >= codes.size or int(codes[idx]) != int(code):
        return 0, 0
    return _meta_int(meta["ipo_date"].iloc[idx]), _meta_int(meta["out_date"].iloc[idx])


def _open_range(cal: Calendar, lo: int, hi: int) -> tuple[int, int, int]:
    """交易日历上 ``[lo, hi]`` 区间：返回 ``(首个交易日, 末个交易日, 交易日数)``；没有交易日时全 0。"""
    if hi < lo:
        return 0, 0, 0
    opens = np.asarray(cal.dates, dtype=np.int64)
    i0 = int(np.searchsorted(opens, lo, side="left"))
    i1 = int(np.searchsorted(opens, hi, side="right"))
    if i1 <= i0:
        return 0, 0, 0
    return int(opens[i0]), int(opens[i1 - 1]), i1 - i0


def _expected_ranges(
    code: int, start: int, end: int, meta: pd.DataFrame | None, cal: Calendar
) -> list[tuple[int, int, int]]:
    """§3.4 的可接受期望区间（1–2 个），每个为 ``(首个交易日, 末个交易日, 交易日数)``。

    区间 = ``[max(start, ipo_date), min(end, 退市前最后一个交易日)]``。实测退市股的最后一行
    有两种情况（见 reports/T05_delivery.md）：2026 年的停牌在 ``out_date`` 前一个交易日；
    2022 年 的在 ``out_date`` 当天还有一行 ``tradestatus=0`` 的占位行。两者都接受。
    """
    ipo, out = _meta_dates(meta, int(code))
    lo = max(int(start), ipo) if ipo > 0 else int(start)
    hi = int(end)
    if out > 0:
        try:
            hi = min(hi, cal.prev_open(int(out)))
        except DataSourceError:
            hi = min(hi, int(out) - 1)
    ranges = [_open_range(cal, lo, hi)]
    if out > 0 and int(out) <= int(end) and cal.is_open(int(out)):
        ranges.append(_open_range(cal, lo, int(out)))  # out_date 当天的占位行
    return [item for item in ranges if item[2] > 0]


def _expected_window(code: int, start: int, end: int, meta: pd.DataFrame | None, cal: Calendar) -> tuple[int, int, int]:
    """§3.4 的期望区间（严格口径，不含 out_date 当天的占位行）；没有交易日时返回 ``(0, 0, 0)``。"""
    ranges = _expected_ranges(code, start, end, meta, cal)
    return ranges[0] if ranges else (0, 0, 0)


def _raw_dates(raw: pd.DataFrame | None) -> np.ndarray:
    """原始字符串日线的日期列 → int32 升序数组（缺失或无法解析时返回空数组）。"""
    if raw is None or len(raw) == 0 or "date" not in raw.columns:
        return np.empty(0, dtype=np.int32)
    days = np.array([_parse_int_date(v) for v in raw["date"].tolist()], dtype=np.int64)
    days = days[days > 0]
    return np.sort(days).astype(np.int32)


def check_bars_complete(
    raw: pd.DataFrame | None,
    code: int,
    start: int,
    end: int,
    meta: pd.DataFrame | None,
    cal: Calendar,
) -> bool:
    """§3.4 的单只股票完整性检查（在过滤之前做）。

    - 期望区间 = ``[max(start, ipo_date), min(end, 退市前最后一个交易日)]``；区间内没有交易日 → 完整；
    - BaoStock 停牌日会返回 ``tradestatus=0`` 的行（实测），因此**过滤前**的行数必须等于期望区间内
      的交易日数，且第一天、最后一天与期望区间一致；退市股最后一行可以是 ``out_date`` 前一个交易日，
      也可以是 ``out_date`` 当天的占位行（见 ``_expected_ranges``）；
    - 期望区间内有交易日但返回 0 行 → 不完整（视为请求失败，不得标记为完成）；
    - ``_BS_RETURNS_SUSPEND_ROWS = False``（数据源行为变化时）退化为备用检查：只比较首末日。
    """
    ranges = _expected_ranges(code, start, end, meta, cal)
    if not ranges:
        return True
    days = _raw_dates(raw)
    if days.size == 0:
        return False
    for first_open, last_open, n_expected in ranges:
        if int(days[0]) != first_open or int(days[-1]) != last_open:
            continue
        if _BS_RETURNS_SUSPEND_ROWS and days.size != n_expected:
            continue
        return True
    return False


def _fetch_raw_bars(code: int, start: int, end: int, adjust: str = _BS_ADJUST_NONE) -> pd.DataFrame:
    """单只股票的原始字符串日线（§3.4 第 3 步；失败由 ``bs_query`` 抛 ``DataSourceError``）。"""
    return bs_query(
        "query_history_k_data_plus",
        to_bs_code(int(code)),
        BS_DAILY_FIELDS,
        start_date=_fmt_date(start),
        end_date=_fmt_date(end),
        frequency="d",
        adjustflag=str(adjust),
    )


def _numeric_column(raw: pd.DataFrame, name: str, size: int) -> np.ndarray:
    """取数值列（缺失或空字符串 → 0）；列不存在时返回全 0 数组。"""
    if name not in raw.columns:
        return np.zeros(int(size), dtype=np.float64)
    return pd.to_numeric(raw[name], errors="coerce").fillna(0).to_numpy()


def _bs_bars_frame(raw: pd.DataFrame | None, code: int) -> pd.DataFrame:
    """把 BaoStock 原始字符串日线转成标准列（元；§3.4 第 3 步）。

    只保留 ``tradestatus == 1`` 且 ``volume > 0`` 的行（停牌日不写入）；空字符串视为缺失，
    导致价格/成交缺失的行被剔除并记录日志。
    """
    numeric_names = ("open", "high", "low", "close", "preclose", "volume", "amount")
    if raw is None or len(raw) == 0:
        return pd.DataFrame({name: pd.Series([], dtype="float64") for name in _BAR_STANDARD_COLUMNS})
    missing_cols = [name for name in ("date", *numeric_names) if name not in raw.columns]
    if missing_cols:
        raise DataIntegrityError(f"BaoStock 日线缺少列：{missing_cols}")
    days = np.array([_parse_int_date(v) for v in raw["date"].tolist()], dtype=np.int64)
    is_st = _numeric_column(raw, "isST", days.size)
    values = {name: pd.to_numeric(raw[name], errors="coerce").to_numpy(dtype=np.float64) for name in numeric_names}
    # 以"当天有成交"为准（volume > 0）：个别股票被 BaoStock 标成 tradestatus=0 但当天实际有成交
    # （如 600647 的 2024-06-13：tradestatus=0、volume=2,621,826、close=1.79），只按 tradestatus 过滤会漏掉
    # 真实交易日，使下一行的复权比例 r = 前收 / preclose 失真（T04-3）；真正的停牌日 volume 为空或 0。
    traded = (days > 0) & np.isfinite(values["volume"]) & (values["volume"] > 0)
    finite = np.logical_and.reduce([np.isfinite(arr) for arr in values.values()])
    dropped = traded & ~finite
    if dropped.any():
        logger.warning("代码 %06d 有 %d 行 tradestatus=1 但价格或成交为空，已剔除", int(code), int(dropped.sum()))
    keep = traded & finite
    out = pd.DataFrame({"code": np.full(int(keep.sum()), int(code), dtype=np.int64), "date": days[keep]})
    for name in numeric_names:
        out[name] = values[name][keep]
    out["is_st"] = (is_st[keep] != 0).astype(np.int8)
    return out.loc[:, list(_BAR_STANDARD_COLUMNS)]


def fetch_bars_baostock(codes: list[int], start: int, end: int) -> pd.DataFrame:
    """逐只拉取不复权日线并转成标准列（§3.4 第 3 步；T07 的缺口回补也用它）。

    需要已在 ``bs_session`` 中（或由 ``bs_query`` 自动登录）；任何请求失败都抛
    ``DataSourceError``（不返回部分结果）。返回值按 (code, date) 升序，单位为元 / 股。
    """
    frames: list[pd.DataFrame] = []
    for code in codes:
        frame = _bs_bars_frame(_fetch_raw_bars(int(code), start, end), int(code))
        if len(frame):
            frames.append(frame)
    if not frames:
        return pd.DataFrame({name: pd.Series([], dtype="float64") for name in _BAR_STANDARD_COLUMNS})
    out = pd.concat(frames, ignore_index=True)
    return out.sort_values(["code", "date"], kind="stable").reset_index(drop=True)


def _frames_identical(a: pd.DataFrame | None, b: pd.DataFrame | None) -> bool:
    """两次原始返回是否逐单元格完全相同（列名、行数、每个值）。"""
    if a is None or b is None:
        return a is None and b is None
    if a.shape != b.shape or list(a.columns) != list(b.columns):
        return False
    left = a.fillna("").astype(str).to_numpy()
    right = b.fillna("").astype(str).to_numpy()
    return bool((left == right).all())


def _fetch_bars_checked(
    code: int, start: int, end: int, meta: pd.DataFrame | None, cal: Calendar
) -> tuple[pd.DataFrame | None, str]:
    """拉取 + 完整性检查（§3.4）：返回 ``(原始表, 警告)``；放弃时返回 ``(None, 原因)``。

    - 不完整则重新请求；**连续两次结果完全相同**的不完整结果接受并给出警告；
    - 最多请求 ``_BARS_MAX_ATTEMPTS`` 次，仍不一致/不完整 → 交给 retry；
    - 期望区间内有交易日但返回 0 行：视为请求失败，直接进 retry（不套用“两次相同即接受”）。
    """
    ranges = _expected_ranges(code, start, end, meta, cal)
    n_expected = min((item[2] for item in ranges), default=0)
    previous: pd.DataFrame | None = None
    for attempt in range(1, _BARS_MAX_ATTEMPTS + 1):
        raw = _fetch_raw_bars(code, start, end)
        if n_expected > 0 and len(raw) == 0:
            logger.warning("代码 %06d 第 %d 次请求返回 0 行（期望 %d 个交易日）", int(code), attempt, n_expected)
            previous = raw
            continue
        if check_bars_complete(raw, code, start, end, meta, cal):
            return raw, ""
        if previous is not None and _frames_identical(previous, raw):
            message = (
                f"代码 {int(code):06d} 连续两次返回相同的不完整历史"
                f"（期望 {n_expected} 行，实得 {len(raw)} 行），已接受"
            )
            logger.warning(message)
            return raw, message
        previous = raw
    return None, f"代码 {int(code):06d} 连续 {_BARS_MAX_ATTEMPTS} 次未通过完整性检查（期望 {n_expected} 行）"


def _batch_dir() -> Path:
    """冷启动批次目录 ``data/coldstart``（§3.2）。"""
    return config.PATHS.data_dir / "coldstart"


def _batch_files() -> list[Path]:
    """按批次编号升序返回已写入的批次文件。"""
    directory = _batch_dir()
    if not directory.exists():
        return []
    return sorted(directory.glob(f"{_BATCH_PREFIX}*.parquet"))


def _next_batch_index() -> int:
    """下一个批次编号（已有批次的最大编号 + 1；续传时不覆盖旧批次文件）。"""
    used: list[int] = []
    for path in _batch_files():
        tail = path.stem[len(_BATCH_PREFIX) :]
        if tail.isdigit():
            used.append(int(tail))
    return max(used) + 1 if used else 0


def _write_batch(index: int, table: pa.Table) -> Path:
    """原子写入 ``data/coldstart/batch_XXXX.parquet``（必须写成功后才能更新 codes_done）。"""
    return _write_atomic(_as_daily(table), _batch_dir() / f"{_BATCH_PREFIX}{index:04d}.parquet")


def _reset_batch_dir() -> None:
    """删除冷启动批次目录（合并成功后清理，§3.4 第 6 步）。"""
    directory = _batch_dir()
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)


def _empty_daily() -> pa.Table:
    """空的 SCHEMA 表。"""
    return pa.table({name: pa.array([], type=SCHEMA.field(name).type) for name in SCHEMA.names})


def _concat_daily_tables(tables: list[pa.Table]) -> pa.Table:
    """把多张 SCHEMA 表拼成一张并按 (code, date) 升序；空列表返回空表。"""
    if not tables:
        return _empty_daily()
    if len(tables) == 1:
        return _sort_daily(tables[0].cast(SCHEMA))
    return _sort_daily(pa.concat_tables([table.cast(SCHEMA) for table in tables]))


def _fetch_batch_frames(
    codes: list[int], start: int, end: int, meta, cal, warnings: list[str]
) -> tuple[list[pa.Table], list[int], list[int]]:
    """逐只拉取一批代码：返回 (SCHEMA 表列表, 成功的代码, 失败的代码)。"""
    tables: list[pa.Table] = []
    done: list[int] = []
    failed: list[int] = []
    for code in codes:
        try:
            raw, warning = _fetch_bars_checked(code, start, end, meta, cal)
        except DataSourceError as exc:
            raw, warning = None, f"代码 {int(code):06d} 请求失败：{_short_error(exc)}"
        if warning:
            warnings.append(warning)
        if raw is None:
            failed.append(int(code))
            continue
        frame = _bs_bars_frame(raw, int(code))
        done.append(int(code))
        if len(frame):
            tables.append(normalize_bars(frame))
    return tables, done, failed


def _process_batches(
    todo: list[int], start: int, end: int, meta, cal, state: dict, warnings: list[str]
) -> list[int]:
    """§3.4 第 3–5 步：每批 ``BS_RELOGIN_EVERY`` 只；先写批次文件、再更新 codes_done；失败的进 retry。"""
    cs = state["cold_start"]
    batch_size = max(int(config.BS_RELOGIN_EVERY), 1)
    retry: list[int] = []
    for offset in range(0, len(todo), batch_size):
        batch = todo[offset : offset + batch_size]
        tables, done, failed = _fetch_batch_frames(batch, start, end, meta, cal, warnings)
        retry.extend(failed)
        if done:
            index = _next_batch_index()
            _write_batch(index, _concat_daily_tables(tables))  # 先写批次文件
            cs["codes_done"] = list(cs.get("codes_done", [])) + done
            logger.info(
                "冷启动批次 %04d：完成 %d 只（累计 %d），本批待重试 %d 只",
                index,
                len(done),
                len(cs["codes_done"]),
                len(failed),
            )
        cs["retry"] = list(retry)
        save_state(state)  # 写入成功后再更新 codes_done
    return retry


def _retry_round(
    retry: list[int], start: int, end: int, meta, cal, state: dict, warnings: list[str]
) -> list[int]:
    """§3.4 第 5 步：全部批次结束后集中重试一轮；成功的写入重试批次，仍失败的记入 failed。"""
    cs = state["cold_start"]
    if not retry:
        cs["retry"] = []
        cs["failed"] = []
        save_state(state)
        return []
    tables, done, failed = _fetch_batch_frames(retry, start, end, meta, cal, warnings)
    if done:
        _write_batch(_next_batch_index(), _concat_daily_tables(tables))
        cs["codes_done"] = list(cs.get("codes_done", [])) + done
    cs["retry"] = []
    cs["failed"] = failed
    save_state(state)
    logger.info(
        "冷启动集中重试：成功 %d 只，仍失败 %d 只%s",
        len(done),
        len(failed),
        f"（{failed[:10]}）" if failed else "",
    )
    return failed


def _writer_kwargs(delta: bool) -> dict:
    """``ParquetWriter`` 的构造参数（``row_group_size`` 是 ``write_table`` 的参数，不能在构造函数里）。"""
    params = _daily_kwargs(delta)
    params.pop("row_group_size", None)
    return params


def _unlink_quiet(path: Path) -> None:
    """删除临时文件；文件仍被占用（Windows 上常见）时忽略，避免掩盖原始异常。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("删除临时文件失败：%s", path.name)


def _code_slabs(path: Path) -> dict[int, tuple[int, int]]:
    """读批次文件的 code 列，返回 ``{code: (起始行, 结束行)}``（要求行按 code 升序、同一 code 连续）。"""
    codes = pq.read_table(path, columns=["code"]).column("code").to_numpy(zero_copy_only=False)
    starts, ends = _code_runs(codes)
    return {int(codes[s]): (int(s), int(e)) for s, e in zip(starts, ends)}


def _rewrite_delta(path: Path) -> None:
    """把已写好的 ``daily.parquet.tmp`` 流式重写为价格列 DELTA 编码（§3.8 的 100MB 上限）。

    读句柄必须在 ``os.replace`` 之前关闭，否则 Windows 上无法替换目标文件。
    """
    new_tmp = path.with_name(path.name + ".delta")
    try:
        with pq.ParquetWriter(new_tmp, SCHEMA, **_writer_kwargs(True)) as writer:
            for table in _iter_file_batches(path):
                writer.write_table(table)
        os.replace(new_tmp, path)
    except Exception:
        _unlink_quiet(new_tmp)
        raise
    _release_arrow_memory()


def _finalize_daily_tmp(tmp: Path, rows: int) -> tuple[int, float]:
    """超过 ``MAX_FILE_MB`` 时改用 DELTA 编码重写 tmp，然后原子替换 daily.parquet（旧文件改名 .bak）。"""
    daily = config.PATHS.daily_file
    if tmp.stat().st_size > config.STRATEGY.MAX_FILE_MB * 1024 * 1024:
        logger.info("daily.parquet 超过 %.0fMB，价格列改用 DELTA 编码重写", config.STRATEGY.MAX_FILE_MB)
        _rewrite_delta(tmp)
    size_mb = tmp.stat().st_size / (1024.0 * 1024.0)
    if daily.exists():
        os.replace(daily, daily.with_name(daily.name + ".bak"))
    os.replace(tmp, daily)
    return int(rows), round(size_mb, 3)


def _iter_batch_groups(batch_files: list[Path]):
    """按 code 升序产生 ``(code, 该代码的全部行)``：同一代码出现在多个批次时取后写入的那一份。"""
    slabs: dict[int, tuple[int, int, int]] = {}
    for idx, path in enumerate(batch_files):
        for code, (begin, end) in _code_slabs(path).items():
            slabs[code] = (idx, begin, end)
    cache: dict[int, pa.Table] = {}
    for code in sorted(slabs):
        idx, begin, end = slabs[code]
        if idx not in cache:
            if len(cache) >= _MERGE_CACHE_FILES:
                cache.pop(next(iter(cache)))
            cache[idx] = pq.read_table(batch_files[idx]).cast(SCHEMA)
        yield code, cache[idx].slice(begin, end - begin)


def _iter_existing_groups(path: Path):
    """流式读已有 daily.parquet，按 code 升序产生 ``(code, 该代码的行)``（每次只保留一到两块）。"""
    pending: pa.Table | None = None
    for chunk in itertools.chain(_iter_file_batches(path), [None]):
        if chunk is not None:
            pending = chunk if pending is None or pending.num_rows == 0 else pa.concat_tables([pending, chunk])
            if pending.num_rows == 0:
                continue
            codes = pending.column("code").to_numpy(zero_copy_only=False)
            starts, ends = _code_runs(codes)
            last = len(starts) - 1  # 最后一只可能被截断，留到下一块
            for i in range(last):
                yield int(codes[starts[i]]), pending.slice(int(starts[i]), int(ends[i] - starts[i]))
            tail = int(starts[last])
            pending = pending.slice(tail) if tail < pending.num_rows else None
        elif pending is not None and pending.num_rows:
            codes = pending.column("code").to_numpy(zero_copy_only=False)
            starts, ends = _code_runs(codes)
            for s, e in zip(starts, ends):
                yield int(codes[s]), pending.slice(int(s), int(e - s))
            pending = None


def _merge_code_rows(old: pa.Table, new: pa.Table) -> pa.Table:
    """同一代码的两组行按 date 归并（新数据优先），按 date 升序、主键唯一。"""
    merged = pa.concat_tables([old, new])
    dates = merged.column("date").to_numpy(zero_copy_only=False)
    order = np.lexsort((np.arange(merged.num_rows), dates))  # 稳定：同一 date 上 old 在前、new 在后
    sorted_dates = dates[order]
    keep = np.ones(order.size, dtype=bool)
    keep[:-1] = sorted_dates[:-1] != sorted_dates[1:]
    return merged.take(pa.array(order[keep], type=pa.int64()))


def _merge_group_streams(existing: Path, batch_files: list[Path]):
    """按 ``(code, date)`` 归并“已有 daily”与“新批次”两个升序分组流：同一主键新数据优先。"""
    old_groups = _iter_existing_groups(existing)
    new_groups = _iter_batch_groups(batch_files)
    cur_old = next(old_groups, None)
    cur_new = next(new_groups, None)
    while cur_old is not None or cur_new is not None:
        if cur_new is not None and (cur_old is None or cur_new[0] < cur_old[0]):
            yield cur_new
            cur_new = next(new_groups, None)
        elif cur_old is not None and (cur_new is None or cur_old[0] < cur_new[0]):
            yield cur_old
            cur_old = next(old_groups, None)
        else:
            yield cur_new[0], _merge_code_rows(cur_old[1], cur_new[1])  # 同一代码：逐日归并
            cur_old = next(old_groups, None)
            cur_new = next(new_groups, None)


def _write_groups(writer: pq.ParquetWriter, groups) -> int:
    """把 ``(code, 行)`` 分组按顺序写入 ``writer``（攒够 ``_MERGE_ROW_GROUP`` 行写一个 row group）；返回行数。"""
    buffer: list[pa.Table] = []
    buffered = 0
    written = 0
    for _, table in groups:
        if table.num_rows == 0:
            continue
        buffer.append(table)
        buffered += table.num_rows
        if buffered >= _MERGE_ROW_GROUP:
            writer.write_table(pa.concat_tables(buffer))
            written += buffered
            buffer, buffered = [], 0
    if buffered:
        writer.write_table(pa.concat_tables(buffer))
        written += buffered
    return written


def _merge_coldstart(batch_files: list[Path]) -> tuple[int, float]:
    """流式合并全部批次（§3.4 第 6 步）：按 code 升序逐只写出，内存只保留少数批次文件。"""
    daily = config.PATHS.daily_file
    tmp = daily.with_name(daily.name + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        with pq.ParquetWriter(tmp, SCHEMA, **_writer_kwargs(False)) as writer:
            rows = _write_groups(writer, _iter_batch_groups(batch_files))
            if not rows:
                writer.write_table(_empty_daily())
        return _finalize_daily_tmp(tmp, rows)
    except Exception:
        _unlink_quiet(tmp)
        raise


def _merge_streams(existing: Path, batch_files: list[Path]) -> tuple[int, float]:
    """把新批次流式并入已有 daily.parquet：两边都按 code 升序读、逐只写出，同一代码新数据优先。"""
    daily = config.PATHS.daily_file
    tmp = daily.with_name(daily.name + ".tmp")
    try:
        with pq.ParquetWriter(tmp, SCHEMA, **_writer_kwargs(False)) as writer:
            rows = _write_groups(writer, _merge_group_streams(existing, batch_files))
            if not rows:
                writer.write_table(_empty_daily())
        return _finalize_daily_tmp(tmp, rows)
    except Exception:
        _unlink_quiet(tmp)
        raise


def _merge_batches(batch_files: list[Path]) -> tuple[int, float]:
    """合并批次文件到 daily.parquet（§3.4 第 6 步）：全新库直接流式写；已有库时与旧行流式归并。"""
    if not batch_files:
        raise DataSourceError("没有可合并的冷启动批次文件")
    if config.PATHS.daily_file.exists():
        return _merge_streams(config.PATHS.daily_file, batch_files)
    return _merge_coldstart(batch_files)


def _daily_stats() -> tuple[int, float]:
    """现有 daily.parquet 的行数与大小（MB）；文件不存在时返回 ``(0, 0.0)``。"""
    path = config.PATHS.daily_file
    if not path.exists():
        return 0, 0.0
    return int(pq.ParquetFile(path).metadata.num_rows), path.stat().st_size / (1024.0 * 1024.0)


def _write_coldstart_gbase() -> int:
    """冷启动：g_base 全部为 1（每只股票在库中第一根 K 线处的因子，§3.3）；返回代码数。

    已有 g_base 的股票保留原锚点（补跑场景），只有新股票写 1。
    """
    table = pq.read_table(config.PATHS.daily_file, columns=["code"])
    codes = np.unique(table.column("code").to_numpy(zero_copy_only=False)).astype(np.int64)
    values = np.ones(codes.size, dtype=np.float64)
    existing = read_gbase()
    if len(existing):
        mapping = dict(zip(existing["code"].astype(np.int64), existing["g_base"].astype(np.float64)))
        values = np.array([mapping.get(int(code), 1.0) for code in codes], dtype=np.float64)
    write_gbase(pd.DataFrame({"code": codes, "g_base": values}))
    return int(codes.size)


def _hist_from_em(raw: pd.DataFrame) -> pd.DataFrame:
    """东财历史日线（列名为中文）→ 标准列：价格元、volume 手→股、amount 元。"""
    required = ["日期", "开盘", "最高", "最低", "收盘", "成交量", "成交额"]
    missing = [col for col in required if col not in raw.columns]
    if missing:
        raise DataSourceError(f"东财历史日线缺少列：{missing}")
    return pd.DataFrame(
        {
            "date": np.array([_parse_int_date(v) for v in raw["日期"].tolist()], dtype=np.int64),
            "open": pd.to_numeric(raw["开盘"], errors="coerce").to_numpy(np.float64),
            "high": pd.to_numeric(raw["最高"], errors="coerce").to_numpy(np.float64),
            "low": pd.to_numeric(raw["最低"], errors="coerce").to_numpy(np.float64),
            "close": pd.to_numeric(raw["收盘"], errors="coerce").to_numpy(np.float64),
            "volume": pd.to_numeric(raw["成交量"], errors="coerce").to_numpy(np.float64) * 100.0,
            "amount": pd.to_numeric(raw["成交额"], errors="coerce").to_numpy(np.float64),
        }
    )


def _hist_from_sina(raw: pd.DataFrame) -> pd.DataFrame:
    """新浪历史日线（英文列名，volume 已经是股）→ 标准列。"""
    required = ["date", "open", "high", "low", "close", "volume", "amount"]
    missing = [col for col in required if col not in raw.columns]
    if missing:
        raise DataSourceError(f"新浪历史日线缺少列：{missing}")
    return pd.DataFrame(
        {
            "date": np.array([_parse_int_date(v) for v in raw["date"].tolist()], dtype=np.int64),
            "open": pd.to_numeric(raw["open"], errors="coerce").to_numpy(np.float64),
            "high": pd.to_numeric(raw["high"], errors="coerce").to_numpy(np.float64),
            "low": pd.to_numeric(raw["low"], errors="coerce").to_numpy(np.float64),
            "close": pd.to_numeric(raw["close"], errors="coerce").to_numpy(np.float64),
            "volume": pd.to_numeric(raw["volume"], errors="coerce").to_numpy(np.float64),
            "amount": pd.to_numeric(raw["amount"], errors="coerce").to_numpy(np.float64),
        }
    )


def _fetch_hist_em(code: int, start: int, end: int) -> pd.DataFrame:
    """AKShare 东财不复权历史日线（§2.3；akshare 1.20.46+ 的接口名是 ``stock_zh_a_hist_em``）。"""
    ak = _akshare()
    func = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist", None)
    if not callable(func):
        raise DataSourceError("akshare 没有东财历史日线接口（stock_zh_a_hist_em）")
    raw = func(
        symbol=f"{int(code):06d}", period="daily", start_date=str(int(start)), end_date=str(int(end)), adjust=""
    )
    if raw is None or len(raw) == 0:
        raise DataSourceError(f"东财历史日线返回空结果：{int(code):06d}")
    out = _hist_from_em(raw)
    return out[(out["date"] >= int(start)) & (out["date"] <= int(end))].reset_index(drop=True)


def _fetch_hist_sina(code: int, start: int, end: int) -> pd.DataFrame:
    """AKShare 新浪不复权历史日线（东财被限流时的备用源，与交易日历的回退顺序一致）。"""
    raw = _akshare().stock_zh_a_hist_sina(symbol=to_bs_code(int(code)).replace(".", ""))
    if raw is None or len(raw) == 0:
        raise DataSourceError(f"新浪历史日线返回空结果：{int(code):06d}")
    out = _hist_from_sina(raw)
    return out[(out["date"] >= int(start)) & (out["date"] <= int(end))].reset_index(drop=True)


def _fetch_hist_source(code: int, start: int, end: int) -> tuple[pd.DataFrame, str]:
    """跨源核对用的 AKShare 不复权历史（§3.6）：东财优先、失败回退新浪；返回 ``(标准列, 源名)``。

    每次请求后间隔 ≥ 0.5 秒（§2.3）。两个源都失败时抛 ``DataSourceError``。
    """
    errors: list[str] = []
    for name, fetcher in (("em", _fetch_hist_em), ("sina", _fetch_hist_sina)):
        try:
            return fetcher(int(code), int(start), int(end)), name
        except Exception as exc:  # noqa: BLE001 - 任一源失败都尝试下一个
            errors.append(f"{name}：{_short_error(exc)}")
            logger.warning("跨源核对 %s 接口失败（%06d）：%s", name, int(code), _short_error(exc))
        finally:
            _sleep(_CROSSCHECK_INTERVAL)
    raise DataSourceError(f"AKShare 历史日线不可用（{int(code):06d}）：" + "；".join(errors))


def _fetch_hist_akshare(code: int, start: int, end: int) -> pd.DataFrame:
    """跨源核对用的 AKShare 不复权历史（只返回数据，不关心用了哪个源）。"""
    return _fetch_hist_source(code, start, end)[0]


_CROSSCHECK_DETAIL_ROWS: int = 20  # 跨源核对明细最多列出的行数
_CROSSCHECK_SINA_VOL_REL_TOL: float = 0.001  # 新浪回退源：成交量容差放宽到 0.1%（实测与 BaoStock 差 0.01–0.02%）
_HIST_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close")


def _num_or_none(value: object) -> int | None:
    """整数值或 None（NaN / 缺失 → None），用于明细展示。"""
    try:
        if value is None or pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    return int(value)


def _compare_hist(
    code: int, ours: pa.Table, theirs: pd.DataFrame, vol_rel_tol: float = 0.0
) -> tuple[int, int, list[dict]]:
    """按日期并集比较 OHLC（整数分完全相等）与 volume：返回 (比较行数, 不一致行数, 明细)。

    volume 容差 = ``max(1 手, vol_rel_tol × 跨源成交量)``：东财源与库里同样来自「手」→ 容差 1 手；
    新浪回退源的成交量精度较低，用 ``_CROSSCHECK_SINA_VOL_REL_TOL`` 放宽（OHLC 仍必须完全相等）。
    """
    mine = pd.DataFrame(
        {
            "date": ours.column("date").to_numpy(zero_copy_only=False).astype(np.int64),
            "open": ours.column("open").to_numpy(zero_copy_only=False).astype(np.int64),
            "high": ours.column("high").to_numpy(zero_copy_only=False).astype(np.int64),
            "low": ours.column("low").to_numpy(zero_copy_only=False).astype(np.int64),
            "close": ours.column("close").to_numpy(zero_copy_only=False).astype(np.int64),
            "volume": ours.column("volume").to_numpy(zero_copy_only=False).astype(np.int64),
        }
    )
    ak = theirs.loc[:, ["date", *list(_HIST_COLUMNS), "volume"]].copy()
    for col in _HIST_COLUMNS:
        ak[col] = _to_cents(ak[col].to_numpy(np.float64))
    ak["volume"] = _round_half_up(ak["volume"].to_numpy(np.float64))
    merged = mine.merge(ak, on="date", how="outer", suffixes=("", "_ak"), indicator=True)
    both = merged["_merge"].to_numpy() == "both"
    bad = ~both
    for col in _HIST_COLUMNS:
        bad |= both & (merged[col].to_numpy(np.float64) != merged[f"{col}_ak"].to_numpy(np.float64))
    ak_volume = merged["volume_ak"].to_numpy(np.float64)
    volume_tol = np.maximum(float(_CROSSCHECK_VOL_TOL), np.abs(ak_volume) * float(vol_rel_tol))
    bad |= both & (np.abs(merged["volume"].to_numpy(np.float64) - ak_volume) > volume_tol)
    details: list[dict] = []
    for idx in np.flatnonzero(bad)[:_CROSSCHECK_DETAIL_ROWS]:
        row = merged.iloc[int(idx)]
        if row["_merge"] == "right_only":
            reason = "库中缺少该交易日"
        elif row["_merge"] == "left_only":
            reason = "跨源缺少该交易日"
        elif any(row[col] != row[f"{col}_ak"] for col in _HIST_COLUMNS):
            reason = "OHLC 不一致"
        else:
            reason = "成交量不一致"
        details.append(
            {
                "code": int(code),
                "date": _num_or_none(row["date"]),
                "reason": reason,
                "ours": {"open": _num_or_none(row["open"]), "high": _num_or_none(row["high"]),
                         "low": _num_or_none(row["low"]), "close": _num_or_none(row["close"]),
                         "volume": _num_or_none(row["volume"])},
                "akshare": {"open": _num_or_none(row["open_ak"]), "high": _num_or_none(row["high_ak"]),
                            "low": _num_or_none(row["low_ak"]), "close": _num_or_none(row["close_ak"]),
                            "volume": _num_or_none(row["volume_ak"])},
            }
        )
    return int(len(merged)), int(bad.sum()), details


def cross_check(n_codes: int) -> dict:
    """跨源核对（§3.6；T05）：随机抽 ``n_codes`` 只主板股票，与 AKShare 不复权历史比较整个窗口。

    比较规则：OHLC 必须完全相等（整数分）、volume 差 ≤ 1 手（100 股；新浪回退源放宽到 0.1%）；
    日期并集里的缺失行也记为不一致。不一致行占比 > 0.1% 时告警并列出明细。
    随机种子 = 今天，同一天可复现。
    """
    path = config.PATHS.daily_file
    if not path.exists():
        raise DataSourceError("daily.parquet 不存在，无法做跨源核对")
    all_codes = np.unique(pq.read_table(path, columns=["code"]).column("code").to_numpy(zero_copy_only=False))
    n = min(max(int(n_codes), 0), int(all_codes.size))
    rng = np.random.default_rng(_today())
    picked = np.sort(rng.choice(all_codes, size=n, replace=False)) if n else np.empty(0, dtype=np.int64)
    total = mismatch = compared = 0
    details: list[dict] = []
    errors: list[str] = []
    sources: dict[str, int] = {"em": 0, "sina": 0}
    for code in picked:
        ours = pq.read_table(path, filters=[("code", "=", int(code))])
        if ours.num_rows == 0:
            continue
        dates = ours.column("date").to_numpy(zero_copy_only=False).astype(np.int64)
        try:
            theirs, source = _fetch_hist_source(int(code), int(dates.min()), int(dates.max()))
        except DataSourceError as exc:
            errors.append(_short_error(exc))
            continue
        tol = 0.0 if source == "em" else _CROSSCHECK_SINA_VOL_REL_TOL
        rows, bad, items = _compare_hist(int(code), ours, theirs, tol)
        compared += 1
        sources[source] = sources.get(source, 0) + 1
        total += rows
        mismatch += bad
        if len(details) < _CROSSCHECK_DETAIL_ROWS:
            details.extend(items[: _CROSSCHECK_DETAIL_ROWS - len(details)])
    ratio = float(mismatch) / float(total) if total else 0.0
    ok = total > 0 and ratio <= _CROSSCHECK_MAX_RATIO
    if ok:
        logger.info(
            "跨源核对通过：%d 只 / %d 行，不一致 %d 行（%.4f%%），数据源 %s",
            compared, total, mismatch, ratio * 100.0, sources,
        )
    else:
        logger.error(
            "跨源核对不一致行占比 %.4f%%（%d / %d 行，阈值 %.2f%%），数据源 %s，失败代码 %d 只；明细前 5 条：%s",
            ratio * 100.0, mismatch, total, _CROSSCHECK_MAX_RATIO * 100.0, sources, len(errors), details[:5],
        )
    return {
        "n_codes": int(n),
        "compared_codes": int(compared),
        "rows": int(total),
        "mismatch_rows": int(mismatch),
        "mismatch_ratio": round(ratio, 6),
        "threshold": _CROSSCHECK_MAX_RATIO,
        "ok": bool(ok),
        "sources": sources,
        "details": details,
        "errors": errors,
    }


def _split_codes(n_extra: int = 3) -> list[int]:
    """挑出库中窗口内送转比例最大的几只股票（r > 1.02），作为复权校验的补充样本。"""
    hist = read_daily(columns=["code", "date", "close", "preclose"])
    codes = hist.column("code").to_numpy(zero_copy_only=False)
    close = hist.column("close").to_numpy(zero_copy_only=False).astype(np.float64)
    pre = hist.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64)
    del hist
    if codes.size < 2:
        return []
    starts, _ = _code_runs(codes)
    ratio = _ex_ratios(codes, close, pre)
    first = np.zeros(codes.size, dtype=bool)
    first[starts] = True
    big = ~first & (ratio > 1.02)
    best: dict[int, float] = {}
    for code, value in zip(codes[big], ratio[big]):
        best[int(code)] = max(best.get(int(code), 0.0), float(value))
    ranked = sorted(best, key=lambda c: (-best[c], c))
    return ranked[: max(int(n_extra), 0)]


def _front_adjusted(code_table: pa.Table, gbase: pd.DataFrame) -> pd.DataFrame:
    """本库推导的前复权收盘价（§3.3 的 ``P^q_s(t) = close_raw × G_s / G_t``）。"""
    table = _sort_daily(code_table)
    g = compute_g(
        table.column("code").to_numpy(zero_copy_only=False),
        table.column("close").to_numpy(zero_copy_only=False).astype(np.float64),
        table.column("preclose").to_numpy(zero_copy_only=False).astype(np.float64),
        gbase,
    )
    close = table.column("close").to_numpy(zero_copy_only=False).astype(np.float64)
    return pd.DataFrame(
        {
            "date": table.column("date").to_numpy(zero_copy_only=False).astype(np.int64),
            "ours": close / 100.0 * g / g[-1],
        }
    )


def verify_adjustment(codes: list[int] | None = None) -> dict:
    """复权校验（§3.3；T05）：本库推导的前复权收盘价 vs BaoStock ``adjustflag=2``。

    默认样本 = 600519、000001、600036 + 窗口内送转比例最大的股票；逐行计算相对误差，
    最大相对误差 > 0.2% 时告警。返回 ``{"ok", "max_rel_err", "threshold", "codes"}``。
    """
    picked = list(_ADJUST_CHECK_CODES) if codes is None else [int(c) for c in codes]
    if codes is None:
        picked += _split_codes()
    hist = read_daily(columns=["code", "date", "close", "preclose"])
    gbase = read_gbase()
    results: list[dict] = []
    max_err = 0.0
    with bs_session():
        for code in dict.fromkeys(picked):
            sub = hist.filter(pc.equal(hist.column("code"), pa.scalar(int(code), pa.int32())))
            if sub.num_rows == 0:
                results.append({"code": int(code), "rows": 0, "max_rel_err": None, "error": "库中没有该股票"})
                continue
            ours = _front_adjusted(sub, gbase)
            try:
                raw = _fetch_raw_bars(int(code), int(ours["date"].iloc[0]), int(ours["date"].iloc[-1]), adjust=_BS_ADJUST_FRONT)
            except DataSourceError as exc:
                results.append({"code": int(code), "rows": 0, "max_rel_err": None, "error": _short_error(exc)})
                continue
            if len(raw) == 0 or "date" not in raw.columns:
                results.append({"code": int(code), "rows": 0, "max_rel_err": None, "error": "BaoStock 前复权返回 0 行"})
                continue
            bao_dates = np.array([_parse_int_date(v) for v in raw["date"].tolist()], dtype=np.int64)
            bao = pd.to_numeric(raw["close"], errors="coerce").to_numpy(np.float64) if len(raw) else np.empty(0)
            merged = ours.merge(pd.DataFrame({"date": bao_dates, "bao": bao}), on="date", how="inner")
            if len(merged) == 0:
                results.append({"code": int(code), "rows": 0, "max_rel_err": None, "error": "没有可比较的日期"})
                continue
            with np.errstate(divide="ignore", invalid="ignore"):
                err = np.abs(merged["ours"].to_numpy() - merged["bao"].to_numpy()) / np.abs(merged["bao"].to_numpy())
            err = err[np.isfinite(err)]
            value = float(err.max()) if err.size else 0.0
            max_err = max(max_err, value)
            results.append({"code": int(code), "rows": int(len(merged)), "max_rel_err": round(value, 8)})
    ok = bool(results) and all(
        item.get("max_rel_err") is not None and item["max_rel_err"] <= _ADJUST_MAX_REL_ERR for item in results
    )
    if ok:
        logger.info("复权校验通过：%d 只，最大相对误差 %.2e（阈值 %.1f%%）", len(results), max_err, _ADJUST_MAX_REL_ERR * 100.0)
    else:
        logger.error("复权校验未通过：最大相对误差 %.4f（阈值 %.1f%%），明细：%s", max_err, _ADJUST_MAX_REL_ERR * 100.0, results)
    return {"ok": bool(ok), "max_rel_err": float(max_err), "threshold": _ADJUST_MAX_REL_ERR, "codes": results}


def _safe_check(name: str, func, warnings: list[str]) -> dict:
    """运行核对步骤（§3.4 第 7 步）；任何异常只记录警告，不中断冷启动。"""
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 - 核对失败不影响建库结果
        message = f"{name}失败：{_short_error(exc)}"
        logger.warning(message)
        warnings.append(message)
        return {"error": _short_error(exc)}


def _run_cold_start_batches(
    todo: list[int], start: int, end: int, meta, cal, state: dict, warnings: list[str]
) -> list[int]:
    """在一个 BaoStock 会话里跑完所有批次并集中重试一轮；返回进入过 retry 的代码。"""
    with bs_session():
        retry_codes = _process_batches(todo, start, end, meta, cal, state, warnings)
        _retry_round(retry_codes, start, end, meta, cal, state, warnings)
    return retry_codes


def _merge_cold_start(warnings: list[str]) -> tuple[int, float, int]:
    """合并批次文件并写 g_base（§3.4 第 6 步）；没有任何批次时保留现有 daily.parquet。"""
    files = _batch_files()
    if files:
        rows, size_mb = _merge_batches(files)
        _reset_batch_dir()
    else:
        message = "本次没有任何批次写入（全部代码失败），daily.parquet 保持不变"
        logger.warning(message)
        warnings.append(message)
        rows, size_mb = _daily_stats()
    gbase_codes = _write_coldstart_gbase() if config.PATHS.daily_file.exists() else 0
    return int(rows), float(size_mb), int(gbase_codes)


def cold_start(resume: bool = True, limit: int | None = None) -> dict:
    """冷启动建库（§3.4；T05）：取历史 → 完整性检查 → 批次文件 → 流式合并 → g_base → 核对。

    - 断点续传：跳过 ``state.json`` 中 ``cold_start.codes_done`` 里的代码；每批**先**原子写入
      ``data/coldstart/batch_XXXX.parquet``，**再**更新 ``codes_done``；
    - ``resume=False`` 清空进度重新开始；``limit`` 只处理前 N 只（试跑）；
    - 全部批次结束后集中重试一轮，仍失败的记入 ``failed``，合并与核对照常进行；
    - 返回任务报告：代码数、行数、retry / failed 代码、重新登录次数、文件大小、耗时、核对结果。
    """
    started = time.perf_counter()
    cal = get_calendar()
    meta = refresh_meta_safe()
    start, end = _cold_start_window(cal)
    codes = _cold_start_codes(meta, start, end, limit)
    state = load_state()
    cs = state["cold_start"]
    if not resume:
        cs.update({"done": False, "codes_done": [], "retry": [], "failed": []})
        _reset_batch_dir()
    done = {int(c) for c in cs.get("codes_done", [])}
    todo = [c for c in codes if c not in done]
    logger.info(
        "冷启动：目标 %d 只（%d–%d），已完成 %d 只，本次待处理 %d 只",
        len(codes), start, end, len(codes) - len(todo), len(todo),
    )
    warnings: list[str] = []
    retry_codes: list[int] = []
    if todo or _batch_files():
        if todo:
            retry_codes = _run_cold_start_batches(todo, start, end, meta, cal, state, warnings)
        rows, size_mb, gbase_codes = _merge_cold_start(warnings)  # 有未合并的批次时也要把合并做完
        cs["done"], cs["retry"], cs["failed"] = True, [], list(cs.get("failed", []))
        save_state(state)
    else:
        rows, size_mb = _daily_stats()
        gbase_codes = int(len(read_gbase()))
    stats = bs_stats()
    report = {
        "start": int(start), "end": int(end), "limit": limit, "codes_total": len(codes),
        "codes_processed": len(todo), "codes_done": len(cs.get("codes_done", [])),
        "rows": int(rows), "file_mb": round(float(size_mb), 2), "gbase_codes": int(gbase_codes),
        "retry": [int(c) for c in retry_codes], "failed": [int(c) for c in cs.get("failed", [])],
        "logins": int(stats["logins"]), "relogins": int(stats["relogins"]), "requests": int(stats["requests"]),
        "warnings": list(warnings),
        "cross_check": _safe_check("跨源核对", lambda: cross_check(int(config.STRATEGY.CROSS_CHECK_N_COLDSTART)), warnings),
        "adjust_check": _safe_check("复权校验", verify_adjustment, warnings),
        "seconds": round(time.perf_counter() - started, 1),
    }
    logger.info(
        "冷启动完成：%d 行，%.2fMB，retry %d 只，failed %d 只，重新登录 %d 次，耗时 %.1f 秒",
        report["rows"], report["file_mb"], len(report["retry"]), len(report["failed"]), report["relogins"], report["seconds"],
    )
    return report


# ---------------------------------------------------------------------------
# 每日增量更新（§3.5；T07）
# ---------------------------------------------------------------------------

_PENDING_VERIFY_MAX: int = 50  # §3.5 第 7 步：每次最多校验 50 只
_PENDING_VERIFY_BARS: int = 30  # §3.3：重拉该股最近 30 根 K 线校正
_PENDING_VERIFY_DAYS: int = 90  # 重拉时的自然日回看（≈ 60 个交易日，足以覆盖 30 根）


def _active_codes(meta: pd.DataFrame | None, start: int, end: int) -> list[int]:
    """窗口内可能有交易的代码：优先用 meta（§3.1），没有 meta 时退回库中已有的代码。"""
    if meta is not None and len(meta):
        return _cold_start_codes(meta, int(start), int(end), None)
    table = read_daily(columns=["code"])
    return sorted(np.unique(table.column("code").to_numpy(zero_copy_only=False)).astype(int).tolist())


def _today_rows(today: int, source: str, warnings: list[str]) -> pd.DataFrame:
    """§3.5 第 2 步：获取今天的数据。``em`` / ``tx`` = 网页快照适配器；``bs`` = BaoStock 逐只补跑。"""
    adapter = _SNAPSHOT_ADAPTERS.get(source)
    if adapter is not None:
        return adapter(int(today))
    if source != "bs":
        raise ValueError(f"未知数据源：{source!r}（只支持 em / tx / bs）")
    codes = _active_codes(_load_meta(), today, today)
    with bs_session():
        frame = fetch_bars_baostock(codes, int(today), int(today))
    if len(frame) == 0:
        raise DataIntegrityError(f"BaoStock 补跑没有返回 {today} 的任何数据")
    _check_snapshot_rows(frame, int(today), warnings)  # §3.5 2a：与快照路径相同的股票数检查
    warnings.append("数据源：BaoStock 补跑")
    logger.info("BaoStock 补跑完成（%d）：%d 只", today, len(frame))
    return frame


def _gap_days(cal: Calendar, max_date: int, prev: int) -> list[int]:
    """库中缺失的交易日：``(max_date, prev]`` 内的交易日（升序）。"""
    return [int(d) for d in np.asarray(cal.dates) if int(max_date) < int(d) <= int(prev)]


def _check_gap_rows(table: pa.Table, days: list[int], warnings: list[str]) -> None:
    """全市场缺口回补的完整性检查（§3.5 第 3 步）：每个缺失交易日都有数据且股票数够。

    股票数与 ``validate_snapshot`` 的口径相同：≥ 0.9 × 最近 5 日平均成交股票数；没有历史数据时只警告。
    不满足抛出 ``DataIntegrityError``：今天的数据也不写入，state 不更新。
    """
    if not days or table.num_rows == 0:
        raise DataIntegrityError(f"全市场缺口回补没有返回数据（缺失交易日 {days}）")
    dates = table.column("date").to_numpy(zero_copy_only=False)
    present, counts = np.unique(dates, return_counts=True)
    per_day = {int(d): int(c) for d, c in zip(present, counts)}
    missing = [d for d in days if per_day.get(d, 0) == 0]
    if missing:
        raise DataIntegrityError(f"全市场缺口回补缺少交易日：{missing}（应覆盖 {days}）")
    avg = _recent_avg_stock_count(int(days[0]))
    if avg is None:
        warnings.append("没有历史成交记录，跳过回补股票数检查")
        return
    short = [(d, per_day.get(d, 0)) for d in days if per_day.get(d, 0) < _SNAPSHOT_MIN_ROW_RATIO * avg]
    if short:
        raise DataIntegrityError(
            f"全市场缺口回补股票数不足：{short[:5]} 只 < {_SNAPSHOT_MIN_ROW_RATIO:.0%} × 最近 5 日平均 {avg:.0f} 只"
        )


def _market_gap_rows(last: pd.DataFrame, prev: int, meta, cal: Calendar, warnings: list[str]) -> pa.Table:
    """§3.5 第 3 步：库中最大日期 < 上一交易日 → 用 BaoStock 回补 ``[最大日期+1, 上一交易日]``。

    回补结果必须覆盖每个缺失的交易日且股票数达标（``_check_gap_rows``），否则抛出
    ``DataIntegrityError``，不写库、不更新 state。
    """
    max_date = int(last["date"].max()) if len(last) else 0
    if max_date == 0 or max_date >= int(prev):
        return _empty_daily()
    try:
        start = cal.next_open(max_date)
    except DataSourceError:
        start = _shift_days(max_date, 1)
    days = _gap_days(cal, max_date, int(prev))
    codes = _active_codes(meta, start, prev)
    with bs_session():
        frame = fetch_bars_baostock(codes, start, int(prev))
    if len(frame) == 0:
        raise DataIntegrityError(f"全市场缺口 {start}–{prev} 回补没有返回任何数据（缺失交易日 {days}）")
    table = normalize_bars(frame)
    _check_gap_rows(table, days, warnings)
    message = f"全市场缺口回补 {start}–{prev}：{table.num_rows} 行、{frame['code'].nunique()} 只"
    warnings.append(message)
    logger.warning(message)
    return table


def _single_gap_rows(last: pd.DataFrame, raw_rows: pd.DataFrame, prev: int, warnings: list[str]) -> pa.Table:
    """§3.5 第 4 步：今天有成交但库中最后日期 < 上一交易日的股票 → 用 BaoStock 回补单只缺口。

    只返回停牌记录（过滤后为空）说明是正常停牌，不写入；新上市（库中没有记录）的股票不补。
    """
    if len(last) == 0 or len(raw_rows) == 0:
        return _empty_daily()
    last_map = {int(code): int(day) for code, day in zip(last["code"], last["date"])}
    gaps = [
        int(code)
        for code in sorted({int(c) for c in raw_rows["code"].tolist()})
        if int(code) in last_map and last_map[int(code)] < int(prev)
    ]
    tables: list[pa.Table] = []
    with bs_session():
        for code in gaps:
            start = _shift_days(last_map[code], 1)
            frame = fetch_bars_baostock([code], start, int(prev))
            if len(frame) == 0:
                continue  # 正常停牌
            tables.append(normalize_bars(frame))
    if tables:
        message = f"单只缺口回补 {len(tables)} 只：{gaps}"
        warnings.append(message)
        logger.info("单只缺口回补 %d 只：%s", len(tables), gaps[:20])
    return _concat_daily_tables(tables)


def _detect_ex_events(last: pd.DataFrame, raw_rows: pd.DataFrame) -> tuple[list[tuple[int, float]], list[int]]:
    """§3.5 第 5 步：库中最后收盘价与今日 ``preclose`` 相差 ≥ 1 分 → 除权事件；r 越界 → pending_verify。"""
    if len(last) == 0 or len(raw_rows) == 0 or "preclose" not in raw_rows.columns:
        return [], []
    snap = pd.DataFrame(
        {
            "code": pd.to_numeric(raw_rows["code"], errors="coerce").to_numpy(np.int64),
            "preclose": pd.to_numeric(raw_rows["preclose"], errors="coerce").to_numpy(np.float64),
        }
    )
    merged = snap.merge(last.loc[:, ["code", "close"]], on="code", how="inner")
    merged_codes = pd.to_numeric(merged["code"], errors="coerce").to_numpy(np.int64)
    pre_c = _to_cents(merged["preclose"].to_numpy(np.float64))
    last_c = pd.to_numeric(merged["close"], errors="coerce").to_numpy(np.int64)
    changed = (pre_c > 0) & (np.abs(pre_c - last_c) >= 1)
    events: list[tuple[int, float]] = []
    pending: list[int] = []
    for code, pre, close in zip(merged_codes[changed], pre_c[changed], last_c[changed]):
        ratio = float(close) / float(pre)
        events.append((int(code), round(ratio, 6)))
        if not (G_ANOMALY_MIN <= ratio <= G_ANOMALY_MAX):
            pending.append(int(code))
    if events:
        logger.info("今日除权事件 %d 只（比例越界 %d 只）", len(events), len(pending))
    return events, pending


def _verify_pending(codes: list[int], today: int, warnings: list[str]) -> tuple[list[pa.Table], list[int]]:
    """§3.5 第 7 步：用 BaoStock 重拉最近 30 根 K 线校正 ``pending_verify`` 中的股票（最多 50 只）。

    返回 ``(需要并入库的表, 仍需保留在 pending_verify 的代码)``；取数失败或没有数据的代码保留下来。
    """
    selected = [int(code) for code in codes][: min(len(codes), _PENDING_VERIFY_MAX)]
    still = [int(code) for code in codes][len(selected) :]
    tables: list[pa.Table] = []
    if not selected:
        return tables, still
    start = _shift_days(int(today), -_PENDING_VERIFY_DAYS)
    with bs_session():
        for code in selected:
            try:
                frame = fetch_bars_baostock([code], start, int(today))
            except DataSourceError as exc:
                warnings.append(f"pending_verify 校验失败（{code:06d}）：{_short_error(exc)}")
                still.append(code)
                continue
            if len(frame) == 0:
                warnings.append(f"pending_verify 校验无数据（{code:06d}）")
                still.append(code)
                continue
            tables.append(normalize_bars(frame.sort_values("date").tail(_PENDING_VERIFY_BARS)))
    if tables:
        logger.info("pending_verify 已用 BaoStock 重拉校正 %d 只，仍保留 %d 只", len(tables), len(still))
    return tables, still


def _merge_new_rows(tables: list[pa.Table]) -> int:
    """把若干新行（SCHEMA 表，新数据优先）按主键流式并入 daily.parquet；返回写入的主键数。"""
    tables = [table.cast(SCHEMA) for table in tables if table.num_rows]
    if not tables:
        return 0
    merged = upsert(_empty_daily(), _sort_daily(pa.concat_tables(tables)))
    path = config.PATHS.daily_file
    if not path.exists():
        write_daily(merged)
        return int(merged.num_rows)
    tmp = config.PATHS.data_dir / "update_new.parquet"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        pq.write_table(merged, tmp, **_WRITE_PARAMS)
        _merge_streams(path, [tmp])
    finally:
        _unlink_quiet(tmp)
    _release_arrow_memory()
    return int(merged.num_rows)


def _prune_account(
    new_base: dict[int, float], base_map: dict[int, float], code: int,
    dates: np.ndarray, close_c: np.ndarray, pre_c: np.ndarray, min_date: int,
) -> tuple[int, int]:
    """单只股票：返回 ``(行数, 保留行数)``，并把删除后第一根 K 线处的 G 写入 ``new_base``（§3.3 锚点）。"""
    g = compute_g(
        np.full(dates.size, int(code), dtype=np.int64),
        close_c.astype(np.float64),
        pre_c.astype(np.float64),
        base_map.get(int(code), 1.0),
    )
    keep = dates >= int(min_date)
    if keep.any():
        new_base[int(code)] = float(g[int(np.argmax(keep))])
    return int(dates.size), int(keep.sum())


def _prune_scan(min_date: int, base_map: dict[int, float]) -> tuple[dict[int, float], int, int]:
    """按行组分块扫描全库并计算删除后的 g_base（内存有界）；返回 ``(新 g_base, 总行数, 保留行数)``。"""
    new_base: dict[int, float] = {}
    total = kept = 0
    carry: dict[str, np.ndarray] | None = None
    columns = ("code", "date", "close", "preclose")
    chunks = itertools.chain(
        _iter_file_batches(config.PATHS.daily_file, list(columns)), [None]
    )
    for table in chunks:
        parts = [carry] if carry is not None else []
        carry = None
        if table is not None:
            parts.append({name: table.column(name).to_numpy(zero_copy_only=False) for name in columns})
        if not parts:
            continue
        block = {
            name: np.concatenate([part[name] for part in parts]) if len(parts) > 1 else parts[0][name]
            for name in columns
        }
        starts, ends = _code_runs(np.asarray(block["code"]))
        complete = len(starts) - 1 if table is not None else len(starts)  # 最后一只可能被截断，留到下一块
        for index in range(complete):
            start, end = int(starts[index]), int(ends[index])
            rows, kept_rows = _prune_account(
                new_base, base_map, int(block["code"][start]),
                block["date"][start:end], block["close"][start:end], block["preclose"][start:end], min_date,
            )
            total += rows
            kept += kept_rows
        if table is not None and complete < len(starts):
            tail = int(starts[complete])
            carry = {name: block[name][tail:] for name in columns}
    return new_base, total, kept


def _prune_daily(min_date: int) -> tuple[int, int]:
    """§3.5 第 6 步：删除 ``date < min_date`` 的行；删除前先更新 g_base（§3.3），保证剩余行的 G 不变。

    扫描与过滤都按行组分块流式进行（不在内存里保留整表），返回 ``(删除行数, 剩余行数)``。
    """
    path = config.PATHS.daily_file
    if not path.exists():
        return 0, 0
    oldest = _oldest_date(path)
    if oldest is not None and oldest >= int(min_date):
        return 0, int(pq.ParquetFile(path).metadata.num_rows)
    gbase_existing = read_gbase()
    base_map = {int(c): float(g) for c, g in zip(gbase_existing["code"], gbase_existing["g_base"])}
    new_base, total, kept = _prune_scan(int(min_date), base_map)
    if kept == total:
        return 0, total
    tmp = path.with_name(path.name + ".tmp")
    try:
        with pq.ParquetWriter(tmp, SCHEMA, **_writer_kwargs(False)) as writer:
            for table in _iter_file_batches(path):
                filtered = table.filter(pc.greater_equal(table.column("date"), pa.scalar(int(min_date), pa.int32())))
                if filtered.num_rows:
                    writer.write_table(filtered)
    except Exception:
        _unlink_quiet(tmp)
        raise
    gbase = pd.DataFrame(
        {"code": pd.Series(list(new_base.keys()), dtype="int32"), "g_base": pd.Series(list(new_base.values()), dtype="float64")}
    )
    write_gbase(gbase)  # 删除前先更新 g_base；剩余行的 G = g_base × 后续比率，与删除前逐位一致
    _finalize_daily_tmp(tmp, kept)
    _release_arrow_memory()
    logger.info("删除过期数据（date < %d）：删除 %d 行，剩余 %d 行，g_base 更新 %d 只", min_date, total - kept, kept, len(gbase))
    return total - kept, kept


def _already_updated(today: int, state: dict) -> UpdateReport:
    """同一天重复运行时的幂等返回（§3.5 第 1 步）。"""
    try:
        n = read_daily(columns=["code"], date_from=today, date_to=today).num_rows
    except DataSourceError:
        n = 0
    logger.info("今日（%d）已更新，跳过：%d 只", today, n)
    return UpdateReport(
        date=int(today),
        source=str(state.get("last_source", "")),
        rows_added=0,
        n_stocks=int(n),
        warnings=[f"{today} 已更新，跳过（如需重跑请加 --force）"],
    )


def _last_rows_with_gaps(last: pd.DataFrame, *tables: pa.Table) -> pd.DataFrame:
    """把回补的缺口行并入 ``last_rows`` 的结果（同一代码取日期更大的那一行）。

    用于回补之后再检测除权：否则刚补上的缺口日会被当成“最后收盘价”之前的状态而误报除权。
    """
    frames = [last] if len(last) else []
    for table in tables:
        if table.num_rows == 0:
            continue
        codes = table.column("code").to_numpy(zero_copy_only=False)
        dates = table.column("date").to_numpy(zero_copy_only=False)
        picked = table.take(pa.array(_last_per_code(codes, dates), type=pa.int64())).to_pandas()
        frames.append(picked.loc[:, ["code", "date", "close", "volume"]])
    if not frames:
        return last
    merged = pd.concat(frames, ignore_index=True)
    merged = merged.sort_values(["code", "date"], kind="stable").drop_duplicates("code", keep="last")
    return merged.reset_index(drop=True)


def _table_codes(table: pa.Table) -> list[int]:
    """表里出现的代码（升序去重）；空表返回空列表。"""
    if table.num_rows == 0:
        return []
    return sorted(int(c) for c in np.unique(table.column("code").to_numpy(zero_copy_only=False)))


def _retention_start(cal: Calendar, today: int) -> int | None:
    """§3.5 第 6 步的保留起点：倒数第 RETENTION_BARS 个交易日；日历不足时返回 None（不删除）。"""
    try:
        return cal.nth_back(today, int(config.STRATEGY.RETENTION_BARS) - 1)
    except DataSourceError:
        logger.warning("交易日历不足 %d 个交易日，跳过删除过期数据", config.STRATEGY.RETENTION_BARS)
        return None


def daily_update(today: int, source: str = "auto", force: bool = False) -> UpdateReport:
    """每日增量更新（§3.5；T07；T07A 增加 ``source="auto"``）。

    - ``last_update_date == today`` 且没有 ``force`` → 幂等返回（不重复写入）；
    - ``source="auto"`` 按 ``config.SNAPSHOT_SOURCES`` 的数据源链取快照（定时任务用）；
      ``source="em"`` / ``"tx"`` / ``"sina"`` 指定单个网页源并做完整校验（失败抛
      ``DataIntegrityError``，不写库）；``source="bs"`` 用 BaoStock 逐只补跑；
    - 全市场缺口 ``[最大日期+1, 上一交易日]`` 与单只缺口（复牌/漏数据）用 BaoStock 回补；
    - 除权检测 → ``ex_events``；比例越界进 ``pending_verify``，随后用 BaoStock 重拉校正（≤50 只）；
    - 写入后删除 ``date < 倒数第 RETENTION_BARS 个交易日`` 的数据（删除前更新 g_base）。
    """
    today = int(today)
    state = load_state()
    if state.get("last_update_date") == today and not force:
        return _already_updated(today, state)
    cal = get_calendar()
    meta = _load_meta()
    prev = cal.prev_open(today)
    warnings: list[str] = []
    last = last_rows(before=today)
    if source == "auto":
        raw_rows, actual = fetch_snapshot(today, warnings, last)
    else:
        raw_rows = _today_rows(today, source, warnings)
        actual = source
        if source in ("em", "tx", "sina"):
            warnings.extend(validate_snapshot(raw_rows, last))
    new_today = normalize_bars(raw_rows.drop(columns=["name"], errors="ignore"))
    gap = _market_gap_rows(last, prev, meta, cal, warnings)
    refill = _single_gap_rows(last, raw_rows, prev, warnings)
    events, pending_new = _detect_ex_events(_last_rows_with_gaps(last, gap, refill), raw_rows)
    pending_in = list(dict.fromkeys([int(c) for c in state.get("pending_verify", [])] + pending_new))
    verify_tables, still_pending = _verify_pending(pending_in, today, warnings)
    written = _merge_new_rows([new_today, gap, refill, *verify_tables])
    min_keep = _retention_start(cal, today)
    if min_keep is not None:
        _prune_daily(min_keep)
    state["last_update_date"] = today
    state["last_source"] = actual
    state["pending_verify"] = still_pending
    save_state(state)
    report = UpdateReport(
        date=today,
        source=actual,
        rows_added=int(new_today.num_rows),
        n_stocks=int(raw_rows["code"].nunique()),
        ex_events=events,
        resumed=_table_codes(refill),
        repaired=_table_codes(gap),
        warnings=warnings,
    )
    logger.info(
        "每日更新完成（%d，数据源 %s）：写入 %d 行键、今日 %d 只，除权 %d 只、复牌回补 %d 只、缺口回补 %d 只、待校验 %d 只",
        today, actual, written, report.n_stocks, len(events), len(report.resumed), len(report.repaired), len(still_pending),
    )
    return report


# ---------------------------------------------------------------------------
# 每日抽检、周六全量对账（§3.6；T08）
# ---------------------------------------------------------------------------

_SAMPLE_MAX_MISMATCH: float = 0.05  # §3.6：抽检不一致比例 > 5% 视为系统性问题
_VOLUME_TOL_ABS: int = 100  # §3.6：volume 差 ≤ max(100 股, 0.1%)
_VOLUME_TOL_REL: float = 0.001
_AMOUNT_TOL_REL: float = 0.005  # §3.6：amount 相对误差 ≤ 0.5%
_CHECK_DETAIL_ROWS: int = 20  # 返回结果里明细最多列出的行数
_DAY_COMPARE_COLUMNS: tuple[str, ...] = ("code", "date", "open", "high", "low", "close", "preclose", "volume", "amount")


def _to_cents_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """标准列（元 / 股）→ 整数分 / 股 的 DataFrame（code,date,open,high,low,close,preclose,volume,amount）。"""
    out = pd.DataFrame(
        {
            "code": pd.to_numeric(frame["code"], errors="coerce").to_numpy(np.int64),
            "date": pd.to_numeric(frame["date"], errors="coerce").to_numpy(np.int64),
        }
    )
    for name in ("open", "high", "low", "close", "preclose"):
        out[name] = _to_cents(pd.to_numeric(frame[name], errors="coerce").to_numpy(np.float64))
    out["volume"] = _round_half_up(pd.to_numeric(frame["volume"], errors="coerce").to_numpy(np.float64))
    out["amount"] = _round_half_up(pd.to_numeric(frame["amount"], errors="coerce").to_numpy(np.float64))
    return out


def _ours_window(start: int, end: int) -> pd.DataFrame:
    """读库中 ``[start, end]`` 的行（整数分 / 股）；没有数据时返回空表。"""
    try:
        table = read_daily(columns=list(_DAY_COMPARE_COLUMNS), date_from=int(start), date_to=int(end))
    except DataSourceError:
        return pd.DataFrame({name: pd.Series([], dtype="int64") for name in _DAY_COMPARE_COLUMNS})
    frame = table.to_pandas().loc[:, list(_DAY_COMPARE_COLUMNS)]
    return frame.astype({name: "int64" for name in _DAY_COMPARE_COLUMNS})


def _row_diff_reason(merged: pd.DataFrame, both: np.ndarray) -> np.ndarray:
    """逐行给出不一致原因（空字符串表示一致）。"""
    reasons = np.full(len(merged), "", dtype=object)
    reasons[merged["_merge"].to_numpy() == "right_only"] = "库中缺少该交易日"
    reasons[merged["_merge"].to_numpy() == "left_only"] = "BaoStock 无此交易日"
    for name in ("open", "high", "low", "close", "preclose"):
        diff = both & (merged[name].to_numpy(np.float64) != merged[f"{name}_bs"].to_numpy(np.float64))
        reasons[diff & (reasons == "")] = f"{name} 不一致"
    volume = merged["volume"].to_numpy(np.float64)
    volume_bs = merged["volume_bs"].to_numpy(np.float64)
    tol = np.maximum(float(_VOLUME_TOL_ABS), np.abs(volume_bs) * _VOLUME_TOL_REL)
    reasons[both & (np.abs(volume - volume_bs) > tol) & (reasons == "")] = "volume 不一致"
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = np.abs(merged["amount"].to_numpy(np.float64) - merged["amount_bs"].to_numpy(np.float64)) / np.abs(merged["amount_bs"].to_numpy(np.float64))
    reasons[both & (rel > _AMOUNT_TOL_REL) & (reasons == "")] = "amount 不一致"
    return reasons


def _compare_day_rows(ours: pd.DataFrame, bao: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """按 (code, date) 比较库中行与 BaoStock 行（§3.6）：返回 ``(带 mismatch/reason 列的合并表, 明细)``。"""
    merged = ours.merge(bao, on=["code", "date"], how="outer", suffixes=("", "_bs"), indicator=True)
    both = merged["_merge"].to_numpy() == "both"
    reasons = _row_diff_reason(merged, both)
    merged["reason"] = reasons
    merged["mismatch"] = reasons != ""
    details: list[dict] = []
    for row in merged.loc[merged["mismatch"]].head(_CHECK_DETAIL_ROWS).itertuples(index=False):
        record = row._asdict()
        details.append(
            {
                "code": int(record["code"]),
                "date": int(record["date"]),
                "reason": str(record["reason"]),
                "ours": {name: _num_or_none(record.get(name)) for name in ("open", "high", "low", "close", "volume", "amount")},
                "baostock": {name: _num_or_none(record.get(f"{name}_bs")) for name in ("open", "high", "low", "close", "volume", "amount")},
            }
        )
    return merged, details


def _sample_codes(today: int, ex: list[int], resumed: list[int], meta: pd.DataFrame | None, cal: Calendar) -> list[int]:
    """§3.6 抽样 = 当天除权 + 当天复牌 + 随机 ``SAMPLE_CHECK_N`` 只（随机种子 = 日期，同一天多次运行相同）。"""
    codes = _active_codes(meta, int(today), int(today))
    rng = np.random.default_rng(int(today))
    size = min(int(config.STRATEGY.SAMPLE_CHECK_N), len(codes))
    picked: set[int] = set()
    if size > 0:
        picks = rng.choice(np.asarray(codes, dtype=np.int64), size=size, replace=False)
        picked.update(int(c) for c in picks)
    picked.update(int(c) for c in ex)
    picked.update(int(c) for c in resumed)
    return sorted(picked)


def _fetch_day_bars(codes: list[int], start: int, end: int | None = None) -> pd.DataFrame:
    """用 BaoStock 拉取一批代码的日线（标准列）；失败抛 ``DataSourceError``。"""
    with bs_session():
        return fetch_bars_baostock(codes, int(start), int(end if end is not None else start))


def _refetch_market_day(day: int, meta: pd.DataFrame | None, warnings: list[str]) -> int:
    """系统性问题时用 BaoStock 重拉全市场当天的数据并覆盖入库（§3.6）；返回写入行数。"""
    codes = _active_codes(meta, int(day), int(day))
    frame = _fetch_day_bars(codes, int(day))
    if len(frame) == 0:
        warnings.append(f"重拉全市场 {day} 没有取到数据")
        return 0
    written = _merge_new_rows([normalize_bars(frame)])
    message = f"已用 BaoStock 重拉全市场 {day}：{len(frame)} 只 / {written} 行"
    warnings.append(message)
    logger.warning(message)
    return written


def daily_sample_check(today: int, report: UpdateReport | None) -> dict:
    """§3.6 每日抽检（catchup 内执行）。

    - 抽样 = 当天除权 + 当天复牌 + 随机 200 只（随机种子 = 日期，同一天结果相同）；
    - 用 BaoStock 拉取当天数据；当天数据未就绪（返回 0 行）时改查上一个交易日并记录日志；
    - 比较 OHLC 与 preclose（必须完全相等）、volume（差 ≤ max(100 股, 0.1%)）、amount（相对误差 ≤ 0.5%）；
    - 不一致的行以 BaoStock 为准覆盖；不一致比例 > 5% 视为系统性问题：重拉全市场当天数据。
    """
    today = int(today)
    cal = get_calendar()
    meta = _load_meta()
    ex = [int(code) for code, _ in (report.ex_events if report else [])]
    resumed = [int(code) for code in (report.resumed if report else [])]
    sample = _sample_codes(today, ex, resumed, meta, cal)
    warnings: list[str] = []
    check_date = today
    frame = _fetch_day_bars(sample, today)
    if len(frame) == 0:
        check_date = cal.prev_open(today)
        logger.warning("BaoStock %d 数据未就绪，抽检改查上一个交易日 %d", today, check_date)
        warnings.append(f"BaoStock {today} 数据未就绪，改查上一个交易日 {check_date}")
        frame = _fetch_day_bars(sample, check_date)
    ours = _ours_window(check_date, check_date)
    ours = ours.loc[ours["code"].isin(sample)].reset_index(drop=True)
    bao = _to_cents_frame(frame) if len(frame) else pd.DataFrame({name: pd.Series([], dtype="int64") for name in _DAY_COMPARE_COLUMNS})
    merged, details = _compare_day_rows(ours, bao)
    total = int(len(merged))
    mismatch = int(merged["mismatch"].sum())
    ratio = float(mismatch) / float(total) if total else 0.0
    systemic = ratio > _SAMPLE_MAX_MISMATCH
    replaced = _merge_new_rows([normalize_bars(frame)]) if mismatch and len(frame) else 0
    if systemic:
        message = f"每日抽检不一致比例 {ratio:.1%} > {_SAMPLE_MAX_MISMATCH:.0%}，判定为系统性问题，重拉全市场 {check_date} 数据"
        logger.error(message)
        warnings.append(message)
        _refetch_market_day(check_date, meta, warnings)
    logger.info(
        "每日抽检（%d，检查日 %d）：抽样 %d 只、比较 %d 行，不一致 %d 行（%.2f%%），覆盖 %d 行%s",
        today, check_date, len(sample), total, mismatch, ratio * 100.0, replaced, "，系统性问题" if systemic else "",
    )
    return {
        "date": today,
        "check_date": check_date,
        "codes": len(sample),
        "rows": total,
        "mismatch_rows": mismatch,
        "ratio": round(ratio, 6),
        "systemic": bool(systemic),
        "replaced": int(replaced),
        "details": details,
        "warnings": warnings,
    }


def _is_first_saturday(day: int) -> bool:
    """``day`` 是否当月第一个周六（§3.6：每月第一个周六随 reconcile 执行跨源核对）。"""
    current = datetime.strptime(str(int(day)), "%Y%m%d").date()
    return current.weekday() == 5 and current.day <= 7


def reconcile_group(day: int) -> tuple[int, int]:
    """当天对账的分组 ``(组号, 组数)``（D§10）：``RECONCILE_GROUPS=1`` 时全量，5 时按 ``day % 5`` 轮转。"""
    groups = int(config.RECONCILE_GROUPS)
    if groups <= 1:
        return 0, 1
    return int(day) % groups, groups


def group_codes(codes: list[int], group: int, groups: int) -> list[int]:
    """按 ``code % groups`` 分组：各组互不重叠，合起来覆盖全部代码（D§10）。"""
    if int(groups) <= 1:
        return [int(c) for c in codes]
    return [int(c) for c in codes if int(c) % int(groups) == int(group)]


def reconcile(days: int = 10) -> dict:
    """§3.6 周六全量对账：全部股票用 BaoStock 拉最近 ``days`` 个交易日，与库中数据比较。

    - 不一致的行以 BaoStock 为准覆盖，缺失的行补齐（库中多出的行不删除，记警告）；
    - 每月第一个周六附带 ``cross_check(CROSS_CHECK_N)``，其他周六不执行跨源核对；
    - 更新 ``state.last_reconcile_date`` 与 ``state.last_crosscheck_month``；
    - 返回修正数、补齐数、跨源核对结果、文件大小等（供对账周报推送）。
    """
    today = _today()
    cal = get_calendar()
    meta = _load_meta()
    end = today if cal.is_open(today) else cal.prev_open(today)
    start = cal.nth_back(end, int(days) - 1)
    group, groups = reconcile_group(today)
    codes = group_codes(_active_codes(meta, start, end), group, groups)
    frame = _fetch_day_bars(codes, start, end)
    if len(frame) == 0:
        raise DataSourceError(f"对账窗口 {start}–{end} 没有从 BaoStock 取到数据")
    bao = _to_cents_frame(frame)
    merged, details = _compare_day_rows(_ours_window(start, end), bao)
    indicator = merged["_merge"].to_numpy()
    bad = merged["mismatch"].to_numpy()
    fixed = int((bad & (indicator == "both")).sum())
    filled = int((bad & (indicator == "right_only")).sum())
    ours_only = int((bad & (indicator == "left_only")).sum())
    warnings: list[str] = []
    if ours_only:
        warnings.append(f"库中有 {ours_only} 行 BaoStock 没有（未删除，请人工核对）")
    written = _merge_new_rows([normalize_bars(frame)]) if (fixed or filled) else 0
    state = load_state()
    state["last_reconcile_date"] = today
    cross = None
    if _is_first_saturday(today):
        cross = cross_check(int(config.STRATEGY.CROSS_CHECK_N))
        state["last_crosscheck_month"] = str(today // 100)
    save_state(state)
    daily_path = config.PATHS.daily_file
    size_mb = daily_path.stat().st_size / (1024.0 * 1024.0) if daily_path.exists() else 0.0
    logger.info(
        "全量对账（%d，窗口 %d–%d，第 %d/%d 组）：%d 只 / %d 行，修正 %d 行、补齐 %d 行、库中多出 %d 行%s",
        today, start, end, group + 1, groups, len(codes), len(merged), fixed, filled, ours_only,
        f"，跨源核对 ok={cross['ok']}" if cross else "",
    )
    return {
        "date": today,
        "window": [int(start), int(end)],
        "group": int(group),
        "groups": int(groups),
        "codes": len(codes),
        "rows": int(len(merged)),
        "fixed": fixed,
        "filled": filled,
        "ours_only": ours_only,
        "written": int(written),
        "details": details,
        "cross_check": cross,
        "file_mb": round(size_mb, 2),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# §4.6 次日除权检查（T16）
# ---------------------------------------------------------------------------

_EX_YEARS_BACK: int = 1  # 查询当年和上一年（§4.6）
_EX_CASH_COLUMNS: tuple[str, ...] = ("dividCashPsBeforeTax", "cashPSBeforeTax", "dividCashPsAfterTax", "cashPSAfterTax")
_EX_STOCK_COLUMNS: tuple[str, ...] = ("dividStocksPs", "bonusSharesPS", "dividReserveToStockPs")


def _dividend_rows(code: int, years: list[int]) -> pd.DataFrame:
    """查询一只股票的除权除息记录（当年 + 上一年）；失败抛 ``DataSourceError``。"""
    frames: list[pd.DataFrame] = []
    for year in years:
        raw = bs_query("query_dividend_data", to_bs_code(int(code)), str(int(year)), yearType="operate")
        if raw is not None and len(raw) > 0:
            frames.append(raw)
    if not frames:
        return pd.DataFrame(columns=["dividOperateDate", *_EX_CASH_COLUMNS, *_EX_STOCK_COLUMNS])
    return pd.concat(frames, ignore_index=True)


def _ex_event_on(rows: pd.DataFrame, next_day: int) -> tuple[float, float] | None:
    """找 ``dividOperateDate == next_day`` 的记录，返回 (每股现金红利, 每股送转比例)；没有返回 None。"""
    if rows is None or len(rows) == 0 or "dividOperateDate" not in rows.columns:
        return None
    days = np.array([_parse_int_date(v) for v in rows["dividOperateDate"].tolist()], dtype=np.int64)
    hit = rows.loc[days == int(next_day)]
    if len(hit) == 0:
        return None
    cash = 0.0
    for name in _EX_CASH_COLUMNS:
        if name in hit.columns:
            values = pd.to_numeric(hit[name], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
            if float(values.max()) > 0.0:
                cash = float(values.max())
                break
    ratio = 0.0
    for name in _EX_STOCK_COLUMNS:
        if name in hit.columns:
            values = pd.to_numeric(hit[name], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
            ratio += float(values.max())
    return cash, ratio


def _close_cents_on(code: int, day: int) -> int | None:
    """读取某只股票某日的不复权收盘价（分）；读不到返回 None。"""
    try:
        table = read_daily(columns=["code", "date", "close"], date_from=int(day), date_to=int(day))
    except DataSourceError:
        return None
    frame = table.to_pandas()
    hit = frame.loc[pd.to_numeric(frame["code"], errors="coerce") == int(code)]
    if len(hit) == 0:
        return None
    return int(pd.to_numeric(hit["close"], errors="coerce").iloc[0])


def _note_plan(plan, note: str):
    """在 ``OrderPlan.notes`` 里追加一条提示（返回副本）。"""
    return replace(plan, notes=list(getattr(plan, "notes", None) or []) + [note])


def _ex_adjust_candidates(candidates, date: int, next_day: int, years, regime_mult: float):
    """对一组候选股做次日除权换算（§4.6）；返回换算后的列表。"""
    import vcp_engine as ve

    top_n = int(config.RISK.TOP_N)
    updated = []
    unknown = False
    for idx, cand in enumerate(candidates):
        if idx >= top_n:
            updated.append(cand)
            continue
        if unknown:
            updated.append(replace(cand, plan=_note_plan(cand.plan, ve.EX_NOTE_UNKNOWN)))
            continue
        try:
            event = _ex_event_on(_dividend_rows(int(cand.code), years), next_day)
        except Exception as exc:  # noqa: BLE001 - 查询失败只提示，不中断主流程
            unknown = True
            logger.warning("查询 %06d 的除权数据失败：%s", int(cand.code), _short_error(exc))
            updated.append(replace(cand, plan=_note_plan(cand.plan, ve.EX_NOTE_UNKNOWN)))
            continue
        if event is None or (event[0] <= 0.0 and event[1] <= 0.0):
            updated.append(cand)
            continue
        close_cents = _close_cents_on(int(cand.code), int(date))
        if close_cents is None:
            updated.append(replace(cand, plan=_note_plan(cand.plan, ve.EX_NOTE_UNKNOWN)))
            continue
        try:
            plan = ve.apply_ex_adjust(
                cand.plan, close_cents, event[0], event[1], config.RISK, config.BACKTEST,
                int(date), float(config.CAPITAL), regime_mult,
            )
        except ValueError as exc:
            logger.warning("%06d 的除权换算失败：%s", int(cand.code), _short_error(exc))
            plan = _note_plan(cand.plan, ve.EX_NOTE_UNKNOWN)
        updated.append(replace(cand, plan=plan))
    return updated


def annotate_next_day_ex(res, next_day: int):
    """§4.6 次日除权检查：对候选股查询 ``query_dividend_data``，命中则换算条件单参数。

    - 只对完整卡片的候选股（前 ``TOP_N`` 只）查询；查询失败时不做调整并标注「未能确认」，主流程不中断；
    - 命中 ``dividOperateDate == next_day`` 时用 ``vcp_engine.apply_ex_adjust`` 换算触发价 / 限价 / 止损，
      并重新计算涨停价与参考股数；``next_date`` 统一写成 ``next_day``；
    - 多策略时每个分节按自己的闸门系数分别换算（STRATEGIES §2.6）。
    """
    next_day = int(next_day)
    candidates = list(getattr(res, "candidates", []) or [])
    sections = list(getattr(res, "sections", []) or [])
    if not candidates and not sections:
        return replace(res, next_date=next_day)
    years = [next_day // 10000, next_day // 10000 - _EX_YEARS_BACK]
    top_n = int(config.RISK.TOP_N)
    compact_n = int(config.RISK.COMPACT_N)
    regime_mult = float(getattr(getattr(res, "regime", None), "mult", 1.0) or 1.0)
    date = int(res.date)
    if sections:
        new_sections = []
        for sec in sections:
            sec_mult = float(getattr(getattr(sec, "regime", None), "mult", regime_mult) or regime_mult)
            updated_sec = _ex_adjust_candidates(list(getattr(sec, "candidates", None) or []), date, next_day, years, sec_mult)
            compact_sec = [
                (c.code, c.name, c.plan.trigger, c.plan.stop) for c in updated_sec[top_n : top_n + compact_n]
            ]
            new_sections.append(replace(sec, candidates=updated_sec, compact_list=compact_sec))
        merged = [c for sec in new_sections for c in sec.candidates]
        return replace(res, next_date=next_day, candidates=merged, compact_list=[], sections=new_sections)
    updated = _ex_adjust_candidates(candidates, date, next_day, years, regime_mult)
    compact = [
        (c.code, c.name, c.plan.trigger, c.plan.stop)
        for c in updated[top_n : top_n + compact_n]
    ]
    return replace(res, next_date=next_day, candidates=updated, compact_list=compact)


# ---------------------------------------------------------------------------
# T19 持仓跟踪（data/holdings.csv，由使用者手动维护）
# ---------------------------------------------------------------------------

HOLDINGS_REQUIRED: tuple[str, ...] = ("code", "shares", "entry_price", "entry_date", "stop")
HOLDINGS_COLUMNS: tuple[str, ...] = (*HOLDINGS_REQUIRED, "take_profit", "strategy")
HOLDINGS_TEMPLATE: str = (
    "# 持仓表（T19）：由使用者手动维护，每日报告的「持仓」区用它计算离场提醒。\n"
    "# 列：code=6 位代码, shares=持股数, entry_price=买入价（元）, entry_date=买入日 yyyymmdd,\n"
    "#     stop=止损价（元）, take_profit=止盈价（元，可空）, strategy=策略名（可空，默认 vcp）\n"
    "# 以 # 开头的行和空行会被忽略；示例：\n"
    "# 600519,100,1500.00,20261218,1440.00,1650.00,vcp\n"
    "code,shares,entry_price,entry_date,stop,take_profit,strategy\n"
)


def _holdings_int(value) -> int | None:
    """解析持仓表的整数字段（容忍空值与小数写法），失败返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(round(float(text)))
    except ValueError:
        return None


def _holdings_float(value) -> float | None:
    """解析持仓表的浮点字段，失败返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_holding_row(row: dict) -> dict | None:
    """校验并转换一行持仓；字段不合法返回 None（调用方记录警告）。"""
    code = _holdings_int(row.get("code"))
    shares = _holdings_int(row.get("shares"))
    entry_price = _holdings_float(row.get("entry_price"))
    entry_date = _holdings_int(row.get("entry_date"))
    stop = _holdings_float(row.get("stop"))
    if code is None or not 100000 <= code <= 999999:
        return None
    if shares is None or shares <= 0 or shares % 100 != 0:
        return None
    if entry_price is None or entry_price <= 0.0:
        return None
    if entry_date is None or not 19900101 <= entry_date <= 29991231:
        return None
    if stop is None or stop <= 0.0:
        return None
    take_profit = _holdings_float(row.get("take_profit")) or 0.0
    strategy = str(row.get("strategy") or "vcp").strip() or "vcp"
    return {
        "code": int(code),
        "shares": int(shares),
        "entry_price": float(entry_price),
        "entry_date": int(entry_date),
        "stop": float(stop),
        "take_profit": float(max(take_profit, 0.0)),
        "strategy": strategy,
    }


def load_holdings(path: Path | str | None = None) -> list[dict]:
    """读取 T19 的持仓表（默认 ``config.PATHS.holdings_file``）；文件不存在时返回空列表。

    文件格式见 ``HOLDINGS_TEMPLATE``：表头需要 ``code, shares, entry_price, entry_date, stop``，
    ``take_profit`` 与 ``strategy`` 可省略。空行与 ``#`` 开头的行被忽略；字段不合法的行跳过并记警告，
    不会让每日流程失败。
    """
    file_path = Path(config.PATHS.holdings_file if path is None else path)
    if not file_path.exists():
        return []
    rows: list[dict] = []
    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
            lines = [line for line in handle if line.strip() and not line.lstrip().startswith("#")]
    except OSError as exc:
        logger.warning("读取持仓表 %s 失败：%s", file_path.name, _short_error(exc))
        return []
    if not lines:
        return []
    reader = csv.DictReader(lines)
    missing = [name for name in HOLDINGS_REQUIRED if name not in (reader.fieldnames or [])]
    if missing:
        logger.warning("持仓表 %s 缺少列 %s，已忽略", file_path.name, ",".join(missing))
        return []
    for raw in reader:
        parsed = _parse_holding_row({key: (value or "") for key, value in raw.items() if key})
        if parsed is None:
            logger.warning("持仓表 %s 有一行字段不合法，已跳过：%s", file_path.name, dict(raw))
            continue
        rows.append(parsed)
    return rows


def write_holdings_template(path: Path | str | None = None) -> Path:
    """写一份只有表头和注释的持仓表模板（已存在时不覆盖）；返回文件路径。"""
    file_path = Path(config.PATHS.holdings_file if path is None else path)
    if not file_path.exists():
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(HOLDINGS_TEMPLATE, encoding="utf-8")
    return file_path


def next_day_ex_notes(codes, next_day: int) -> dict[int, str]:
    """T19：持仓股的次日除权检查（best-effort，失败不抛异常）。

    返回 ``{code: 说明}``：次日除权时给出「每 10 股派 X 元 / 送转 Y 股」；查询失败写「未能确认」；
    次日没有除权的代码不出现在结果里。
    """
    out: dict[int, str] = {}
    day = int(next_day or 0)
    if day <= 0:
        return out
    years = [day // 10000, day // 10000 - _EX_YEARS_BACK]
    for code in codes:
        code_int = int(code)
        try:
            event = _ex_event_on(_dividend_rows(code_int, years), day)
        except Exception as exc:  # noqa: BLE001 - 查询失败只提示，不中断主流程
            logger.warning("查询 %06d 的除权数据失败：%s", code_int, _short_error(exc))
            out[code_int] = "未能确认次日是否除权，请在 App 中核对"
            continue
        if event is None or (event[0] <= 0.0 and event[1] <= 0.0):
            continue
        cash, ratio = float(event[0]), float(event[1])
        parts: list[str] = []
        if cash > 0.0:
            parts.append(f"每 10 股派 {cash * 10:.2f} 元")
        if ratio > 0.0:
            parts.append(f"每 10 股送转 {ratio * 10:.2f} 股")
        out[code_int] = "；".join(parts)
    return out

# ---------------------------------------------------------------------------
# T21 扩展数据：换手率 / 估值（data/extras.parquet）与行业分类（data/industry.parquet）
# ---------------------------------------------------------------------------

EXTRAS_COLUMNS: tuple[str, ...] = ("code", "date", "turn", "pe_ttm", "pb_mrq")
INDUSTRY_COLUMNS: tuple[str, ...] = ("code", "industry", "classification", "updated")
EXTRAS_SCHEMA = pa.schema(
    [
        pa.field("code", pa.int32()),
        pa.field("date", pa.int32()),
        pa.field("turn", pa.float32()),
        pa.field("pe_ttm", pa.float32()),
        pa.field("pb_mrq", pa.float32()),
    ]
)
INDUSTRY_SCHEMA = pa.schema(
    [
        pa.field("code", pa.int32()),
        pa.field("industry", pa.string()),
        pa.field("classification", pa.string()),
        pa.field("updated", pa.int32()),
    ]
)


def _normalize_industry(raw: pd.DataFrame, today: int) -> pd.DataFrame:
    """BaoStock ``query_stock_industry`` → 标准列（只留主板、一只一行）。"""
    rows: list[dict] = []
    for item in raw.to_dict("records") if raw is not None else []:
        text = str(item.get("code") or "").strip()
        if "." not in text:
            continue
        try:
            code = parse_bs_code(text)
        except ValueError:
            continue
        if not is_main_board(code):
            continue
        rows.append(
            {
                "code": int(code),
                "industry": str(item.get("industry") or "").strip(),
                "classification": str(item.get("industryClassification") or "").strip(),
                "updated": int(_parse_int_date(item.get("updateDate")) or int(today)),
            }
        )
    frame = pd.DataFrame(rows, columns=list(INDUSTRY_COLUMNS))
    if len(frame) == 0:
        return frame
    return frame.drop_duplicates(subset=["code"], keep="last").sort_values("code").reset_index(drop=True)


def refresh_industry() -> pd.DataFrame:
    """刷新行业分类（T21）→ ``data/industry.parquet``；失败时回退本地缓存（没有缓存则抛 DataSourceError）。

    注意：BaoStock 只提供**当前**行业分类，已退市股票的 ``industry`` 为空 —— 用行业做历史回测有幸存者偏差。
    """
    path = Path(config.PATHS.industry_file)
    today = _today()
    try:
        with bs_session():
            raw = bs_query("query_stock_industry")
        frame = _normalize_industry(raw, today)
        if len(frame) == 0:
            raise DataSourceError("query_stock_industry 返回空结果")
        table = pa.Table.from_pandas(frame, schema=INDUSTRY_SCHEMA, preserve_index=False)
        _write_atomic(table, path)
    except Exception as exc:  # noqa: BLE001 - 刷新失败回退缓存
        logger.warning("刷新行业分类失败：%s", _short_error(exc))
        cached = load_industry()
        if cached is None or len(cached) == 0:
            raise DataSourceError("行业分类不可用：刷新失败且没有本地缓存") from exc
        logger.warning("行业分类使用本地缓存（%d 只）", len(cached))
        return cached
    logger.info("行业分类已刷新：主板 %d 只、行业 %d 个", len(frame), frame["industry"].nunique())
    return frame


def load_industry() -> pd.DataFrame | None:
    """读取 ``data/industry.parquet``（不存在或损坏时返回 None）。"""
    path = Path(config.PATHS.industry_file)
    if not path.exists():
        return None
    try:
        return pq.read_table(path).to_pandas()
    except Exception as exc:  # noqa: BLE001 - 读不到就当没有
        logger.warning("读取行业分类失败：%s", _short_error(exc))
        return None


def _industry_ids(codes: np.ndarray) -> np.ndarray | None:
    """把行业映射成 ``(N,) int16`` 的行业编号（-1 = 未知/无行业）；没有行业文件返回 None。"""
    frame = load_industry()
    if frame is None or len(frame) == 0:
        return None
    names = sorted({str(x) for x in frame["industry"].tolist() if str(x).strip()})
    if not names or len(names) > 30000:
        return None
    index = {name: idx for idx, name in enumerate(names)}
    lookup = {int(code): index.get(str(industry).strip(), -1)
              for code, industry in zip(frame["code"], frame["industry"])}
    out = np.full(int(np.asarray(codes).size), -1, dtype=np.int16)
    for pos, code in enumerate(np.asarray(codes).tolist()):
        out[pos] = int(lookup.get(int(code), -1))
    return out


def industry_ids(codes) -> np.ndarray | None:
    """行业编号（公开接口，短线轮动用）：``(N,) int16``，-1 = 未知 / 无行业；没有行业文件返回 None。"""
    return _industry_ids(np.asarray(codes))


def industry_names() -> dict[int, str]:
    """代码 → 行业名称（只用于推送展示）；没有行业文件时返回空字典。"""
    frame = load_industry()
    if frame is None or len(frame) == 0:
        return {}
    return {int(code): str(name).strip() for code, name in zip(frame["code"], frame["industry"]) if str(name).strip()}


def _load_extras_wide(dates: np.ndarray, codes: np.ndarray, columns=("turn",)) -> dict[str, np.ndarray] | None:
    """``data/extras.parquet`` 的指定列 → T×N 宽表（float32；缺失为 NaN，停牌日也一样）；没有文件返回 None。"""
    path = Path(config.PATHS.extras_file)
    if not path.exists():
        return None
    wanted = [str(name) for name in columns]
    try:
        table = pq.read_table(path, columns=["code", "date", *wanted])
    except Exception as exc:  # noqa: BLE001 - 读不到就当没有
        logger.warning("读取扩展数据失败（%s）：%s", path.name, _short_error(exc))
        return None
    dates = np.asarray(dates, dtype=np.int64)
    codes = np.asarray(codes, dtype=np.int64)
    T, N = int(dates.size), int(codes.size)
    out = {name: np.full((T, N), np.nan, dtype=np.float32) for name in wanted}
    day_col = table.column("date").to_numpy().astype(np.int64)
    code_col = table.column("code").to_numpy().astype(np.int64)
    ti = np.clip(np.searchsorted(dates, day_col), 0, T - 1)
    ji = np.clip(np.searchsorted(codes, code_col), 0, N - 1)
    keep = (dates[ti] == day_col) & (codes[ji] == code_col)
    if not bool(keep.any()):
        return out
    rows, cols = ti[keep], ji[keep]
    for name in wanted:
        values = table.column(name).to_numpy(zero_copy_only=False)[keep].astype(np.float32)
        out[name][rows, cols] = values
    return out

