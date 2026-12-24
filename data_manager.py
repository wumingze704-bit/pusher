"""数据层：交易日历、BaoStock 会话、股票元数据、Parquet 存储、复权面板与每日快照。

对应 DESIGN_SPEC §2.3、§2.4、§3.1–§3.3、§3.5、§3.7、§3.8；本文件覆盖 T02（会话与
元数据）、T03（Parquet 存储层）、T04（复权推导与 ``load_panel``）与 T06（每日快照
获取与校验），并按 §8 的契约先定义 ``Panel`` / ``UpdateReport``，供后续任务
（T05、T07、T08）直接使用。

约定：
- 所有 BaoStock 调用都必须经过 ``bs_query()``，禁止直接调用 baostock 的查询函数。
- 只存有成交的 K 线（价格单位：分，volume：股，amount：元）。
- 只用 logging，不 print；数值参数一律在调用时从 ``config`` 读取（便于测试替换）。
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import baostock as bs
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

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


def _fetch_calendar_baostock(today: int) -> Calendar:
    """BaoStock query_trade_dates：返回区间内每个自然日的 is_trading_day 标记。"""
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
    return Calendar(
        dates=open_days,
        covers_until=int(dates.max()),
        source="baostock",
        all_dates=np.unique(dates),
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
        {"covers_until": str(int(cal.covers_until)), "source": str(cal.source)}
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
    return Calendar(dates=open_days, covers_until=covers_until, source=meta.get("source", "cache"), all_dates=days)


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


def last_rows() -> pd.DataFrame:
    """每只股票最后一行的 code、date、close、volume（供快照校验与缺口判断使用）。"""
    table = read_daily(columns=["code", "date", "close", "volume"])
    if table.num_rows == 0:
        return pd.DataFrame(
            {
                "code": pd.Series([], dtype="int32"),
                "date": pd.Series([], dtype="int32"),
                "close": pd.Series([], dtype="int32"),
                "volume": pd.Series([], dtype="int64"),
            }
        )
    codes = table.column("code").to_numpy(zero_copy_only=False)
    dates = table.column("date").to_numpy(zero_copy_only=False)
    idx = _last_per_code(codes, dates)
    picked = table.take(pa.array(idx, type=pa.int64())).to_pandas()
    return picked.reset_index(drop=True)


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


def _fill_forward(values: np.ndarray, traded: np.ndarray) -> np.ndarray:
    """停牌日前值填充（§3.7 第 4 步）：``traded=False`` 的行沿用上一行，第 0 行保持不变。"""
    out = np.array(values, copy=True)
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
    pos = np.searchsorted(axis, np.asarray(dates, dtype=np.int64), side="left")
    out = pos[:, None] - np.asarray(starts, dtype=np.int64)[None, :] + 1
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



def load_panel(n_bars: int | None = None, end_date: int | None = None) -> Panel:
    """加载 T×N 宽表面板（§3.3、§3.7；T04）。

    - 先读全历史的 ``code, date, close, preclose`` 推导每行的累计复权因子 ``G``（固定锚点
      ``g_base``，float64 顺序累乘），再截取目标日期范围；``n_bars`` 不同的两次加载在重叠
      区间内逐位相等（N3 / Parity）。
    - 日期轴取交易日历中的交易日（没有日历缓存时退回数据自身）；代码为窗口内有数据的股票。
    - 长表用 ``np.searchsorted`` 写入宽表（不用 ``pivot_table``）；停牌日价格沿用前值、
      成交量与成交额填 0、``traded=False``；后复权 OHLC 与复权成交量 ``V^h = volume / G``。
    """
    if n_bars is not None and int(n_bars) < 1:
        raise ValueError(f"n_bars 必须 ≥ 1：{n_bars}")
    hist = read_daily(columns=["code", "date", "close", "preclose"])
    if hist.num_rows == 0:
        raise DataSourceError("daily.parquet 为空，无法加载面板")
    h_codes = hist.column("code").to_numpy(zero_copy_only=False)
    h_dates = hist.column("date").to_numpy(zero_copy_only=False)
    h_close = hist.column("close").to_numpy(zero_copy_only=False)
    h_pre = hist.column("preclose").to_numpy(zero_copy_only=False)
    del hist
    data_dates = np.unique(h_dates)
    anomalies = find_g_anomalies(h_codes, h_close, h_pre)
    if anomalies:
        bad_codes = sorted({code for code, _ in anomalies})
        logger.warning(
            "复权比例异常 %d 行（r < %.3f 或 > %.0f，应由 BaoStock 重拉校验）：代码 %s%s",
            len(anomalies),
            G_ANOMALY_MIN,
            G_ANOMALY_MAX,
            bad_codes[:10],
            "…" if len(bad_codes) > 10 else "",
        )
    cal = _load_calendar()
    dates = _panel_dates(data_dates, cal, end_date, n_bars)
    d0, d1 = int(dates[0]), int(dates[-1])
    rows = np.flatnonzero((h_dates >= d0) & (h_dates <= d1))
    if rows.size == 0:
        raise DataSourceError(f"日期范围 {d0}–{d1} 内没有行情数据")
    g_all = compute_g(h_codes, h_close, h_pre, read_gbase())
    starts_all, _ = _code_runs(h_codes)
    first_dates = {int(c): int(d) for c, d in zip(h_codes[starts_all], h_dates[starts_all])}
    r_codes = h_codes[rows]
    r_dates = h_dates[rows]
    r_close = h_close[rows]
    r_pre = h_pre[rows]
    r_g = g_all[rows]
    del g_all
    other = read_daily(columns=list(_PANEL_OTHER_COLUMNS), date_from=d0, date_to=d1)
    if other.num_rows != rows.size:
        raise DataSourceError("daily.parquet 行对齐失败：两次读取的行数不一致")
    o_codes = other.column("code").to_numpy(zero_copy_only=False)
    o_dates = other.column("date").to_numpy(zero_copy_only=False)
    if not (np.array_equal(o_codes, r_codes) and np.array_equal(o_dates, r_dates)):
        raise DataSourceError("daily.parquet 行对齐失败：两次读取的行顺序不一致")
    r_open = other.column("open").to_numpy(zero_copy_only=False)
    r_high = other.column("high").to_numpy(zero_copy_only=False)
    r_low = other.column("low").to_numpy(zero_copy_only=False)
    r_vol = other.column("volume").to_numpy(zero_copy_only=False)
    r_amt = other.column("amount").to_numpy(zero_copy_only=False)
    r_st = other.column("is_st").to_numpy(zero_copy_only=False)
    del other
    codes = np.unique(r_codes).astype(np.int32)
    T, N = dates.size, codes.size
    ti = np.searchsorted(dates, r_dates)
    cj = np.searchsorted(codes, r_codes)
    wide: dict[str, np.ndarray] = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for name, raw in (("open", r_open), ("high", r_high), ("low", r_low), ("close", r_close)):
            buf = np.full((T, N), np.nan, dtype=np.float32)
            buf[ti, cj] = (raw.astype(np.float64) * r_g / 100.0).astype(np.float32)
            wide[name] = buf
        volume = np.zeros((T, N), dtype=np.float32)
        volume[ti, cj] = (r_vol.astype(np.float64) / r_g).astype(np.float32)
    amount = np.zeros((T, N), dtype=np.float32)
    amount[ti, cj] = r_amt.astype(np.float32)
    g = np.ones((T, N), dtype=np.float64)
    g[ti, cj] = r_g
    close_raw = np.zeros((T, N), dtype=np.int32)
    close_raw[ti, cj] = r_close
    preclose_raw = np.zeros((T, N), dtype=np.int32)
    preclose_raw[ti, cj] = r_pre
    lim = np.zeros((T, N), dtype=np.uint8)
    lim[ti, cj] = _lim_bits(r_high, r_low, r_close, r_pre, int(config.RISK.LIMIT_PCT))
    traded = np.zeros((T, N), dtype=bool)
    traded[ti, cj] = True
    is_st = np.zeros((T, N), dtype=bool)
    is_st[ti, cj] = r_st != 0
    del r_codes, r_dates, r_open, r_high, r_low, r_close, r_pre, r_vol, r_amt, r_st, ti, cj, rows
    for name in _PANEL_OHLC:
        wide[name] = _fill_forward(wide[name], traded)
    g = _fill_forward(g, traded)
    close_raw = _fill_forward(close_raw, traded)
    preclose_raw = _fill_forward(preclose_raw, traded)
    is_st = _fill_forward(is_st, traded)
    listed_days = _panel_listed_days(dates, codes, cal, _load_meta(), first_dates, data_dates)
    logger.info("面板已加载：%d 个交易日 × %d 只股票（%d–%d，n_bars=%s）", T, N, d0, d1, n_bars)
    return Panel(
        dates=dates,
        codes=codes,
        open=wide["open"],
        high=wide["high"],
        low=wide["low"],
        close=wide["close"],
        volume=volume,
        amount=amount,
        g=g,
        close_raw=close_raw,
        preclose_raw=preclose_raw,
        lim=lim,
        traded=traded,
        is_st=is_st,
        listed_days=listed_days,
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

