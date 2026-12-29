"""X11 测试：只启用 VCP 时推送沿用原有版式 + 周报策略体检（STRATEGIES §2.6 / §6.4）。

2026-12-29：S2–S10 研究策略已移除，分节推送（多策略）相关用例随之删除。
"""

from __future__ import annotations

import dataclasses

import config
import data_manager as dm
import notifier as nt
import vcp_engine as ve
from tests.helpers import staggered_vcp_panel

SP_OFF = dataclasses.replace(config.STRATEGY, REGIME_ENABLED=False)
RP = config.RISK
CAP = 20000.0


def _rep(res):
    return dm.UpdateReport(date=res.date, source="em", rows_added=20, n_stocks=20)


def test_vcp_single_without_observation_keeps_legacy_layout():
    """只启用 VCP 且验证状态为「通过」→ 沿用原有版式（既有 golden 文件依赖这一点）。"""
    panel, names = staggered_vcp_panel(n_vcp=1, n_dummy=3, tail=60)
    t = int(panel.dates.size - 1 - 60)
    res = ve.scan(panel, t, SP_OFF, RP, CAP, names, statuses={"vcp": "通过"})
    _summary, md = nt.format_daily(_rep(res), res)
    assert "## VCP 收盘扫描" in md
    assert "### 箱体" not in md and "策略收盘扫描" not in md


def test_weekly_strategy_health_report():
    """周报里的策略体检（§6.4）：表格包含前向 / 近 60 日影子交易统计与提示。"""
    rows = [
        {
            "name": "vcp", "label": "VCP 形态", "status": "通过", "forward_n": 25,
            "forward_expectancy_r": 0.12, "forward_max_consec_losses": 2,
            "recent60_n": 10, "recent60_expectancy_r": -0.31, "warning": "建议停用",
        },
    ]
    md = nt.format_strategy_health(rows, date=20250104)
    assert "## 策略体检 2025-01-04" in md
    assert "VCP 形态（vcp） | ✅ 通过 | 25 | +0.12 | 2 | 10 | -0.31 | 建议停用" in md
    assert nt.format_strategy_health([], date=20250104).endswith("没有已注册策略")
