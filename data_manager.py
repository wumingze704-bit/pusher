"""数据层：交易日历、BaoStock 会话、股票元数据与 Parquet 存储。

对应 DESIGN_SPEC §2.3、§2.4、§3.1、§3.2、§3.8；本文件目前覆盖 T02（会话与元数据）
与 T03（Parquet 存储层），并按 §8 的契约先定义 ``Panel`` / ``UpdateReport``，
供后续任务（T04–T08）直接使用。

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
