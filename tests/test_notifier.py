"""T15 测试：微信推送、报告格式化与 golden 文件。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

import config
import data_manager as dm
import notifier as nf

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "golden"
UPDATE_GOLDEN = os.environ.get("UPDATE_GOLDEN") == "1"
TEST_TOKEN = "AT_test_token_1234567890abcdef"
TEST_UIDS = "UID_test_0001,UID_test_0002"
TZ = ZoneInfo("Asia/Shanghai")


# ---------------------------------------------------------------------------
# §8 数据类的测试替身（T11 / T13 完成后由真实 dataclass 取代）
# ---------------------------------------------------------------------------


@dataclass
class FakePattern:
    pivot: float
    last_low: float
    depths: list[float]
    n_contractions: int
    base_len: int
    delta: float = 0.05
    pivots_idx: list[int] = field(default_factory=list)


@dataclass
class FakePlan:
    trigger: float
    buy_limit: float
    stop: float
    stop_pct: float
    ref_shares: int
    ref_loss: float
    est_roundtrip_fee: float
    fee_pct: float
    one_lot_cost: float
    one_lot_risk: float
    one_lot_risk_pct: float
    limit_up_next: float
    notes: list[str] = field(default_factory=list)


@dataclass
class FakeCandidate:
    code: int
    name: str
    score: float
    rs_pct: float
    pattern: FakePattern
    plan: FakePlan
    metrics: dict


@dataclass
class FakeRegime:
    date: int
    mult: float
    level: str
    reasons: list[str]
    metrics: dict


@dataclass
class FakeScan:
    date: int
    next_date: int
    regime: FakeRegime
    funnel: dict
    candidates: list[FakeCandidate]
    compact_list: list
    rejects: list


class FakeResponse:
    def __init__(self, payload: dict | None = None, status_code: int = 200):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"code": 1000, "msg": "处理成功", "success": True}

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """固定推送密钥与临时目录、去除重试等待、固定时间。"""
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("WXPUSHER_UIDS", TEST_UIDS)
    for name in ("PUSH_CHANNEL", "WECOM_WEBHOOK", "WECOM_KEY", "BARK_KEY", "BARK_SERVER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PATHS", config.Paths.under(tmp_path))
    monkeypatch.setattr(nf, "_sleep", lambda seconds: None)
    monkeypatch.setattr(nf, "_now", lambda: datetime(2025, 7, 8, 16, 31, 5, tzinfo=TZ))
    return tmp_path


# ---------------------------------------------------------------------------
# 场景数据
# ---------------------------------------------------------------------------


def make_candidate(
    code: int,
    name: str,
    score: float,
    rs: float,
    trigger: float,
    buy_limit: float,
    stop: float,
    shares: int,
    notes: list[str] | None = None,
    metrics: dict | None = None,
) -> FakeCandidate:
    stop_pct = round((buy_limit - stop) / buy_limit, 4)
    one_lot_cost = round(buy_limit * 100, 2)
    one_lot_risk = round(one_lot_cost * stop_pct + 10.0, 2)
    plan = FakePlan(
        trigger=trigger,
        buy_limit=buy_limit,
        stop=stop,
        stop_pct=stop_pct,
        ref_shares=shares,
        ref_loss=round(shares * (buy_limit - stop) + 12.5, 2) if shares else 0.0,
        est_roundtrip_fee=12.5,
        fee_pct=round(12.5 / (buy_limit * shares), 5) if shares else 0.0025,
        one_lot_cost=one_lot_cost,
        one_lot_risk=one_lot_risk,
        one_lot_risk_pct=round(one_lot_risk / config.CAPITAL, 5),
        limit_up_next=round(trigger * 1.1, 2),
        notes=list(notes or []),
    )
    pattern = FakePattern(
        pivot=trigger - 0.01, last_low=stop - 0.01, depths=[0.241, 0.113, 0.052], n_contractions=3, base_len=68
    )
    default_metrics = {
        "atr_ratio": 0.62,
        "vol_ratio": 0.55,
        "ma200_slope": 0.021,
        "ma50_slope": 0.034,
        "pivot_dist": -0.023,
    }
    return FakeCandidate(
        code=code,
        name=name,
        score=score,
        rs_pct=rs,
        pattern=pattern,
        plan=plan,
        metrics={**default_metrics, **(metrics or {})},
    )


def make_report(**overrides) -> dm.UpdateReport:
    base = dm.UpdateReport(
        date=20250708,
        source="em",
        rows_added=3312,
        n_stocks=3312,
        ex_events=[(600000 + i, 2.0) for i in range(12)],
        resumed=[],
        repaired=[],
        warnings=[],
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _scan(date=20250708, next_date=20250709, regime=None, funnel=None, candidates=None, compact=None, rejects=None):
    if regime is None:
        regime = FakeRegime(date=date, mult=1.0, level="正常", reasons=[], metrics={"breadth": 0.4612})
    return FakeScan(
        date=date,
        next_date=next_date,
        regime=regime,
        funnel=funnel or {},
        candidates=list(candidates or []),
        compact_list=list(compact or []),
        rejects=list(rejects or []),
    )


def scenario_normal() -> tuple[dm.UpdateReport, FakeScan]:
    funnel = {"eligible": 2960, "trend": 210, "prefilter": 34, "vcp": 3, "order": 3}
    regime = FakeRegime(date=20250708, mult=1.0, level="正常", reasons=[], metrics={"breadth": 0.4612})
    cands = [
        make_candidate(600519, "贵州茅台", 0.81, 92.3, 12.35, 12.47, 11.80, 400),
        make_candidate(
            601398,
            "工商银行",
            0.74,
            88.0,
            6.21,
            6.27,
            5.95,
            300,
            notes=["⚠ 未能确认明日是否除权，请在 App 中核对"],
        ),
        make_candidate(2, "万科A", 0.61, 71.4, 9.15, 9.24, 8.72, 200),
    ]
    compact = [
        (603288, "海天味业", 85.20, 79.10),
        {"code": 600036, "name": "招商银行", "trigger": 42.30, "stop": 39.80},
        make_candidate(601318, "中国平安", 0.55, 70.2, 51.20, 51.71, 48.90, 100),
    ]
    return make_report(), _scan(regime=regime, funnel=funnel, candidates=cands, compact=compact)


def scenario_half() -> tuple[dm.UpdateReport, FakeScan]:
    funnel = {"eligible": 2900, "trend": 180, "prefilter": 25, "vcp": 2, "order": 2}
    regime = FakeRegime(
        date=20250708,
        mult=0.5,
        level="减半",
        reasons=["宽度偏弱：B=38.2%（07-07）", "波动放大：vol_pctl=93（07-08）"],
        metrics={"breadth": 0.382},
    )
    cands = [
        make_candidate(600519, "贵州茅台", 0.81, 92.3, 12.35, 12.47, 11.80, 200),
        # 股价 65 元、止损 8%：1 手风险超上限 → 参考股数为 0，但候选股仍然输出
        make_candidate(600036, "招商银行", 0.66, 76.5, 65.00, 65.65, 60.40, 0),
    ]
    return make_report(source="bs"), _scan(regime=regime, funnel=funnel, candidates=cands)


def scenario_pause() -> tuple[dm.UpdateReport, FakeScan]:
    funnel = {"eligible": 3010, "trend": 240, "prefilter": 40, "vcp": 1, "order": 1}
    regime = FakeRegime(
        date=20250708,
        mult=0.0,
        level="暂停",
        reasons=["恐慌：跌停占比 4.1%（07-07）", "趋势破坏：B=27.3%（07-08）"],
        metrics={"breadth": 0.273},
    )
    cands = [make_candidate(600519, "贵州茅台", 0.81, 92.3, 12.35, 12.47, 11.80, 0)]
    return make_report(), _scan(regime=regime, funnel=funnel, candidates=cands)


def scenario_empty() -> tuple[dm.UpdateReport, FakeScan]:
    funnel = {"eligible": 2950, "trend": 205, "prefilter": 30, "vcp": 0, "order": 0}
    regime = FakeRegime(date=20250708, mult=1.0, level="正常", reasons=[], metrics={"breadth": 0.452})
    rejects = [
        (600519, "贵州茅台", "收缩次数不足（1 次）"),
        {"code": 601398, "name": "工商银行", "reason": "最后一次回撤 12.0% 超出上限"},
        ("600036", "招商银行", "已突破枢轴"),
        ("601318", "中国平安", "窗口内有 NaN"),
    ]
    return make_report(n_stocks=3290), _scan(regime=regime, funnel=funnel, rejects=rejects)


# ---------------------------------------------------------------------------
# golden 文件测试（6 种情况）
# ---------------------------------------------------------------------------


def assert_golden(name: str, actual: str) -> None:
    """与 fixtures/golden/<name> 逐字比较；设置 UPDATE_GOLDEN=1 时重写 golden 文件。"""
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    path = GOLDEN_DIR / name
    if UPDATE_GOLDEN or not path.exists():
        path.write_text(actual, encoding="utf-8", newline="\n")
    expected = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert actual.replace("\r\n", "\n") == expected, f"golden 不一致：{name}"


@pytest.mark.parametrize(
    "name,scenario",
    [
        ("daily_normal.md", scenario_normal),
        ("daily_half.md", scenario_half),
        ("daily_pause.md", scenario_pause),
        ("daily_empty.md", scenario_empty),
    ],
)
def test_golden_daily_reports(name, scenario):
    rep, res = scenario()
    summary, md = nf.format_daily(rep, res)
    assert len(summary) <= 20
    assert_golden(name, md)


def test_golden_correction():
    rep, res = scenario_normal()
    summary, md = nf.format_correction(rep, res, "每日抽检发现数据不一致：600519 收盘价与 BaoStock 相差 2 分")
    assert len(summary) <= 20
    assert_golden("correction.md", md)


def test_golden_alert():
    summary, md = nf.format_alert("update", ValueError("数据文件缺失：daily.parquet"))
    assert len(summary) <= 20
    assert_golden("alert.md", md)


# ---------------------------------------------------------------------------
# 报告内容要求（§5、T15 验收）
# ---------------------------------------------------------------------------


def test_send_markdown_success_payload(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(nf.requests, "post", fake_post)
    assert nf.send_markdown("测试摘要", "## 标题\n\n正文") is True
    assert len(calls) == 1
    payload = calls[0]["json"]
    assert calls[0]["url"] == nf.WXPUSHER_URL
    assert calls[0]["timeout"] == 10.0
    assert payload["appToken"] == TEST_TOKEN
    assert payload["uids"] == ["UID_test_0001", "UID_test_0002"]
    assert payload["contentType"] == 3
    assert payload["verifyPayType"] == 0
    assert payload["summary"] == "测试摘要"
    assert payload["content"].startswith("## 标题")


def test_send_markdown_retries_then_unsent(monkeypatch, caplog):
    attempts = []

    def fake_post(url, json=None, timeout=None):
        attempts.append(1)
        raise requests.Timeout("timed out")

    monkeypatch.setattr(nf.requests, "post", fake_post)
    with caplog.at_level("INFO", logger="notifier"):
        ok = nf.send_markdown("测试摘要", "## 内容")

    assert ok is False
    assert len(attempts) == 4  # 1 次 + 重试 3 次
    unsent_dir = config.PATHS.log_dir / "unsent"
    files = sorted(unsent_dir.glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "## 内容" in text
    assert TEST_TOKEN not in caplog.text  # 日志里不出现完整 token
    assert TEST_TOKEN[:4] in caplog.text
    assert any(rec.levelname == "ERROR" for rec in caplog.records)


def test_send_markdown_retry_then_success(monkeypatch):
    state = {"calls": 0}

    def fake_post(url, json=None, timeout=None):
        state["calls"] += 1
        if state["calls"] < 3:
            raise requests.ConnectionError("boom")
        return FakeResponse()

    monkeypatch.setattr(nf.requests, "post", fake_post)
    assert nf.send_markdown("摘要", "内容") is True
    assert state["calls"] == 3


def test_send_markdown_non_1000_code_fails(monkeypatch):
    monkeypatch.setattr(nf.requests, "post", lambda *a, **k: FakeResponse({"code": 1001, "msg": "token 错误"}))
    assert nf.send_markdown("摘要", "内容") is False


def test_send_markdown_http_error_or_bad_json(monkeypatch):
    monkeypatch.setattr(nf.requests, "post", lambda *a, **k: FakeResponse({"code": 1000}, status_code=500))
    assert nf.send_markdown("摘要", "内容") is False

    class BadJson(FakeResponse):
        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(nf.requests, "post", lambda *a, **k: BadJson())
    assert nf.send_markdown("摘要", "内容") is False


def test_send_markdown_missing_config_returns_false(monkeypatch):
    def _missing(name):
        raise config.ConfigError(f"缺少环境变量 {name}")

    monkeypatch.setattr(nf.config, "get_secret", _missing)
    assert nf.send_markdown("摘要", "内容") is False
    assert list((config.PATHS.log_dir / "unsent").glob("*.md"))


def test_send_markdown_wecom_payload(monkeypatch):
    """PUSH_CHANNEL=wecom + WECOM_WEBHOOK → POST webhook，msgtype=markdown。"""
    monkeypatch.setenv("PUSH_CHANNEL", "wecom")
    monkeypatch.setenv("WECOM_WEBHOOK", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key-123")
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse({"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(nf.requests, "post", fake_post)
    md = "## 短线轮动 · 2026-12-29\n\n- **002135 东南网架** · 4,700 股 · 限价 **3.60**"
    assert nf.send_markdown("轮动 12-29 卖0买2", md) is True
    assert len(calls) == 1
    assert calls[0]["url"].startswith("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=")
    assert calls[0]["json"]["msgtype"] == "markdown"
    assert "002135 东南网架" in calls[0]["json"]["markdown"]["content"]


def test_wecom_key_only_builds_webhook(monkeypatch):
    """WECOM_KEY 只写 key 也能拼出完整 Webhook 地址。"""
    monkeypatch.setenv("WECOM_KEY", "abc-123")
    channel, cfg = nf._load_channel()
    assert channel == "wecom"
    assert cfg["url"] == nf.WECOM_WEBHOOK_BASE + "abc-123" and cfg["secret"] == "abc-123"


def test_wecom_errcode_failure(monkeypatch):
    """企业微信返回 errcode != 0（如 key 无效）→ 失败并写 logs/unsent/。"""
    monkeypatch.setenv("PUSH_CHANNEL", "wecom")
    monkeypatch.setenv("WECOM_KEY", "bad")
    monkeypatch.setattr(
        nf.requests, "post", lambda *a, **k: FakeResponse({"errcode": 93000, "errmsg": "invalid webhook url"})
    )
    assert nf.send_markdown("摘要", "内容") is False
    assert list((config.PATHS.log_dir / "unsent").glob("*.md"))


def test_wecom_truncates_to_4096_bytes(monkeypatch):
    """内容超过 4096 字节时按字节截断（不切坏多字节字符）。"""
    monkeypatch.setenv("PUSH_CHANNEL", "wecom")
    monkeypatch.setenv("WECOM_KEY", "k")
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        return FakeResponse({"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(nf.requests, "post", fake_post)
    assert nf.send_markdown("摘要", "中文" * 2000) is True
    content = calls[0]["markdown"]["content"]
    assert len(content.encode("utf-8")) <= nf.WECOM_MAX_BYTES
    assert content.endswith("…")


def test_wxpusher_uid_not_subscribed_is_failure(monkeypatch):
    """整体 code=1000 但 data 里某个 UID 未订阅（1001）→ 视为失败（不误报成功）。"""
    body = {
        "code": 1000,
        "msg": "处理成功",
        "data": [{"uid": "UID_x", "code": 1001, "status": "用户UID=[UID_x]未订阅应用"}],
        "success": True,
    }
    monkeypatch.setattr(nf.requests, "post", lambda *a, **k: FakeResponse(body))
    assert nf.send_markdown("摘要", "内容") is False


def test_send_markdown_bark_channel_payload(monkeypatch):
    """PUSH_CHANNEL=bark + BARK_KEY → POST {server}/push，markdown 转纯文本。"""
    monkeypatch.setenv("PUSH_CHANNEL", "bark")
    monkeypatch.setenv("BARK_KEY", "testkey123456")
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse({"code": 200, "message": "success", "timestamp": 1700000000})

    monkeypatch.setattr(nf.requests, "post", fake_post)
    md = "## 短线轮动 · 2026-12-29\n\n### 明日买入\n\n- **002135 东南网架** · 4,700 股 · 限价 **3.60**"
    assert nf.send_markdown("轮动 12-29 卖0买2", md) is True
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.day.app/push"
    payload = calls[0]["json"]
    assert payload["device_key"] == "testkey123456"
    assert payload["group"] == "VCP"
    assert payload["title"].startswith("轮动 12-29")
    assert "##" not in payload["body"] and "**" not in payload["body"]
    assert "002135 东南网架 · 4,700 股 · 限价 3.60" in payload["body"]


def test_bark_key_accepts_full_url_and_custom_server(monkeypatch):
    """BARK_KEY 可以直接写 Bark App 里的完整推送地址（含自定义服务器）。"""
    monkeypatch.setenv("BARK_KEY", "https://bark.example.com/abc123XYZ/")
    channel, cfg = nf._load_channel()
    assert channel == "bark"
    assert cfg["server"] == "https://bark.example.com" and cfg["key"] == "abc123XYZ"


def test_bark_failure_code_is_failure(monkeypatch):
    """Bark 返回 code != 200（如 key 无效）→ 失败，写 logs/unsent/。"""
    monkeypatch.setenv("PUSH_CHANNEL", "bark")
    monkeypatch.setenv("BARK_KEY", "badkey")
    monkeypatch.setattr(
        nf.requests, "post", lambda *a, **k: FakeResponse({"code": 400, "message": "failed to get device token"})
    )
    assert nf.send_markdown("摘要", "内容") is False
    assert list((config.PATHS.log_dir / "unsent").glob("*.md"))


def test_send_alert_never_raises(monkeypatch):
    def _network_down(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(nf.requests, "post", _network_down)
    nf.send_alert("update", RuntimeError("数据库错误"))  # 不抛出

    def _boom(stage, exc):
        raise ValueError("格式化挂了")

    monkeypatch.setattr(nf, "format_alert", _boom)
    nf.send_alert("scan", RuntimeError("扫描失败"))  # 不抛出


def test_format_alert_redacts_token_and_truncates_traceback():
    def _inner():
        raise RuntimeError(f"带上了 token {TEST_TOKEN} 的异常")

    try:
        _inner()
    except RuntimeError as exc:
        summary, md = nf.format_alert("scan", exc)

    assert len(summary) <= 20
    assert TEST_TOKEN not in md
    assert TEST_TOKEN[:4] + "***" in md
    assert "今日未生成信号，请勿依据旧数据下单" in md
    code_block = md.split("```")[1].strip().splitlines()
    assert len(code_block) <= 15
    assert "Traceback" in code_block[0]


def test_daily_report_contains_required_lines():
    rep, res = scenario_half()
    _, md = nf.format_daily(rep, res)
    # 0 股时显示 1 手止损亏损（含费）的金额和比例
    assert "- 参考 0 股（1 手止损亏损约" in md
    assert "占本金" in md and "含费" in md
    assert "- 参考 200 股（按 1.5% 风险，含费） · 止损亏损约" in md
    assert "往返费用约 13 元（" in md
    assert "成交当天收盘低于止损价时，次日开盘直接卖出" in md
    # 减半：标题前缀与生效规则
    assert md.startswith("## ⚠ 减半 VCP 收盘扫描 2025-07-08（适用于 07-09）")
    assert "生效规则：宽度偏弱：B=38.2%（07-07）；波动放大：vol_pctl=93（07-08）" in md
    assert "数据源 BaoStock 补跑" in md


def test_compact_list_limited_to_20_rows():
    rep, res = scenario_normal()
    res.compact_list = [(603000 + i, f"股票{i}", 10.0 + i, 9.0 + i) for i in range(30)]
    _, md = nf.format_daily(rep, res)
    bullets = [line for line in md.splitlines() if line.startswith("- 603")]
    assert len(bullets) == 20


def test_content_over_30000_chars_truncates_compact_list():
    rep, res = scenario_normal()
    res.compact_list = [(603000 + i, "长" * 3000, 10.0, 9.0) for i in range(20)]
    _, md = nf.format_daily(rep, res)
    assert len(md) <= nf.MAX_CONTENT_CHARS
    assert "（简表已截断）" in md
    assert "成交当天收盘低于止损价时，次日开盘直接卖出" in md  # 末尾纪律保留


def test_empty_day_shows_top3_rejects():
    rep, res = scenario_empty()
    _, md = nf.format_daily(rep, res)
    assert md.startswith("## 空仓观望 · 2025-07-08")
    assert "- 600519 贵州茅台：收缩次数不足（1 次）" in md
    assert "- 601398 工商银行：最后一次回撤 12.0% 超出上限" in md
    assert "- 600036 招商银行：已突破枢轴" in md
    assert "中国平安" not in md  # 只列前 3 名


def test_send_daily_correction_report(monkeypatch):
    posts = []

    def fake_post(url, json=None, timeout=None):
        posts.append(json["content"])
        return FakeResponse()

    monkeypatch.setattr(nf.requests, "post", fake_post)
    rep, res = scenario_normal()
    assert nf.send_daily(rep, res) is True
    assert nf.send_correction(rep, res, "抽检修正 2 行") is True
    assert posts[1].startswith("## 更正 · 2025-07-08")
    assert "抽检修正 2 行" in posts[1]
    assert "VCP 收盘扫描" in posts[0]
    assert nf.send_report("对账周报", "修正数：0") is True
    assert posts[2].startswith("## 对账周报")
    assert nf.send_report("回测摘要", "## 已有标题") is True
    assert posts[3].startswith("## 已有标题")


# ---------------------------------------------------------------------------
# 轮动日报模板（2026-12-30：买入写仓位、账户段换成「本年度已实现盈亏」）
# ---------------------------------------------------------------------------


def _rotation_rot(*, realized=None, realized_base=None, sells=(), buys=(), date=20261229, equity=100000.0):
    from types import SimpleNamespace

    return SimpleNamespace(
        names={2135: "东南网架", 603567: "珍宝岛"},
        ex_notes={},
        industries={2135: "C33金属制品业"},
        orders=SimpleNamespace(sells=tuple(sells), buys=tuple(buys)),
        fills=(),
        holdings=(),
        book=SimpleNamespace(
            cash=100000.0,
            realized=dict(realized or {}),
            realized_base=dict(realized_base if realized_base is not None else {2026: 100000.0}),
        ),
        equity=float(equity),
        date=int(date),
        next_date=int(date) + 1,
        warnings=(),
    )


def test_rotation_template_uses_position_size_and_year_realized_pnl():
    """标题只留日期、无观察提示；买入行写「仓位约 x%」；账户段换成「本年度已实现盈亏」百分比。"""
    from types import SimpleNamespace

    rot = _rotation_rot(
        realized={2026: 1234.5},
        buys=(SimpleNamespace(code=2135, shares=4700, limit=3.60, pct=0.999),),
    )
    rep = dm.UpdateReport(date=20261229, source="tx", rows_added=20, n_stocks=3184)
    res = SimpleNamespace(date=20261229, rotation=rot, holdings=(), next_date=20261230)
    _summary, md = nf.format_daily(rep, res)
    assert md.startswith("## 短线轮动 · 2026-12-29\n")
    assert "适用于" not in md and "观察：" not in md
    assert "仓位约 16.9%" in md  # 4700 × 3.60 / 100,000
    buy_block = md.split("### 明日买入")[1].split("### 持仓")[0]
    assert "股" not in buy_block
    assert "### 账户" not in md and "现金" not in md
    assert "- 本年度已实现盈亏：+1.2%" in md  # 1234.5 / 100,000 = 1.2%


def test_rotation_sell_line_keeps_shares():
    """卖出行仍写股数（卖出全部持仓）。"""
    from types import SimpleNamespace

    rot = _rotation_rot(sells=(SimpleNamespace(code=2135, shares=4700, limit=3.42, reason="持有满 3 天且跌出前 2%", retry=False),))
    lines = nf._rotation_order_lines(rot)
    assert any("4,700 股" in line and "限价 **3.42**" in line for line in lines)


def test_year_realized_text_signs():
    """本年度已实现盈亏是百分比：正数带 +、负数带 -、0 显示 0.0%；没有基数时按 ROTATION.CAPITAL。"""
    from types import SimpleNamespace

    def rot_with(value, base=100000.0):
        realized = {2026: value} if value is not None else {}
        realized_base = {2026: base} if base is not None else {}
        return SimpleNamespace(book=SimpleNamespace(realized=realized, realized_base=realized_base), date=20261229)

    assert nf._year_realized_text(rot_with(0.0)) == "0.0%"
    assert nf._year_realized_text(rot_with(1234.6)) == "+1.2%"
    assert nf._year_realized_text(rot_with(-980.2)) == "-1.0%"
    assert nf._year_realized_text(rot_with(None)) == "0.0%"
    assert nf._year_realized_text(rot_with(5000.0, base=None)) == "+5.0%"


# ---------------------------------------------------------------------------
# live 测试（真实发送到手机，默认跳过：pytest -m live）
# ---------------------------------------------------------------------------


@pytest.mark.live
def test_live_send_markdown(monkeypatch):
    """用真实密钥发送一条自检消息（等价于 T17 的 notify-test）。"""
    real = config.load_env_file(config.ENV_FILE)
    monkeypatch.setattr(nf.config, "get_secret", lambda name: real[name])
    summary = "VCP 推送自检"
    md = "## VCP 推送通道自检\n\n- 来源：T15 notifier.send_markdown\n- 结论：markdown 渲染正常\n\n> 这是一条自动测试消息。"
    assert nf.send_markdown(summary, md) is True
