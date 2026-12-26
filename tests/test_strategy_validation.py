"""X10 测试：多策略回测与策略验证（STRATEGIES §6、§9 X10）。

- ``decide_status`` 的每一条判定（通过 / 观察 / 未通过）；
- ``SPLIT.json`` 写入后不会被覆盖；``STATUS.json`` 与验证报告；
- 版本计数（§6.3）；
- 多策略组合时持仓名额与资金共用、分策略统计。
"""

from __future__ import annotations

import json

import numpy as np
import pytest

import config
import main as app
import strategies
import vcp_engine as ve
from strategies import validation as sv
from tests import strategy_fixtures as F
from tests.helpers import staggered_vcp_panel

SP = config.STRATEGY
RP = config.RISK
BP = config.BACKTEST
CAP = 20000.0


def _metrics(**overrides) -> dict:
    base = {
        "is_expectancy": 0.20,
        "max_drawdown": 0.10,
        "sensitivity_flag": False,
        "oos_n": 30,
        "oos_expectancy": 0.25,
        "oos_expectancy_fee2": 0.05,
        "oos_pf": 1.4,
        "random_pct": 95.0,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 状态判定（§6.2）
# ---------------------------------------------------------------------------


def test_decide_status_all_criteria_met_is_pass():
    assert sv.decide_status(_metrics()) == sv.STATUS_PASS


def test_decide_status_few_oos_trades_is_watch():
    """样本内满足但样本外笔数不足 → 观察。"""
    assert sv.decide_status(_metrics(oos_n=5)) == sv.STATUS_WATCH


def test_decide_status_near_thresholds_is_watch():
    """有一项接近标准（随机对照 60–80 分位、Profit Factor 1.0–1.15）→ 观察。"""
    assert sv.decide_status(_metrics(oos_pf=1.10)) == sv.STATUS_WATCH
    assert sv.decide_status(_metrics(random_pct=70.0)) == sv.STATUS_WATCH


@pytest.mark.parametrize(
    "case",
    [
        {"is_expectancy": -0.05},  # 样本内期望 R ≤ 0
        {"max_drawdown": 0.30},  # 组合最大回撤 > 25%
        {"sensitivity_flag": True},  # 参数敏感性标记「可能过拟合」
        {"oos_expectancy": 0.05},  # 样本外期望 R < +0.10
        {"oos_expectancy_fee2": -0.01},  # 费用翻倍后期望 R < 0
        {"oos_pf": 0.90},  # Profit Factor 明显低于 1.15
        {"random_pct": 40.0},  # 随机对照不达标
    ],
)
def test_decide_status_failures_are_failed(case):
    assert sv.decide_status(_metrics(**case)) == sv.STATUS_FAIL


def test_version_count_increments_on_param_change():
    """§6.3：参数与上次不同 → 已测试版本数加 1；第一次验证算第 1 个版本。"""
    assert sv.version_count(None, {"A": 1}) == 1
    prev = {"versions_tested": 2, "params": {"A": 1}}
    assert sv.version_count(prev, {"A": 1}) == 2
    assert sv.version_count(prev, {"A": 2}) == 3


# ---------------------------------------------------------------------------
# SPLIT.json
# ---------------------------------------------------------------------------


def test_split_date_is_60_percent_point():
    panel, _ = staggered_vcp_panel(n_vcp=1, n_dummy=1)
    dates = np.asarray(panel.dates)
    split = sv.split_date(panel, int(dates[0]), int(dates[-1]) + 1)
    i0, i1 = 0, int(dates.size)
    expected_idx = i0 + int(round((i1 - i0) * float(BP.IS_RATIO)))
    assert split == int(dates[expected_idx])


def test_ensure_split_never_overwritten(tmp_path):
    """第一次写入 ``SPLIT.json`` 后，以后再调用都不会被覆盖（§6.1）。"""
    first = sv.ensure_split(20240101, tmp_path, today=20240101)
    second = sv.ensure_split(20991231, tmp_path, today=20250101)
    assert first["oos_start"] == 20240101
    assert second["oos_start"] == 20240101
    payload = json.loads((tmp_path / "SPLIT.json").read_text(encoding="utf-8"))
    assert payload["oos_start"] == 20240101 and payload["created_at"] == 20240101


def test_save_status_writes_valid_json_when_metrics_contain_nan(tmp_path):
    """``STATUS.json`` 必须是合法 JSON：NaN / inf 写成 ``null``，不再出现裸 ``NaN``。"""
    status = {
        "fb_relay": {
            "status": "未通过",
            "validated_at": 20261226,
            "metrics": {"random_pct": float("nan"), "oos_expectancy": float("-inf"), "oos_n": 3},
        }
    }
    path = sv.save_status(status, tmp_path)
    text = path.read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text
    payload = json.loads(text)  # 严格 JSON 解析
    assert payload["fb_relay"]["metrics"]["random_pct"] is None
    assert payload["fb_relay"]["metrics"]["oos_n"] == 3
    assert sv.load_status(tmp_path)["fb_relay"]["status"] == "未通过"


# ---------------------------------------------------------------------------
# 验证流程（小面板 + 临时目录）
# ---------------------------------------------------------------------------


def test_validate_strategy_writes_reports_and_status(tmp_path):
    """``validate_strategy`` 写出验证报告、更新 ``STATUS.json``，状态与判定标准一致。"""
    panel, _names = F.PANELS["breakout20"][0]("positive")
    dates = np.asarray(panel.dates)
    result = sv.validate_strategy(
        "breakout20", panel, int(dates[0]), int(dates[-1]) + 1, CAP, out_dir=tmp_path, today=20250101
    )
    assert result["status"] in (sv.STATUS_PASS, sv.STATUS_WATCH, sv.STATUS_FAIL)
    assert result["metrics"]["oos_n"] == result["oos_stats"]["n_trades"]
    report = (tmp_path / "breakout20_validation.md").read_text(encoding="utf-8")
    assert "策略验证" in report and "判定指标" in report
    assert (tmp_path / "SPLIT.json").exists()
    status = sv.load_status(tmp_path)
    assert status["breakout20"]["status"] == result["status"]
    assert status["breakout20"]["versions_tested"] == 1
    assert status["breakout20"]["params"].keys() == set(strategies.allowed_params("breakout20"))
    # 再验证一次（参数没变）→ 版本数不变
    again = sv.validate_strategy(
        "breakout20", panel, int(dates[0]), int(dates[-1]) + 1, CAP, out_dir=tmp_path, today=20250102
    )
    assert again["versions_tested"] == 1


def test_validate_all_writes_compare_table(tmp_path):
    """``validate_all`` 给每个策略写报告与状态，并生成 ``COMPARE.md``。"""
    panel, _names = F.PANELS["breakout20"][0]("positive")
    dates = np.asarray(panel.dates)
    results = sv.validate_all(
        panel, int(dates[0]), int(dates[-1]) + 1, CAP, names=["breakout20", "box_breakout"], out_dir=tmp_path,
        today=20250101,
    )
    assert set(results) == {"breakout20", "box_breakout"}
    status = sv.load_status(tmp_path)
    assert set(status) == {"breakout20", "box_breakout"}
    compare = (tmp_path / "COMPARE.md").read_text(encoding="utf-8")
    assert "breakout20" in compare and "box_breakout" in compare
    assert "样本外期望 R" in compare


def test_strategy_health_rows(tmp_path):
    """策略体检（§6.4）：每个已注册策略一行，含前向 / 近 60 日影子交易统计。"""
    panel, _names = F.PANELS["breakout20"][0]("positive")
    rows = sv.strategy_health(panel, out_dir=tmp_path, lookback=40)
    assert [row["name"] for row in rows] == list(strategies.STRATEGY_NAMES)
    for row in rows:
        assert row["status"] == "" and row["forward_n"] == 0 and row["warning"] == ""


# ---------------------------------------------------------------------------
# 多策略回测（§2.6）：共用 3 个持仓名额与同一份资金
# ---------------------------------------------------------------------------


class _TwinStrategy:
    """把 VCP 原样复制成一个新名字的策略（用来验证「同时启用多个策略」的组合行为）。"""

    name = "vcp_twin"
    label = "VCP 复制"
    key_params: tuple[str, ...] = ("D1_MAX",)
    regime_exempt: frozenset[str] = frozenset()
    entry_type = "break_above"

    def __init__(self, inner) -> None:
        self._inner = inner
        self.params = inner.params
        self.window = inner.window
        self.warmup = inner.warmup
        self.min_listed = inner.min_listed

    def prefilter(self, f, panel):
        return self._inner.prefilter(f, panel)

    def detect(self, panel, f, j, t):
        return self._inner.detect(panel, f, j, t)

    def plan(self, setup, panel, f, j, t, rp, bp, capital, mult):
        plan = self._inner.plan(setup, panel, f, j, t, rp, bp, capital, mult)
        if isinstance(plan, ve.OrderPlan):
            plan.strategy = self.name
        return plan

    def score(self, setup, f, j, t):
        return float(self._inner.score(setup, f, j, t)) - 0.001  # 分数略低，排在 VCP 之后


def test_multi_strategy_backtest_shares_position_slots():
    """两个策略同一天各有 4 个信号：共用 3 个名额，ACTIVE 顺序靠前的 VCP 优先成交。"""
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4, spacing=0)
    dates = np.asarray(panel.dates)
    vcp = strategies.get_strategy("vcp")
    res = ve.backtest(
        panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False, strategies=[vcp, _TwinStrategy(vcp)]
    )
    assert set(res.signals["strategy"]) == {"vcp", "vcp_twin"}
    assert int((res.signals["strategy"] == "vcp").sum()) == 4
    assert len(res.trades) == RP.MAX_POSITIONS  # 4 个信号 + 3 个名额
    assert set(res.trades["strategy"]) == {"vcp"}  # 先按 ACTIVE_STRATEGIES 顺序 → VCP 先成交
    assert bool((res.equity["n_positions"] <= RP.MAX_POSITIONS).all())
    assert set(res.summary["by_strategy"]) == {"vcp", "vcp_twin"}


def test_multi_strategy_registered_combination_passes_audit():
    """已注册策略的组合（vcp + breakout20）回测通过审计，并给出分策略统计。"""
    panel, _ = staggered_vcp_panel(n_vcp=4, n_dummy=4)
    dates = np.asarray(panel.dates)
    res = ve.backtest(
        panel, int(dates[0]), int(dates[-1]) + 1, SP, RP, BP, CAP, regime_on=False, strategies=["vcp", "breakout20"]
    )
    assert set(res.summary["by_strategy"]) == {"vcp", "breakout20"}
    assert res.summary["by_strategy"]["breakout20"]["n_trades"] == 0
    assert ve.audit_trades(res, panel, SP, RP, BP)["ok"] is True


# ---------------------------------------------------------------------------
# 扫描分节与 CLI（§2.6）
# ---------------------------------------------------------------------------


def test_scan_returns_one_section_per_enabled_strategy():
    """``scan`` 逐个运行已启用的策略，每个策略一节（含验证状态与闸门系数）。"""
    panel, names = F.PANELS["box_breakout"][0]("positive")
    t = int(F.PANELS["box_breakout"][1](panel))
    res = ve.scan(
        panel, t, SP, RP, CAP, names, strategies=["vcp", "box_breakout", "breakout20"],
        statuses={"box_breakout": "观察"},
    )
    assert [sec.name for sec in res.sections] == ["vcp", "box_breakout", "breakout20"]
    box = next(sec for sec in res.sections if sec.name == "box_breakout")
    assert box.status == "观察" and box.entry_type == "break_above"
    assert any(c.code == 600000 for c in box.candidates)
    assert box.regime is not None and 0.0 <= box.regime.mult <= 1.0
    assert res.sections[0].name == "vcp" and res.sections[0].entry_type == "break_above"


def test_cli_parser_has_strategy_commands():
    """CLI（§2.6）：``strategy-list``、``strategy-validate``、``backtest --strategy``。"""
    parser = app.build_parser()
    assert parser.parse_args(["strategy-list"]).command == "strategy-list"
    validate_args = parser.parse_args(["strategy-validate", "all"])
    assert validate_args.command == "strategy-validate" and validate_args.name == "all"
    bt_args = parser.parse_args(
        ["backtest", "--start", "20240101", "--end", "20250101", "--strategy", "vcp,box_breakout"]
    )
    assert app.parse_strategy_arg(bt_args.strategy) == ["vcp", "box_breakout"]
    assert app.parse_strategy_arg("all") == list(strategies.STRATEGY_NAMES)
    assert app.parse_strategy_arg(None) == list(config.ACTIVE_STRATEGIES)
    with pytest.raises(ValueError):
        app.parse_strategy_arg("not_a_strategy")

