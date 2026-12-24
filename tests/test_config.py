"""config.py 的单元测试（T01 验收）。

不联网、不读写真实 .env；所有环境变量改动都用 monkeypatch 隔离。
"""

from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path

import pytest

import config

# ---------------------------------------------------------------------------
# 默认值与 DESIGN_SPEC §9 参数总表一致
# ---------------------------------------------------------------------------

SPEC_DEFAULTS: dict[str, object] = {
    # 数据
    "STRATEGY.RETENTION_BARS": 1250,
    "STRATEGY.LIVE_LOAD_BARS": 400,
    "STRATEGY.MAX_FILE_MB": 100.0,
    "STRATEGY.MIN_LISTED_BARS": 250,
    "STRATEGY.SUSPEND_LOOKBACK": 60,
    "STRATEGY.SAMPLE_CHECK_N": 200,
    "STRATEGY.CROSS_CHECK_N": 50,
    "STRATEGY.CROSS_CHECK_N_COLDSTART": 100,
    # 趋势
    "STRATEGY.MA_FAST": 50,
    "STRATEGY.MA_MID": 150,
    "STRATEGY.MA_SLOW": 200,
    "STRATEGY.MA_SLOW_RISING_BARS": 20,
    "STRATEGY.LOOKBACK_52W": 240,
    "STRATEGY.LOW_52W_MULT": 1.30,
    "STRATEGY.HIGH_52W_MULT": 0.75,
    "STRATEGY.RS_WEIGHTS": {60: 0.4, 120: 0.2, 180: 0.2, 240: 0.2},
    "STRATEGY.RS_MIN_PCT": 70.0,
    # 流动性
    "STRATEGY.MIN_PRICE": 3.0,
    "STRATEGY.MIN_AVG_AMOUNT_20": 5e7,
    "STRATEGY.MIN_DAY_AMOUNT_20": 1e7,
    "STRATEGY.YIZI_LOOKBACK": 20,
    # 收缩
    "STRATEGY.ATR_SHORT": 10,
    "STRATEGY.ATR_LONG": 50,
    "STRATEGY.ATR_RATIO_MAX": 0.75,
    "STRATEGY.VOL_SHORT": 5,
    "STRATEGY.VOL_LONG": 50,
    "STRATEGY.VOL_RATIO_MAX": 0.70,
    # VCP
    "STRATEGY.VCP_WINDOW": 150,
    "STRATEGY.BASE_MIN": 20,
    "STRATEGY.BASE_MAX": 120,
    "STRATEGY.ZZ_ATR_MULT": 1.5,
    "STRATEGY.ZZ_MIN": 0.04,
    "STRATEGY.ZZ_MAX": 0.08,
    "STRATEGY.N_CONTRACTIONS_MIN": 2,
    "STRATEGY.N_CONTRACTIONS_MAX": 4,
    "STRATEGY.D1_MIN": 0.10,
    "STRATEGY.D1_MAX": 0.35,
    "STRATEGY.DECAY_MAX": 0.85,
    "STRATEGY.LAST_VS_FIRST_MAX": 0.50,
    "STRATEGY.DLAST_MIN": 0.02,
    "STRATEGY.DLAST_MAX": 0.08,
    "STRATEGY.HIGHER_LOW_TOL": 0.02,
    "STRATEGY.PIVOT_MAX_DIST": 0.06,
    "STRATEGY.PIVOT_MIN_OF_BASE": 0.85,
    "STRATEGY.LAST_CONTRACTION_MIN_BARS": 3,
    # 闸门
    "STRATEGY.REGIME_ENABLED": True,
    "STRATEGY.BREADTH_HALF": 0.40,
    "STRATEGY.BREADTH_STOP": 0.25,
    "STRATEGY.PANIC_LIMDOWN": 0.03,
    "STRATEGY.PANIC_DOWN_SHARE": 0.85,
    "STRATEGY.PANIC_EW_RET": -0.03,
    "STRATEGY.PANIC_HOLD": 5,
    "STRATEGY.TREND_BREAK_BREADTH": 0.30,
    "STRATEGY.VOL_WIN": 20,
    "STRATEGY.VOL_PCTL_WIN": 250,
    "STRATEGY.VOL_PCTL_HALF": 90.0,
    "STRATEGY.SHADOW_LOOKBACK": 120,
    "STRATEGY.FAIL_DAYS": 5,
    "STRATEGY.FAIL_N": 10,
    "STRATEGY.FAIL_MIN": 5,
    "STRATEGY.FAIL_RATE": 0.60,
    "STRATEGY.CONSEC_STOPS": 3,
    "STRATEGY.SHADOW_DD_R": 7.0,
    "STRATEGY.SHADOW_DD_HOLD": 10,
    "STRATEGY.RECOVER_DAYS": 3,
    "STRATEGY.HOLIDAY_RULE": False,
    "STRATEGY.HOLIDAY_GAP_DAYS": 5,
    "STRATEGY.HOLIDAY_PRE_BARS": 2,
    # 资金风控与条件单
    "RISK.RISK_PCT": 0.015,
    "RISK.ONE_LOT_RISK_CAP": 0.025,
    "RISK.MAX_POSITION_PCT": 1.0,
    "RISK.MAX_POSITIONS": 3,
    "RISK.EXCLUDE_UNAFFORDABLE": True,
    "RISK.BUY_SLIPPAGE": 0.01,
    "RISK.ATR_STOP_MULT": 1.5,
    "RISK.MIN_STOP_PCT": 0.04,
    "RISK.MAX_STOP_PCT": 0.08,
    "RISK.TICK_EPS": 0.0005,
    "RISK.LIMIT_PCT": 10,
    "RISK.TOP_N": 10,
    "RISK.COMPACT_N": 20,
    "RISK.PRIORITY_N": 3,
    "RISK.TRIGGER_TICK": 0.01,
    "RISK.BUY_LIMIT_MULT": 1.01,
    # 回测
    "BACKTEST.COMMISSION": 0.00018,
    "BACKTEST.MIN_COMMISSION": 5.0,
    "BACKTEST.FILL_SLIPPAGE": 0.002,
    "BACKTEST.SHADOW_CAPITAL": 20000.0,
    "BACKTEST.LIMIT_QUEUE_PCT": 0.99,
    "BACKTEST.BREAKEVEN_R": 1.5,
    "BACKTEST.TRAIL_MA": 20,
    "BACKTEST.TIGHT_MA": 10,
    "BACKTEST.TIGHTEN_GAIN": 0.20,
    "BACKTEST.IS_RATIO": 0.6,
    "BACKTEST.BOOTSTRAP_N": 2000,
    "BACKTEST.RANDOM_SEEDS": 20,
    "BACKTEST.SENS_PCT": 0.2,
    "BACKTEST.MAX_BT_MEM_MB": 480.0,
    "BACKTEST.FEE_SCHEDULE": {
        "stamp": ((0, 0.001), (20230828, 0.0005)),
        "transfer": ((0, 0.00002), (20220429, 0.00001)),
    },
}

SPEC_RUNTIME_DEFAULTS: dict[str, object] = {
    "TZ": "Asia/Shanghai",
    "CAPITAL": 20000.0,
    "RUN_NOT_BEFORE": "15:30",
    "BS_DATA_READY_AFTER": "17:30",
    "HTTP_TIMEOUT": (5.0, 20.0),
    "RETRIES": 3,
    "BS_TIMEOUT": 30.0,
    "BS_MIN_INTERVAL": 0.05,
    "BS_RELOGIN_EVERY": 200,
    "BS_RETRIES": 3,
}


@pytest.mark.parametrize(("dotted", "expected"), sorted(SPEC_DEFAULTS.items()))
def test_defaults_match_design_spec_table(dotted: str, expected: object) -> None:
    obj_name, field_name = dotted.split(".")
    assert getattr(getattr(config, obj_name), field_name) == expected


@pytest.mark.parametrize(("name", "expected"), sorted(SPEC_RUNTIME_DEFAULTS.items()))
def test_runtime_defaults_match_design_spec_table(name: str, expected: object) -> None:
    assert getattr(config, name) == expected


def test_default_fee_rates() -> None:
    """验收：默认费率为 COMMISSION=0.00018、MIN_COMMISSION=5.0。"""
    assert config.BACKTEST.COMMISSION == 0.00018
    assert config.BACKTEST.MIN_COMMISSION == 5.0
    assert config.BACKTEST.stamp_duty_schedule == ((0, 0.001), (20230828, 0.0005))
    assert config.BACKTEST.transfer_fee_schedule == ((0, 0.00002), (20220429, 0.00001))


# ---------------------------------------------------------------------------
# validate()
# ---------------------------------------------------------------------------


def test_validate_passes_with_defaults() -> None:
    """验收：默认参数下 validate() 不报错。"""
    config.validate()


def test_validate_detects_invalid_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "STRATEGY", {"不是": "StrategyParams"})
    with pytest.raises(config.ConfigError):
        config.validate()


RISK_INVALID: list[tuple[str, str, object]] = [
    ("RISK", "RISK_PCT", 0.03),  # 验收：RISK_PCT=0.03 必须报错
    ("RISK", "RISK_PCT", 0.0250001),
    ("RISK", "RISK_PCT", 0.0),
    ("RISK", "RISK_PCT", -0.01),
    ("RISK", "ONE_LOT_RISK_CAP", 0.0),
    ("RISK", "MAX_POSITION_PCT", 1.5),
    ("RISK", "MAX_POSITIONS", 0),
    ("RISK", "BUY_SLIPPAGE", 0.2),
    ("RISK", "ATR_STOP_MULT", 0.0),
    ("RISK", "MIN_STOP_PCT", 0.08),  # 验收：MIN_STOP_PCT == MAX_STOP_PCT
    ("RISK", "MIN_STOP_PCT", 0.09),  # 验收：MIN_STOP_PCT > MAX_STOP_PCT
    ("RISK", "MIN_STOP_PCT", 0.0),
    ("RISK", "MAX_STOP_PCT", 0.04),
    ("RISK", "TICK_EPS", 0.02),
    ("RISK", "LIMIT_PCT", 0),
    ("RISK", "PRIORITY_N", 11),
    ("RISK", "TRIGGER_TICK", 0.0),
    ("RISK", "BUY_LIMIT_MULT", 1.0),
]

STRATEGY_INVALID: list[tuple[str, str, object]] = [
    ("STRATEGY", "RETENTION_BARS", 0),
    ("STRATEGY", "LIVE_LOAD_BARS", 5000),
    ("STRATEGY", "MAX_FILE_MB", 0.0),
    ("STRATEGY", "MA_FAST", 200),
    ("STRATEGY", "MA_FAST", 180),
    ("STRATEGY", "MA_SLOW_RISING_BARS", 0),
    ("STRATEGY", "LIVE_LOAD_BARS", 210),
    ("STRATEGY", "LOW_52W_MULT", 1.0),
    ("STRATEGY", "HIGH_52W_MULT", 1.0),
    ("STRATEGY", "RS_WEIGHTS", {}),
    ("STRATEGY", "RS_WEIGHTS", {60: 0.5, 0: 0.5}),
    ("STRATEGY", "RS_MIN_PCT", 100.0),
    ("STRATEGY", "MIN_PRICE", 0.0),
    ("STRATEGY", "MIN_AVG_AMOUNT_20", 1e6),
    ("STRATEGY", "ATR_SHORT", 50),
    ("STRATEGY", "ATR_RATIO_MAX", 1.5),
    ("STRATEGY", "VOL_SHORT", 50),
    ("STRATEGY", "VOL_RATIO_MAX", 0.0),
    ("STRATEGY", "BASE_MIN", 120),
    ("STRATEGY", "VCP_WINDOW", 100),
    ("STRATEGY", "ZZ_MIN", 0.09),
    ("STRATEGY", "ZZ_ATR_MULT", 0.0),
    ("STRATEGY", "N_CONTRACTIONS_MIN", 5),
    ("STRATEGY", "D1_MIN", 0.4),
    ("STRATEGY", "DECAY_MAX", 1.1),
    ("STRATEGY", "LAST_VS_FIRST_MAX", 0.0),
    ("STRATEGY", "DLAST_MIN", 0.1),
    ("STRATEGY", "PIVOT_MAX_DIST", 1.0),
    ("STRATEGY", "PIVOT_MIN_OF_BASE", 0.0),
    ("STRATEGY", "LAST_CONTRACTION_MIN_BARS", 0),
    ("STRATEGY", "BREADTH_HALF", 0.2),
    ("STRATEGY", "BREADTH_STOP", 1.0),
    ("STRATEGY", "PANIC_LIMDOWN", 0.0),
    ("STRATEGY", "PANIC_DOWN_SHARE", 1.5),
    ("STRATEGY", "PANIC_EW_RET", 0.03),
    ("STRATEGY", "PANIC_HOLD", 0),
    ("STRATEGY", "TREND_BREAK_BREADTH", 0.0),
    ("STRATEGY", "VOL_WIN", 1),
    ("STRATEGY", "VOL_PCTL_WIN", 10),
    ("STRATEGY", "VOL_PCTL_HALF", 101.0),
    ("STRATEGY", "SHADOW_LOOKBACK", 0),
    ("STRATEGY", "FAIL_MIN", 11),
    ("STRATEGY", "FAIL_RATE", 1.5),
    ("STRATEGY", "CONSEC_STOPS", 0),
    ("STRATEGY", "SHADOW_DD_R", 0.0),
    ("STRATEGY", "RECOVER_DAYS", -1),
    ("STRATEGY", "HOLIDAY_GAP_DAYS", 0),
]

BACKTEST_INVALID: list[tuple[str, str, object]] = [
    ("BACKTEST", "COMMISSION", -0.0001),
    ("BACKTEST", "MIN_COMMISSION", -1.0),
    ("BACKTEST", "FILL_SLIPPAGE", 0.2),
    ("BACKTEST", "SHADOW_CAPITAL", 0.0),
    ("BACKTEST", "LIMIT_QUEUE_PCT", 1.2),
    ("BACKTEST", "BREAKEVEN_R", 0.0),
    ("BACKTEST", "TRAIL_MA", 5),
    ("BACKTEST", "TIGHTEN_GAIN", 1.0),
    ("BACKTEST", "IS_RATIO", 1.0),
    ("BACKTEST", "BOOTSTRAP_N", 0),
    ("BACKTEST", "RANDOM_SEEDS", 0),
    ("BACKTEST", "SENS_PCT", 0.0),
    ("BACKTEST", "MAX_BT_MEM_MB", 0.0),
    # 验收：FEE_SCHEDULE 日期未升序时 validate() 抛出 ConfigError
    (
        "BACKTEST",
        "FEE_SCHEDULE",
        {
            "stamp": ((0, 0.001), (20230828, 0.0005), (20230101, 0.0003)),
            "transfer": ((0, 0.00002), (20220429, 0.00001)),
        },
    ),
    (
        "BACKTEST",
        "FEE_SCHEDULE",
        {
            "stamp": ((0, 0.001), (20230828, 0.0005)),
            "transfer": ((0, 0.00002), (20220429, 0.00001), (20200101, 0.00001)),
        },
    ),
    (
        "BACKTEST",
        "FEE_SCHEDULE",
        {
            "stamp": ((0, 0.001), (0, 0.0005)),
            "transfer": ((0, 0.00002), (20220429, 0.00001)),
        },
    ),
    (
        "BACKTEST",
        "FEE_SCHEDULE",
        {
            "stamp": ((20230828, 0.0005), (0, 0.001)),
            "transfer": ((0, 0.00002), (20220429, 0.00001)),
        },
    ),
    (
        "BACKTEST",
        "FEE_SCHEDULE",
        {
            "stamp": ((0, 0.001), (20230828, 1.5)),
            "transfer": ((0, 0.00002), (20220429, 0.00001)),
        },
    ),
    ("BACKTEST", "FEE_SCHEDULE", {"stamp": ((0, 0.001),)}),
    ("BACKTEST", "FEE_SCHEDULE", {"stamp": ((0, 0.001), (20230828, 0.0005)), "transfer": ()}),
]


@pytest.mark.parametrize(
    ("holder", "field", "value"),
    RISK_INVALID + STRATEGY_INVALID + BACKTEST_INVALID,
)
def test_validate_rejects_invalid_params(
    monkeypatch: pytest.MonkeyPatch, holder: str, field: str, value: object
) -> None:
    """非法参数必须抛出 ConfigError，且信息里指出参数名。"""
    base = getattr(config, holder)
    monkeypatch.setattr(config, holder, dataclasses.replace(base, **{field: value}))
    with pytest.raises(config.ConfigError, match=field):
        config.validate()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CAPITAL", 0.0),
        ("BS_TIMEOUT", 0.0),
        ("BS_MIN_INTERVAL", -0.1),
        ("BS_RELOGIN_EVERY", 0),
        ("BS_RETRIES", -1),
        ("RETRIES", -1),
        ("HTTP_TIMEOUT", (0.0, 20.0)),
        ("HTTP_TIMEOUT", (5.0,)),
        ("RUN_NOT_BEFORE", "25:00"),
        ("RUN_NOT_BEFORE", "9:30"),
        ("BS_DATA_READY_AFTER", "7:30"),
        ("TZ", ""),
    ],
)
def test_validate_rejects_invalid_runtime_settings(
    monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    monkeypatch.setattr(config, name, value)
    with pytest.raises(config.ConfigError, match=name):
        config.validate()


# ---------------------------------------------------------------------------
# 数据类不可变与 Paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("instance", "field_name"),
    [
        (config.STRATEGY, "MA_FAST"),
        (config.RISK, "RISK_PCT"),
        (config.BACKTEST, "COMMISSION"),
        (config.PATHS, "data_dir"),
    ],
)
def test_params_are_frozen(instance: object, field_name: str) -> None:
    """frozen dataclass 禁止原地修改。"""
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(instance, field_name, 0)


def test_paths_default_layout() -> None:
    """PATHS 默认指向项目根目录，文件全部位于 data/ 下。"""
    p = config.PATHS
    assert p.root == Path(config.__file__).resolve().parent
    assert p.data_dir == p.root / "data"
    assert p.daily_file == p.data_dir / "daily.parquet"
    assert p.meta_file == p.data_dir / "meta.parquet"
    assert p.gbase_file == p.data_dir / "g_base.parquet"
    assert p.calendar_file == p.data_dir / "calendar.parquet"
    assert p.state_file == p.data_dir / "state.json"
    assert p.lock_file == p.data_dir / ".lock"
    assert p.log_dir == p.root / "logs"
    assert p.report_dir == p.root / "reports"


def test_paths_under(tmp_path: Path) -> None:
    p = config.Paths.under(tmp_path)
    assert p.root == tmp_path
    assert p.daily_file == tmp_path / "data" / "daily.parquet"
    assert p.lock_file == tmp_path / "data" / ".lock"
    assert p.report_dir == tmp_path / "reports"

    assert config.Paths.under(str(tmp_path)) == p


# ---------------------------------------------------------------------------
# .env 解析与 get_secret
# ---------------------------------------------------------------------------


def test_load_env_file_parses_and_sets_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# 注释行\n"
        "\n"
        'WXPUSHER_APP_TOKEN="AT_quoted_token"\n'
        "export WXPUSHER_UIDS='UID_single_quoted'\n"
        "PLAIN_VALUE=plain  # 行内注释\n"
        'HASH_IN_QUOTES="abc#def"\n'
        "EMPTY_VALUE=\n"
        "NOT_A_PAIR\n",
        encoding="utf-8",
    )
    keys = ("WXPUSHER_APP_TOKEN", "WXPUSHER_UIDS", "PLAIN_VALUE", "HASH_IN_QUOTES", "EMPTY_VALUE")
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    parsed = config.load_env_file(env_file)

    assert parsed["WXPUSHER_APP_TOKEN"] == "AT_quoted_token"
    assert parsed["WXPUSHER_UIDS"] == "UID_single_quoted"
    assert parsed["PLAIN_VALUE"] == "plain"
    assert parsed["HASH_IN_QUOTES"] == "abc#def"
    assert parsed["EMPTY_VALUE"] == ""
    assert "NOT_A_PAIR" not in parsed
    assert os.environ["WXPUSHER_APP_TOKEN"] == "AT_quoted_token"
    assert os.environ["WXPUSHER_UIDS"] == "UID_single_quoted"
    assert os.environ["PLAIN_VALUE"] == "plain"
    assert "EMPTY_VALUE" not in os.environ  # 空值不写入环境变量


def test_load_env_file_does_not_override_existing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", "from_process")
    env_file = tmp_path / ".env"
    env_file.write_text("WXPUSHER_APP_TOKEN=from_file\n", encoding="utf-8")

    config.load_env_file(env_file)
    assert os.environ["WXPUSHER_APP_TOKEN"] == "from_process"

    config.load_env_file(env_file, override=True)
    assert os.environ["WXPUSHER_APP_TOKEN"] == "from_file"


def test_load_env_file_missing_file_is_silent(tmp_path: Path) -> None:
    assert config.load_env_file(tmp_path / "不存在的.env") == {}


def test_load_env_file_unreadable_logs_warning_without_content(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    env_path = tmp_path / ".env"
    env_path.mkdir()  # 目录不能当文件读，触发 OSError
    with caplog.at_level(logging.WARNING, logger="config"):
        assert config.load_env_file(env_path) == {}
    assert any(".env" in record.getMessage() for record in caplog.records)


def test_get_secret_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", "AT_secret_value")
    assert config.get_secret("WXPUSHER_APP_TOKEN") == "AT_secret_value"


def test_get_secret_missing_raises_without_leaking_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """验收：缺少 WXPUSHER_APP_TOKEN 时抛 ConfigError，且信息不含任何密钥内容。"""
    monkeypatch.delenv("WXPUSHER_APP_TOKEN", raising=False)
    monkeypatch.setenv("WXPUSHER_UIDS", "UID_must_not_leak")
    monkeypatch.setenv("WXPUSHER_APP_TOKEN_OTHER", "AT_must_not_leak")

    with pytest.raises(config.ConfigError) as excinfo:
        config.get_secret("WXPUSHER_APP_TOKEN")

    message = str(excinfo.value)
    assert "WXPUSHER_APP_TOKEN" in message
    assert "UID_must_not_leak" not in message
    assert "AT_must_not_leak" not in message


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_get_secret_blank_value_raises(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", value)
    with pytest.raises(config.ConfigError):
        config.get_secret("WXPUSHER_APP_TOKEN")


def test_get_secret_blank_name_raises() -> None:
    with pytest.raises(config.ConfigError):
        config.get_secret("  ")


def test_get_secret_autoloads_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """模拟启动时的 .env 自动加载：只加载一次，之后 get_secret 能读到。"""
    env_file = tmp_path / ".env"
    env_file.write_text("WXPUSHER_APP_TOKEN=AT_from_env_file\n", encoding="utf-8")
    monkeypatch.delenv("WXPUSHER_APP_TOKEN", raising=False)
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    monkeypatch.setattr(config, "_ENV_LOADED", False)

    assert config.get_secret("WXPUSHER_APP_TOKEN") == "AT_from_env_file"
    assert config._ENV_LOADED is True

    # 已经加载过就不会重复读取：改文件内容后仍然返回旧值
    env_file.write_text("WXPUSHER_APP_TOKEN=AT_changed\n", encoding="utf-8")
    assert config.get_secret("WXPUSHER_APP_TOKEN") == "AT_from_env_file"


def test_module_import_loads_env_once() -> None:
    """模块导入时已执行过 .env 加载（_ENV_LOADED 为 True）。"""
    assert config._ENV_LOADED is True
    assert config.ENV_FILE == config.ROOT / ".env"
