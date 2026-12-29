"""全局配置：参数、路径与密钥读取（DESIGN_SPEC §8 / §9）。

约定：
- 业务代码禁止写死数值，一律从本模块的 ``STRATEGY`` / ``RISK`` / ``BACKTEST`` /
  ``PATHS`` 以及模块级常量读取。
- 密钥只从环境变量读取；模块导入时自动加载项目根目录的 ``.env``
  （自己实现的 KEY=VALUE 解析，不依赖 python-dotenv）。
- 四个参数 dataclass 都是 ``frozen=True``，运行期需要改动时用
  ``dataclasses.replace()`` 生成副本（测试和稳健性检验都这么做）。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 模块级常量（DESIGN_SPEC §8）
# ---------------------------------------------------------------------------

TZ: str = "Asia/Shanghai"
ROOT: Path = Path(__file__).resolve().parent
CAPITAL: float = 20000.0  # 使用者可每天手动更新
ENV_FILE: Path = ROOT / ".env"

# 风险上限的硬约束（§1：validate() 允许的单笔风险上限为 2.5%）
RISK_PCT_HARD_CAP: float = 0.025

# 运行参数（§9「运行」分组）。四个参数 dataclass 分别只覆盖
# 策略 / 风控 / 回测，运行参数没有归属的 dataclass，因此放在模块级。
RUN_NOT_BEFORE: str = "15:30"  # 北京时间早于该时刻不跑主任务，防止用到盘中数据
BS_DATA_READY_AFTER: str = "17:30"  # §2.3：BaoStock 当日日线在北京时间该时刻之后才可用
HTTP_TIMEOUT: tuple[float, float] = (5.0, 20.0)  # (连接超时, 读取超时) 秒
RETRIES: int = 3  # HTTP 重试次数
BS_TIMEOUT: float = 30.0  # BaoStock socket 超时（秒）
BS_MIN_INTERVAL: float = 0.05  # BaoStock 相邻请求最小间隔（秒）
BS_RELOGIN_EVERY: int = 200  # BaoStock 每 N 次请求主动重新登录
BS_RETRIES: int = 3  # BaoStock 失败后的退避重试次数
# 每日快照的数据源链（T07A / DECISION.md）：按顺序尝试，失败或未通过校验就换下一个，"bs" 永远在最后
SNAPSHOT_SOURCES: tuple[str, ...] = ("tx", "em", "sina", "bs")
TX_BATCH: int = 60  # 腾讯行情每批代码数
TX_INTERVAL: float = 0.2  # 腾讯行情批次间隔（秒）
SINA_BATCH: int = 200  # 新浪行情每批代码数
SINA_INTERVAL: float = 0.5  # 新浪行情批次间隔（秒）
# BaoStock 调度的实测参数（T07A / reports/probe/DECISION.md）：单只单日请求耗时。
# 初版用探测时的单日中位数 + 0.05 秒 = 0.6609；复核发现探测时是冷会话（含 32.7 秒长尾），
# 全市场实测 3,186 只 / 901.56 秒 = 0.2829 秒/只（见 TEST_REPORT T07A-4），故改为实测均值 0.2829。
BS_SEC_PER_CODE: float = 0.2829
BS_WORKERS: int = 1  # BaoStock 全市场拉取的进程数（1 或 3）
BS_READY_SAMPLE: int = 50  # 就绪检查抽样的股票数
BS_READY_MIN: float = 0.98  # 就绪比例下限
BS_READY_RETRY_MIN: int = 15  # 未就绪时等待的分钟数
BS_READY_DEADLINE: str = "21:00"  # 北京时间，超过该时刻仍未就绪就放弃
RECONCILE_GROUPS: int = 1  # 对账分组数（1 = 一次全量；5 = 每个交易日 1 组）
BS_PUSH_MINUTES: float = 40.0  # 估算耗时超过该分钟数时，拉取开始前推送预计完成时间

# 策略切换（STRATEGIES §2.5）：改这一行即可切换；可以同时启用多个，排在前面的优先。
# 2026-12-29：S2–S10 研究策略已移除，注册表只剩 VCP（实盘主策略是短线轮动，见 ROTATION_ENABLED）
ACTIVE_STRATEGIES: tuple[str, ...] = ("vcp",)
STRATEGY_PARAMS: dict[str, dict] = {}  # 按策略名覆盖参数，只允许 §6.3 规定的调整（key_params）
SHADOW_ALL_STRATEGIES: bool = False  # 每天为全部已注册策略计算影子交易，用于每周的策略体检（只剩 VCP 时无影子）
# 短线轮动（rotation.py）：开启后每日推送改为「明日卖出 / 明日买入」清单，参数见 RotationParams
ROTATION_ENABLED: bool = True

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class ConfigError(Exception):
    """配置缺失或参数之间违反约束时抛出。"""


# ---------------------------------------------------------------------------
# 参数 dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StrategyParams:
    """§9 中的数据、趋势、流动性、收缩、VCP、闸门参数。"""

    # ---- 数据 ----
    RETENTION_BARS: int = 1250
    LIVE_LOAD_BARS: int = 400
    MAX_FILE_MB: float = 100.0
    MIN_LISTED_BARS: int = 250
    SUSPEND_LOOKBACK: int = 60
    SAMPLE_CHECK_N: int = 200
    CROSS_CHECK_N: int = 50
    CROSS_CHECK_N_COLDSTART: int = 100  # 冷启动时的跨源核对样本数

    # ---- 趋势 ----
    MA_FAST: int = 50
    MA_MID: int = 150
    MA_SLOW: int = 200
    MA_SLOW_RISING_BARS: int = 20
    LOOKBACK_52W: int = 240
    LOW_52W_MULT: float = 1.30
    HIGH_52W_MULT: float = 0.75
    RS_WEIGHTS: dict[int, float] = field(
        default_factory=lambda: {60: 0.4, 120: 0.2, 180: 0.2, 240: 0.2}
    )
    RS_MIN_PCT: float = 70.0

    # ---- 流动性 ----
    MIN_PRICE: float = 3.0
    MIN_AVG_AMOUNT_20: float = 5e7
    MIN_DAY_AMOUNT_20: float = 1e7
    YIZI_LOOKBACK: int = 20

    # ---- 收缩 ----
    ATR_SHORT: int = 10
    ATR_LONG: int = 50
    ATR_RATIO_MAX: float = 0.75
    VOL_SHORT: int = 5
    VOL_LONG: int = 50
    VOL_RATIO_MAX: float = 0.70

    # ---- VCP ----
    VCP_WINDOW: int = 150
    BASE_MIN: int = 20
    BASE_MAX: int = 120
    ZZ_ATR_MULT: float = 1.5
    ZZ_MIN: float = 0.04
    ZZ_MAX: float = 0.08
    N_CONTRACTIONS_MIN: int = 2
    N_CONTRACTIONS_MAX: int = 4
    D1_MIN: float = 0.10
    D1_MAX: float = 0.35
    DECAY_MAX: float = 0.85
    LAST_VS_FIRST_MAX: float = 0.50
    DLAST_MIN: float = 0.02
    DLAST_MAX: float = 0.08
    HIGHER_LOW_TOL: float = 0.02
    PIVOT_MAX_DIST: float = 0.06
    PIVOT_MIN_OF_BASE: float = 0.85
    LAST_CONTRACTION_MIN_BARS: int = 3

    # ---- 闸门 ----
    REGIME_ENABLED: bool = True
    BREADTH_HALF: float = 0.40
    BREADTH_STOP: float = 0.25
    PANIC_LIMDOWN: float = 0.03
    PANIC_DOWN_SHARE: float = 0.85
    PANIC_EW_RET: float = -0.03
    PANIC_HOLD: int = 5
    TREND_BREAK_BREADTH: float = 0.30
    VOL_WIN: int = 20
    VOL_PCTL_WIN: int = 250
    VOL_PCTL_HALF: float = 90.0
    SHADOW_LOOKBACK: int = 120
    FAIL_DAYS: int = 5
    FAIL_N: int = 10
    FAIL_MIN: int = 5
    FAIL_RATE: float = 0.60
    CONSEC_STOPS: int = 3
    SHADOW_DD_R: float = 7.0
    SHADOW_DD_HOLD: int = 10
    RECOVER_DAYS: int = 3
    HOLIDAY_RULE: bool = False
    HOLIDAY_GAP_DAYS: int = 5
    HOLIDAY_PRE_BARS: int = 2


@dataclass(frozen=True)
class RiskParams:
    """§9 中的资金风控、止损和条件单参数（``CAPITAL`` 是模块级常量）。"""

    RISK_PCT: float = 0.015
    ONE_LOT_RISK_CAP: float = 0.025  # 实际使用时乘以闸门系数
    MAX_POSITION_PCT: float = 1.0
    MAX_POSITIONS: int = 3
    EXCLUDE_UNAFFORDABLE: bool = True
    BUY_SLIPPAGE: float = 0.01
    ATR_STOP_MULT: float = 1.5
    MIN_STOP_PCT: float = 0.04
    MAX_STOP_PCT: float = 0.08
    TICK_EPS: float = 0.0005
    LIMIT_PCT: int = 10  # 主板涨跌停幅度
    TOP_N: int = 10
    COMPACT_N: int = 20
    PRIORITY_N: int = 3
    # §4.5 条件单：trigger = floor_tick(pivot) + TRIGGER_TICK；
    # buy_limit = min(floor_tick(trigger * BUY_LIMIT_MULT), limit_up_next)
    TRIGGER_TICK: float = 0.01
    BUY_LIMIT_MULT: float = 1.01


@dataclass(frozen=True)
class BacktestParams:
    """§9 中的费率表、滑点、离场和稳健性检验参数。"""

    COMMISSION: float = 0.00018
    MIN_COMMISSION: float = 5.0
    # {"stamp": 印花税, "transfer": 过户费}，每项为 ((生效日期, 费率), ...)，
    # 生效日期升序，第一项为 0
    FEE_SCHEDULE: dict[str, tuple[tuple[int, float], ...]] = field(
        default_factory=lambda: {
            "stamp": ((0, 0.001), (20230828, 0.0005)),
            "transfer": ((0, 0.00002), (20220429, 0.00001)),
        }
    )
    FILL_SLIPPAGE: float = 0.002  # 买入触发和盘中止损都使用
    SHADOW_CAPITAL: float = 20000.0  # 固定，不随 CAPITAL 变化
    LIMIT_QUEUE_PCT: float = 0.99
    BREAKEVEN_R: float = 1.5
    TRAIL_MA: int = 20
    TIGHT_MA: int = 10
    TIGHTEN_GAIN: float = 0.20
    IS_RATIO: float = 0.6
    BOOTSTRAP_N: int = 2000
    RANDOM_SEEDS: int = 20
    SENS_PCT: float = 0.2
    MAX_BT_MEM_MB: float = 800.0  # 20261226 起由 480 提到 800（稳健性检验实测峰值 521–532MB）

    @property
    def stamp_duty_schedule(self) -> tuple[tuple[int, float], ...]:
        """印花税费率表（卖出方向）：((生效日期, 费率), ...)。"""
        return self.FEE_SCHEDULE["stamp"]

    @property
    def transfer_fee_schedule(self) -> tuple[tuple[int, float], ...]:
        """过户费费率表（双向）：((生效日期, 费率), ...)。"""
        return self.FEE_SCHEDULE["transfer"]


@dataclass(frozen=True)
class RotationParams:
    """短线轮动（``rotation.py``）参数：每天收盘后决策，次日集合竞价限价成交。

    打分 = 三个因子在股票池内的百分位等权平均后再取百分位：
    低 MAX（20 日最大单日涨幅小）、非流动性（|日收益| / 成交额 的 20 日均值大）、
    距 60 日高点远（复权收盘 / 60 日最高复权收盘 小）。
    费用沿用 ``BacktestParams``（佣金、最低佣金、印花税、过户费）。
    """

    CAPITAL: float = 100000.0  # 账本首次创建时的初始现金（之后以 data/rotation_book.json 为准）
    SLOTS: int = 6  # 同时持仓数
    TOP_PCT: float = 0.02  # 买入候选：总分百分位 ≥ 1 − TOP_PCT
    KEEP_PCT: float = 0.70  # 任意一天总分百分位 < KEEP_PCT → 卖出
    HOLD_MIN_DAYS: int = 3  # 持有满 N 天（买入当天算第 1 天）后，跌出前 TOP_PCT 就卖出
    STOP_RATIO: float = 0.85  # 复权收盘 / 复权买入价 ≤ STOP_RATIO → 卖出
    PRICE_MIN: float = 3.0  # 买入时收盘价下限（元）
    PRICE_MAX: float = 100.0  # 买入时收盘价上限（元）
    CHASE_MAX: float = 0.05  # 信号日涨幅 > CHASE_MAX 的不买
    MAX_BUYS_PER_DAY: int = 2  # 每天最多新买几只
    INDUSTRY_CAP: int = 2  # 同一行业最多持有几只（未知行业不限）
    BUY_LIMIT_MULT: float = 1.02  # 买入限价 = floor_tick(昨收 × 1.02)，且不超过涨停价
    # 卖出限价 = floor_tick(昨收 × 0.95)；开盘价低于它当天不成交，次日重挂。
    # 2026-12-29：0.97 → 0.95（2010–2026 长历史：年化 13.6%→16.4%、最大回撤 −73.6%→−66.7%、
    # 卖单未成交 1296→947 次；0.90–0.95 为平台区。研究脚本：reports/_rotation_sweep.py /
    # _rotation_candidate.py；长历史数据：tools/build_long_history.py）
    SELL_LIMIT_MULT: float = 0.95
    COOLDOWN_DAYS: int = 3  # 卖出决策后 N 个交易日内不再买回同一只
    MIN_LISTED_BARS: int = 250  # 股票池：上市满 N 个交易日
    MIN_AVG_AMOUNT: float = 5e7  # 股票池：20 日平均成交额下限（元，只算有交易的日子）
    AMOUNT_WINDOW: int = 20
    MAX_WINDOW: int = 20  # 低 MAX 因子窗口
    ILLIQ_WINDOW: int = 20  # 非流动性因子窗口
    MIN_VALID_BARS: int = 15  # 上面三个窗口内至少有几天有交易
    DRAWDOWN_WINDOW: int = 60  # 距高点因子窗口
    PRICE_MIN_UNIVERSE: float = 3.0  # 股票池：收盘价下限（元）
    OPEN_SLIPPAGE: float = 0.001  # 集合竞价成交价 = 开盘价 × (1 ± 滑点)
    RANDOM_HOLD_DAYS: int = 8  # 随机对照：持有满 N 天卖出
    BT_START: int = 20221028  # 回测默认起点（研究时的起点）
    OOS_START: int = 20241205  # 样本外起点（与 reports/strategies/SPLIT.json 一致）


@dataclass(frozen=True)
class Paths:
    """全部数据、日志和报告路径（§2.2 / §8）。"""

    root: Path
    data_dir: Path
    daily_file: Path
    meta_file: Path
    gbase_file: Path
    calendar_file: Path
    state_file: Path
    lock_file: Path
    log_dir: Path
    report_dir: Path
    holdings_file: Path = Path("data/holdings.csv")  # T19：使用者手动维护的持仓表
    extras_file: Path = Path("data/extras.parquet")  # T21：换手率 / 估值（BaoStock 日线回填）
    industry_file: Path = Path("data/industry.parquet")  # T21：行业分类（当前快照）
    rotation_book_file: Path = Path("data/rotation_book.json")  # 短线轮动的账本（持仓 / 现金 / 待执行委托）

    @classmethod
    def under(cls, root: Path | str) -> "Paths":
        """以 ``root`` 为项目根目录，按 §2.2 的目录结构构造全部路径。"""
        base = Path(root)
        data_dir = base / "data"
        return cls(
            root=base,
            data_dir=data_dir,
            daily_file=data_dir / "daily.parquet",
            meta_file=data_dir / "meta.parquet",
            gbase_file=data_dir / "g_base.parquet",
            calendar_file=data_dir / "calendar.parquet",
            state_file=data_dir / "state.json",
            lock_file=data_dir / ".lock",
            log_dir=base / "logs",
            report_dir=base / "reports",
            holdings_file=data_dir / "holdings.csv",
            extras_file=data_dir / "extras.parquet",
            industry_file=data_dir / "industry.parquet",
            rotation_book_file=data_dir / "rotation_book.json",
        )

    @property
    def strategies_dir(self) -> Path:
        """策略验证报告目录（STRATEGIES §6.2：``reports/strategies/``）。"""
        return Path(self.report_dir) / "strategies"


STRATEGY = StrategyParams()
RISK = RiskParams()
BACKTEST = BacktestParams()
ROTATION = RotationParams()
PATHS = Paths.under(ROOT)


# ---------------------------------------------------------------------------
# .env 解析与密钥读取
# ---------------------------------------------------------------------------

_ENV_LOADED = False  # 导入时是否已经加载过 .env


def _parse_env_line(line: str) -> tuple[str, str] | None:
    """解析一行 KEY=VALUE；空行、注释行和无效行返回 None。"""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export "):
        text = text[len("export ") :].lstrip()
    key, sep, value = text.partition("=")
    key = key.strip()
    if not sep or not key:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return key, value[1:-1]
    # 未加引号时，空白后的 # 视为行内注释
    for idx, char in enumerate(value):
        if char == "#" and idx > 0 and value[idx - 1] in " \t":
            value = value[:idx].rstrip()
            break
    return key, value


def load_env_file(path: Path | str = ENV_FILE, *, override: bool = False) -> dict[str, str]:
    """解析 KEY=VALUE 格式的 .env 并写入 ``os.environ``，返回解析结果。

    已存在于环境变量中的键默认不覆盖；空值不写入环境变量。
    文件不存在时静默返回空字典；读取失败只记录不含内容的警告。
    """
    env_path = Path(path)
    parsed: dict[str, str] = {}
    try:
        raw = env_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return parsed
    except OSError as exc:
        logger.warning("读取 .env 失败（%s）：%s", env_path.name, type(exc).__name__)
        return parsed
    for line in raw.splitlines():
        item = _parse_env_line(line)
        if item is None:
            continue
        key, value = item
        parsed[key] = value
        if (override or key not in os.environ) and value:
            os.environ[key] = value
    return parsed


def _load_env_once() -> None:
    """启动时加载项目根目录的 .env；重复调用不会重新加载。"""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    load_env_file(ENV_FILE)


def get_secret(name: str) -> str:
    """从环境变量读取密钥（导入时已加载 .env）。

    缺失或为空时抛出 ``ConfigError``；异常信息只包含变量名，不含任何密钥内容。
    """
    key = name.strip() if isinstance(name, str) else ""
    if not key:
        raise ConfigError("密钥名称不能为空")
    _load_env_once()
    value = os.environ.get(key, "").strip()
    if not value:
        raise ConfigError(f"缺少环境变量 {key}，请在项目根目录 .env 或进程环境中配置")
    return value


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    """条件不成立时抛出 ConfigError。"""
    if not condition:
        raise ConfigError(message)


def _validate_fee_schedule(kind: str, schedule: object) -> None:
    """校验单张费率表：非空、第一项为 0、日期严格升序、费率在 [0, 1]。"""
    _require(
        isinstance(schedule, (tuple, list)) and len(schedule) > 0,
        f"FEE_SCHEDULE[{kind}] 必须是非空序列",
    )
    dates: list[int] = []
    for item in schedule:  # type: ignore[union-attr]
        _require(
            isinstance(item, (tuple, list)) and len(item) == 2,
            f"FEE_SCHEDULE[{kind}] 每一项必须是 (生效日期, 费率)",
        )
        date, rate = item
        _require(
            isinstance(date, int) and not isinstance(date, bool) and date >= 0,
            f"FEE_SCHEDULE[{kind}] 日期必须是非负整数：{date!r}",
        )
        _require(
            isinstance(rate, (int, float)) and not isinstance(rate, bool) and 0 <= rate <= 1,
            f"FEE_SCHEDULE[{kind}] 的费率必须在 [0, 1] 内：{rate!r}",
        )
        dates.append(date)
    _require(dates[0] == 0, f"FEE_SCHEDULE[{kind}] 的第一项生效日期必须为 0")
    _require(
        all(later > earlier for earlier, later in zip(dates, dates[1:])),
        f"FEE_SCHEDULE[{kind}] 的日期必须严格升序：{dates}",
    )


def _validate_strategy(sp: StrategyParams) -> None:
    """校验策略参数之间的约束关系。"""
    _require(sp.RETENTION_BARS >= 1, f"RETENTION_BARS 必须 ≥ 1：{sp.RETENTION_BARS}")
    _require(sp.LIVE_LOAD_BARS >= 1, f"LIVE_LOAD_BARS 必须 ≥ 1：{sp.LIVE_LOAD_BARS}")
    _require(
        sp.LIVE_LOAD_BARS <= sp.RETENTION_BARS,
        f"LIVE_LOAD_BARS({sp.LIVE_LOAD_BARS}) 不能大于 RETENTION_BARS({sp.RETENTION_BARS})",
    )
    _require(sp.MAX_FILE_MB > 0, f"MAX_FILE_MB 必须 > 0：{sp.MAX_FILE_MB}")
    _require(sp.MIN_LISTED_BARS >= 1, f"MIN_LISTED_BARS 必须 ≥ 1：{sp.MIN_LISTED_BARS}")
    _require(sp.SUSPEND_LOOKBACK >= 1, f"SUSPEND_LOOKBACK 必须 ≥ 1：{sp.SUSPEND_LOOKBACK}")
    for name in ("SAMPLE_CHECK_N", "CROSS_CHECK_N", "CROSS_CHECK_N_COLDSTART"):
        _require(getattr(sp, name) >= 1, f"{name} 必须 ≥ 1：{getattr(sp, name)}")

    _require(
        1 <= sp.MA_FAST < sp.MA_MID < sp.MA_SLOW,
        f"要求 MA_FAST < MA_MID < MA_SLOW（当前 {sp.MA_FAST}/{sp.MA_MID}/{sp.MA_SLOW}）",
    )
    _require(sp.MA_SLOW_RISING_BARS >= 1, f"MA_SLOW_RISING_BARS 必须 ≥ 1：{sp.MA_SLOW_RISING_BARS}")
    _require(
        sp.LIVE_LOAD_BARS >= sp.MA_SLOW + sp.MA_SLOW_RISING_BARS,
        f"LIVE_LOAD_BARS({sp.LIVE_LOAD_BARS}) 不足以完成均线预热"
        f"（至少 {sp.MA_SLOW + sp.MA_SLOW_RISING_BARS} 根）",
    )
    _require(sp.LOOKBACK_52W >= 2, f"LOOKBACK_52W 必须 ≥ 2：{sp.LOOKBACK_52W}")
    _require(sp.LOW_52W_MULT > 1, f"LOW_52W_MULT 必须 > 1：{sp.LOW_52W_MULT}")
    _require(0 < sp.HIGH_52W_MULT < 1, f"HIGH_52W_MULT 必须在 (0, 1) 内：{sp.HIGH_52W_MULT}")
    _require(bool(sp.RS_WEIGHTS), "RS_WEIGHTS 不能为空")
    _require(
        all(
            isinstance(k, int) and not isinstance(k, bool) and k > 0 and v > 0
            for k, v in sp.RS_WEIGHTS.items()
        ),
        "RS_WEIGHTS 的窗口和权重都必须为正数",
    )
    _require(0 < sp.RS_MIN_PCT < 100, f"RS_MIN_PCT 必须在 (0, 100) 内：{sp.RS_MIN_PCT}")

    _require(sp.MIN_PRICE > 0, f"MIN_PRICE 必须 > 0：{sp.MIN_PRICE}")
    _require(sp.MIN_DAY_AMOUNT_20 > 0, f"MIN_DAY_AMOUNT_20 必须 > 0：{sp.MIN_DAY_AMOUNT_20}")
    _require(
        sp.MIN_AVG_AMOUNT_20 >= sp.MIN_DAY_AMOUNT_20,
        f"MIN_AVG_AMOUNT_20({sp.MIN_AVG_AMOUNT_20}) 不能小于"
        f" MIN_DAY_AMOUNT_20({sp.MIN_DAY_AMOUNT_20})",
    )
    _require(sp.YIZI_LOOKBACK >= 1, f"YIZI_LOOKBACK 必须 ≥ 1：{sp.YIZI_LOOKBACK}")

    _require(
        1 <= sp.ATR_SHORT < sp.ATR_LONG,
        f"要求 ATR_SHORT < ATR_LONG（当前 {sp.ATR_SHORT}/{sp.ATR_LONG}）",
    )
    _require(0 < sp.ATR_RATIO_MAX <= 1, f"ATR_RATIO_MAX 必须在 (0, 1] 内：{sp.ATR_RATIO_MAX}")
    _require(
        1 <= sp.VOL_SHORT < sp.VOL_LONG,
        f"要求 VOL_SHORT < VOL_LONG（当前 {sp.VOL_SHORT}/{sp.VOL_LONG}）",
    )
    _require(0 < sp.VOL_RATIO_MAX <= 1, f"VOL_RATIO_MAX 必须在 (0, 1] 内：{sp.VOL_RATIO_MAX}")

    _validate_vcp(sp)
    _validate_regime(sp)


def _validate_vcp(sp: StrategyParams) -> None:
    """校验 VCP 相关参数之间的约束关系。"""
    _require(
        2 <= sp.BASE_MIN < sp.BASE_MAX,
        f"要求 2 ≤ BASE_MIN < BASE_MAX（当前 {sp.BASE_MIN}/{sp.BASE_MAX}）",
    )
    _require(
        sp.VCP_WINDOW >= sp.BASE_MAX,
        f"VCP_WINDOW({sp.VCP_WINDOW}) 必须 ≥ BASE_MAX({sp.BASE_MAX})",
    )
    _require(sp.ZZ_ATR_MULT > 0, f"ZZ_ATR_MULT 必须 > 0：{sp.ZZ_ATR_MULT}")
    _require(0 < sp.ZZ_MIN < sp.ZZ_MAX, f"要求 0 < ZZ_MIN < ZZ_MAX（当前 {sp.ZZ_MIN}/{sp.ZZ_MAX}）")
    _require(
        1 <= sp.N_CONTRACTIONS_MIN <= sp.N_CONTRACTIONS_MAX,
        f"要求 1 ≤ N_CONTRACTIONS_MIN ≤ N_CONTRACTIONS_MAX"
        f"（当前 {sp.N_CONTRACTIONS_MIN}/{sp.N_CONTRACTIONS_MAX}）",
    )
    _require(0 < sp.D1_MIN < sp.D1_MAX, f"要求 0 < D1_MIN < D1_MAX（当前 {sp.D1_MIN}/{sp.D1_MAX}）")
    _require(0 < sp.DECAY_MAX <= 1, f"DECAY_MAX 必须在 (0, 1] 内：{sp.DECAY_MAX}")
    _require(
        0 < sp.LAST_VS_FIRST_MAX <= 1,
        f"LAST_VS_FIRST_MAX 必须在 (0, 1] 内：{sp.LAST_VS_FIRST_MAX}",
    )
    _require(
        0 < sp.DLAST_MIN < sp.DLAST_MAX,
        f"要求 0 < DLAST_MIN < DLAST_MAX（当前 {sp.DLAST_MIN}/{sp.DLAST_MAX}）",
    )
    _require(0 <= sp.HIGHER_LOW_TOL < 1, f"HIGHER_LOW_TOL 必须在 [0, 1) 内：{sp.HIGHER_LOW_TOL}")
    _require(0 <= sp.PIVOT_MAX_DIST < 1, f"PIVOT_MAX_DIST 必须在 [0, 1) 内：{sp.PIVOT_MAX_DIST}")
    _require(
        0 < sp.PIVOT_MIN_OF_BASE <= 1,
        f"PIVOT_MIN_OF_BASE 必须在 (0, 1] 内：{sp.PIVOT_MIN_OF_BASE}",
    )
    _require(
        sp.LAST_CONTRACTION_MIN_BARS >= 1,
        f"LAST_CONTRACTION_MIN_BARS 必须 ≥ 1：{sp.LAST_CONTRACTION_MIN_BARS}",
    )


def _validate_regime(sp: StrategyParams) -> None:
    """校验市场风险闸门参数之间的约束关系。"""
    _require(
        0 < sp.BREADTH_STOP < sp.BREADTH_HALF <= 1,
        f"要求 0 < BREADTH_STOP < BREADTH_HALF ≤ 1（当前 {sp.BREADTH_STOP}/{sp.BREADTH_HALF}）",
    )
    _require(0 < sp.PANIC_LIMDOWN <= 1, f"PANIC_LIMDOWN 必须在 (0, 1] 内：{sp.PANIC_LIMDOWN}")
    _require(0 < sp.PANIC_DOWN_SHARE <= 1, f"PANIC_DOWN_SHARE 必须在 (0, 1] 内：{sp.PANIC_DOWN_SHARE}")
    _require(sp.PANIC_EW_RET < 0, f"PANIC_EW_RET 必须为负：{sp.PANIC_EW_RET}")
    _require(sp.PANIC_HOLD >= 1, f"PANIC_HOLD 必须 ≥ 1：{sp.PANIC_HOLD}")
    _require(
        0 < sp.TREND_BREAK_BREADTH <= 1,
        f"TREND_BREAK_BREADTH 必须在 (0, 1] 内：{sp.TREND_BREAK_BREADTH}",
    )
    _require(sp.VOL_WIN >= 2, f"VOL_WIN 必须 ≥ 2：{sp.VOL_WIN}")
    _require(sp.VOL_PCTL_WIN >= sp.VOL_WIN, f"VOL_PCTL_WIN({sp.VOL_PCTL_WIN}) 必须 ≥ VOL_WIN({sp.VOL_WIN})")
    _require(0 < sp.VOL_PCTL_HALF <= 100, f"VOL_PCTL_HALF 必须在 (0, 100] 内：{sp.VOL_PCTL_HALF}")
    _require(sp.SHADOW_LOOKBACK >= 1, f"SHADOW_LOOKBACK 必须 ≥ 1：{sp.SHADOW_LOOKBACK}")
    _require(sp.FAIL_DAYS >= 1, f"FAIL_DAYS 必须 ≥ 1：{sp.FAIL_DAYS}")
    _require(1 <= sp.FAIL_MIN <= sp.FAIL_N, f"要求 1 ≤ FAIL_MIN ≤ FAIL_N（当前 {sp.FAIL_MIN}/{sp.FAIL_N}）")
    _require(0 < sp.FAIL_RATE <= 1, f"FAIL_RATE 必须在 (0, 1] 内：{sp.FAIL_RATE}")
    _require(sp.CONSEC_STOPS >= 1, f"CONSEC_STOPS 必须 ≥ 1：{sp.CONSEC_STOPS}")
    _require(sp.SHADOW_DD_R > 0, f"SHADOW_DD_R 必须 > 0：{sp.SHADOW_DD_R}")
    _require(sp.SHADOW_DD_HOLD >= 1, f"SHADOW_DD_HOLD 必须 ≥ 1：{sp.SHADOW_DD_HOLD}")
    _require(sp.RECOVER_DAYS >= 0, f"RECOVER_DAYS 必须 ≥ 0：{sp.RECOVER_DAYS}")
    _require(sp.HOLIDAY_GAP_DAYS >= 1, f"HOLIDAY_GAP_DAYS 必须 ≥ 1：{sp.HOLIDAY_GAP_DAYS}")
    _require(sp.HOLIDAY_PRE_BARS >= 0, f"HOLIDAY_PRE_BARS 必须 ≥ 0：{sp.HOLIDAY_PRE_BARS}")


def _validate_risk(rp: RiskParams) -> None:
    """校验资金风控与条件单参数之间的约束关系。"""
    _require(CAPITAL > 0, f"CAPITAL 必须 > 0：{CAPITAL}")
    _require(
        0 < rp.RISK_PCT <= RISK_PCT_HARD_CAP,
        f"RISK_PCT 必须在 (0, {RISK_PCT_HARD_CAP}] 内：{rp.RISK_PCT}",
    )
    _require(0 < rp.ONE_LOT_RISK_CAP <= 1, f"ONE_LOT_RISK_CAP 必须在 (0, 1] 内：{rp.ONE_LOT_RISK_CAP}")
    _require(
        0 < rp.MAX_POSITION_PCT <= 1,
        f"MAX_POSITION_PCT 必须在 (0, 1] 内：{rp.MAX_POSITION_PCT}",
    )
    _require(rp.MAX_POSITIONS >= 1, f"MAX_POSITIONS 必须 ≥ 1：{rp.MAX_POSITIONS}")
    _require(0 <= rp.BUY_SLIPPAGE < 0.1, f"BUY_SLIPPAGE 必须在 [0, 0.1) 内：{rp.BUY_SLIPPAGE}")
    _require(rp.ATR_STOP_MULT > 0, f"ATR_STOP_MULT 必须 > 0：{rp.ATR_STOP_MULT}")
    _require(
        0 < rp.MIN_STOP_PCT < rp.MAX_STOP_PCT < 0.5,
        f"要求 0 < MIN_STOP_PCT < MAX_STOP_PCT < 0.5（当前 {rp.MIN_STOP_PCT}/{rp.MAX_STOP_PCT}）",
    )
    _require(0 <= rp.TICK_EPS < 0.01, f"TICK_EPS 必须在 [0, 0.01) 内：{rp.TICK_EPS}")
    _require(0 < rp.LIMIT_PCT <= 30, f"LIMIT_PCT 必须在 (0, 30] 内：{rp.LIMIT_PCT}")
    _require(rp.TOP_N >= 1, f"TOP_N 必须 ≥ 1：{rp.TOP_N}")
    _require(rp.COMPACT_N >= 1, f"COMPACT_N 必须 ≥ 1：{rp.COMPACT_N}")
    _require(
        1 <= rp.PRIORITY_N <= rp.TOP_N,
        f"要求 1 ≤ PRIORITY_N ≤ TOP_N（当前 {rp.PRIORITY_N}/{rp.TOP_N}）",
    )
    _require(rp.TRIGGER_TICK > 0, f"TRIGGER_TICK 必须 > 0：{rp.TRIGGER_TICK}")
    _require(rp.BUY_LIMIT_MULT > 1, f"BUY_LIMIT_MULT 必须 > 1：{rp.BUY_LIMIT_MULT}")


def _validate_backtest(bp: BacktestParams) -> None:
    """校验回测费率、滑点、离场与稳健性参数之间的约束关系。"""
    _require(0 <= bp.COMMISSION <= 0.01, f"COMMISSION 必须在 [0, 0.01] 内：{bp.COMMISSION}")
    _require(bp.MIN_COMMISSION >= 0, f"MIN_COMMISSION 必须 ≥ 0：{bp.MIN_COMMISSION}")
    _require(
        isinstance(bp.FEE_SCHEDULE, dict) and set(bp.FEE_SCHEDULE) == {"stamp", "transfer"},
        "FEE_SCHEDULE 必须是只包含 stamp（印花税）和 transfer（过户费）的字典",
    )
    for kind in ("stamp", "transfer"):
        _validate_fee_schedule(kind, bp.FEE_SCHEDULE[kind])
    _require(0 <= bp.FILL_SLIPPAGE < 0.1, f"FILL_SLIPPAGE 必须在 [0, 0.1) 内：{bp.FILL_SLIPPAGE}")
    _require(bp.SHADOW_CAPITAL > 0, f"SHADOW_CAPITAL 必须 > 0：{bp.SHADOW_CAPITAL}")
    _require(0 < bp.LIMIT_QUEUE_PCT <= 1, f"LIMIT_QUEUE_PCT 必须在 (0, 1] 内：{bp.LIMIT_QUEUE_PCT}")
    _require(bp.BREAKEVEN_R > 0, f"BREAKEVEN_R 必须 > 0：{bp.BREAKEVEN_R}")
    _require(
        1 <= bp.TIGHT_MA <= bp.TRAIL_MA,
        f"要求 1 ≤ TIGHT_MA ≤ TRAIL_MA（当前 {bp.TIGHT_MA}/{bp.TRAIL_MA}）",
    )
    _require(0 < bp.TIGHTEN_GAIN < 1, f"TIGHTEN_GAIN 必须在 (0, 1) 内：{bp.TIGHTEN_GAIN}")
    _require(0 < bp.IS_RATIO < 1, f"IS_RATIO 必须在 (0, 1) 内：{bp.IS_RATIO}")
    _require(bp.BOOTSTRAP_N >= 1, f"BOOTSTRAP_N 必须 ≥ 1：{bp.BOOTSTRAP_N}")
    _require(bp.RANDOM_SEEDS >= 1, f"RANDOM_SEEDS 必须 ≥ 1：{bp.RANDOM_SEEDS}")
    _require(0 < bp.SENS_PCT < 1, f"SENS_PCT 必须在 (0, 1) 内：{bp.SENS_PCT}")
    _require(bp.MAX_BT_MEM_MB > 0, f"MAX_BT_MEM_MB 必须 > 0：{bp.MAX_BT_MEM_MB}")


def _validate_runtime() -> None:
    """校验模块级运行参数。"""
    _require(bool(TZ), "TZ 不能为空")
    _require(
        bool(_HHMM_RE.match(str(RUN_NOT_BEFORE))),
        f"RUN_NOT_BEFORE 必须是 HH:MM（当前 {RUN_NOT_BEFORE!r}）",
    )
    _require(
        bool(_HHMM_RE.match(str(BS_DATA_READY_AFTER))),
        f"BS_DATA_READY_AFTER 必须是 HH:MM（当前 {BS_DATA_READY_AFTER!r}）",
    )
    _require(
        isinstance(HTTP_TIMEOUT, (tuple, list))
        and len(HTTP_TIMEOUT) == 2
        and all(isinstance(t, (int, float)) and t > 0 for t in HTTP_TIMEOUT),
        f"HTTP_TIMEOUT 必须是两个正数的 (连接超时, 读取超时)：{HTTP_TIMEOUT!r}",
    )
    _require(isinstance(RETRIES, int) and RETRIES >= 0, f"RETRIES 必须是非负整数：{RETRIES!r}")
    _require(BS_TIMEOUT > 0, f"BS_TIMEOUT 必须 > 0：{BS_TIMEOUT}")
    _require(BS_MIN_INTERVAL >= 0, f"BS_MIN_INTERVAL 必须 ≥ 0：{BS_MIN_INTERVAL}")
    _require(
        isinstance(BS_RELOGIN_EVERY, int) and BS_RELOGIN_EVERY >= 1,
        f"BS_RELOGIN_EVERY 必须是正整数：{BS_RELOGIN_EVERY!r}",
    )
    _require(isinstance(BS_RETRIES, int) and BS_RETRIES >= 0, f"BS_RETRIES 必须是非负整数：{BS_RETRIES!r}")
    _require(
        bool(SNAPSHOT_SOURCES) and all(name in ("em", "tx", "sina", "bs") for name in SNAPSHOT_SOURCES),
        f"SNAPSHOT_SOURCES 只能包含 em / tx / sina / bs：{SNAPSHOT_SOURCES!r}",
    )
    _require(SNAPSHOT_SOURCES[-1] == "bs", f"SNAPSHOT_SOURCES 的最后一项必须是 bs：{SNAPSHOT_SOURCES!r}")
    _require(TX_BATCH >= 1 and TX_INTERVAL >= 0, f"TX_BATCH / TX_INTERVAL 非法：{TX_BATCH}/{TX_INTERVAL}")
    _require(SINA_BATCH >= 1 and SINA_INTERVAL >= 0, f"SINA_BATCH / SINA_INTERVAL 非法：{SINA_BATCH}/{SINA_INTERVAL}")
    _require(BS_SEC_PER_CODE >= 0, f"BS_SEC_PER_CODE 必须 ≥ 0：{BS_SEC_PER_CODE}")
    _require(BS_WORKERS in (1, 2, 3), f"BS_WORKERS 只能是 1 / 2 / 3：{BS_WORKERS}")
    _require(BS_READY_SAMPLE >= 1, f"BS_READY_SAMPLE 必须 ≥ 1：{BS_READY_SAMPLE}")
    _require(0 < BS_READY_MIN <= 1, f"BS_READY_MIN 必须在 (0, 1] 内：{BS_READY_MIN}")
    _require(BS_READY_RETRY_MIN >= 1, f"BS_READY_RETRY_MIN 必须 ≥ 1：{BS_READY_RETRY_MIN}")
    _require(bool(_HHMM_RE.match(str(BS_READY_DEADLINE))), f"BS_READY_DEADLINE 必须是 HH:MM：{BS_READY_DEADLINE!r}")
    _require(RECONCILE_GROUPS in (1, 5), f"RECONCILE_GROUPS 只能是 1 或 5：{RECONCILE_GROUPS}")
    _require(BS_PUSH_MINUTES >= 0, f"BS_PUSH_MINUTES 必须 ≥ 0：{BS_PUSH_MINUTES}")


def _validate_strategies() -> None:
    """校验策略切换相关的模块级配置（STRATEGIES §2.5）。"""
    _require(
        isinstance(ACTIVE_STRATEGIES, (tuple, list)) and len(ACTIVE_STRATEGIES) >= 1,
        "ACTIVE_STRATEGIES 必须是非空序列（例如 (\"vcp\",)）",
    )
    _require(
        all(isinstance(name, str) and name.strip() for name in ACTIVE_STRATEGIES),
        f"ACTIVE_STRATEGIES 的每一项必须是非空字符串：{ACTIVE_STRATEGIES!r}",
    )
    _require(
        len(set(ACTIVE_STRATEGIES)) == len(ACTIVE_STRATEGIES),
        f"ACTIVE_STRATEGIES 不能有重复项：{ACTIVE_STRATEGIES!r}",
    )
    _require(isinstance(STRATEGY_PARAMS, dict), "STRATEGY_PARAMS 必须是 {策略名: {参数: 值}} 字典")
    for name, overrides in STRATEGY_PARAMS.items():
        _require(isinstance(name, str) and bool(name), f"STRATEGY_PARAMS 的策略名非法：{name!r}")
        _require(isinstance(overrides, dict), f"STRATEGY_PARAMS[{name}] 必须是字典")
    _require(isinstance(SHADOW_ALL_STRATEGIES, bool), "SHADOW_ALL_STRATEGIES 必须是 bool")


def _validate_rotation(rp: RotationParams) -> None:
    """校验短线轮动参数（RotationParams）。"""
    _require(isinstance(ROTATION_ENABLED, bool), "ROTATION_ENABLED 必须是 bool")
    _require(rp.CAPITAL > 0, f"ROTATION.CAPITAL 必须 > 0：{rp.CAPITAL}")
    for name in ("SLOTS", "HOLD_MIN_DAYS", "MAX_BUYS_PER_DAY", "INDUSTRY_CAP", "MIN_LISTED_BARS",
                 "AMOUNT_WINDOW", "MAX_WINDOW", "ILLIQ_WINDOW", "MIN_VALID_BARS", "DRAWDOWN_WINDOW",
                 "RANDOM_HOLD_DAYS"):
        value = getattr(rp, name)
        _require(isinstance(value, int) and not isinstance(value, bool) and value >= 1,
                 f"ROTATION.{name} 必须是 ≥ 1 的整数：{value!r}")
    _require(isinstance(rp.COOLDOWN_DAYS, int) and rp.COOLDOWN_DAYS >= 0,
             f"ROTATION.COOLDOWN_DAYS 必须是 ≥ 0 的整数：{rp.COOLDOWN_DAYS!r}")
    _require(rp.MIN_VALID_BARS <= min(rp.AMOUNT_WINDOW, rp.MAX_WINDOW, rp.ILLIQ_WINDOW),
             "ROTATION.MIN_VALID_BARS 不能大于 AMOUNT_WINDOW / MAX_WINDOW / ILLIQ_WINDOW")
    _require(0 < rp.TOP_PCT < 1, f"ROTATION.TOP_PCT 必须在 (0, 1) 内：{rp.TOP_PCT}")
    _require(0 <= rp.KEEP_PCT < 1 - rp.TOP_PCT,
             f"ROTATION.KEEP_PCT 必须在 [0, 1 − TOP_PCT) 内：{rp.KEEP_PCT}")
    _require(0 < rp.STOP_RATIO < 1, f"ROTATION.STOP_RATIO 必须在 (0, 1) 内：{rp.STOP_RATIO}")
    _require(0 < rp.PRICE_MIN < rp.PRICE_MAX, "ROTATION.PRICE_MIN 必须 > 0 且 < PRICE_MAX")
    _require(rp.PRICE_MIN_UNIVERSE > 0, "ROTATION.PRICE_MIN_UNIVERSE 必须 > 0")
    _require(rp.MIN_AVG_AMOUNT >= 0, "ROTATION.MIN_AVG_AMOUNT 必须 ≥ 0")
    _require(-0.1 <= rp.CHASE_MAX <= 0.1, f"ROTATION.CHASE_MAX 必须在 [−0.1, 0.1] 内：{rp.CHASE_MAX}")
    _require(1.0 <= rp.BUY_LIMIT_MULT <= 1.1, f"ROTATION.BUY_LIMIT_MULT 必须在 [1, 1.1] 内：{rp.BUY_LIMIT_MULT}")
    _require(0.9 <= rp.SELL_LIMIT_MULT <= 1.0, f"ROTATION.SELL_LIMIT_MULT 必须在 [0.9, 1] 内：{rp.SELL_LIMIT_MULT}")
    _require(0 <= rp.OPEN_SLIPPAGE < 0.05, f"ROTATION.OPEN_SLIPPAGE 必须在 [0, 0.05) 内：{rp.OPEN_SLIPPAGE}")
    _require(rp.BT_START < rp.OOS_START, "ROTATION.BT_START 必须早于 OOS_START")


def validate() -> None:
    """校验全部参数（默认启动自检）；任何违反约束的情况都抛出 ConfigError。"""
    _require(isinstance(STRATEGY, StrategyParams), "STRATEGY 必须是 StrategyParams 实例")
    _require(isinstance(RISK, RiskParams), "RISK 必须是 RiskParams 实例")
    _require(isinstance(BACKTEST, BacktestParams), "BACKTEST 必须是 BacktestParams 实例")
    _require(isinstance(PATHS, Paths), "PATHS 必须是 Paths 实例")
    _validate_strategy(STRATEGY)
    _validate_risk(RISK)
    _validate_backtest(BACKTEST)
    _validate_runtime()
    _validate_strategies()
    _require(isinstance(ROTATION, RotationParams), "ROTATION 必须是 RotationParams 实例")
    _validate_rotation(ROTATION)


# 启动时自动加载项目根目录的 .env（不存在时静默跳过）
_load_env_once()
