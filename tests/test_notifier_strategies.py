"""X11 测试：分节推送、条件单写法、止盈与时间止损显示、观察状态与周报体检（STRATEGIES §2.6、§6.4）。"""

from __future__ import annotations

import dataclasses

import numpy as np

import config
import data_manager as dm
import notifier as nt
import vcp_engine as ve
from tests import strategy_fixtures as F

SP_OFF = dataclasses.replace(config.STRATEGY, REGIME_ENABLED=False)
RP = config.RISK
CAP = 20000.0


def _scan_one(name: str, status: str = ""):
    builder, t_of = F.PANELS[name]
    panel, names = builder("positive")
    t = int(t_of(panel))
    res = ve.scan(panel, t, SP_OFF, RP, CAP, names, strategies=[name], statuses={name: status})
    return res


def _rep(res):
    return dm.UpdateReport(date=res.date, source="em", rows_added=20, n_stocks=20)


def _merge(*scans):
    """把多次扫描的分节合并到一个 ScanResult（模拟同时启用多个策略）。"""
    first = scans[0]
    sections = [sec for scan in scans for sec in scan.sections]
    return dataclasses.replace(first, sections=sections)


def test_sections_render_both_entry_types_with_exit_lines():
    """分节推送：突破买入用「股价 ≥」、回调低吸用「股价 ≤」，并显示止盈与时间止损（§2.6）。"""
    box = _scan_one("box_breakout", "通过")
    zt = _scan_one("zt_pullback", "通过")
    res = _merge(box, zt)
    _summary, md = nt.format_daily(_rep(res), res)

    assert "策略收盘扫描" in md
    assert "### 箱体突破（box_breakout）· 通过 · 闸门 正常" in md
    assert "### 涨停回调低吸（zt_pullback）· 通过 · 闸门 正常" in md
    assert "- 条件：股价 ≥ **11.54** 时，以 **11.65** 限价买入" in md
    assert "- 条件：股价 ≤ **9.59** 时，以 **9.63** 限价买入" in md
    assert "- 止盈：股价 ≥ **11.87** 时限价卖出" in md
    assert "- 最多持有 8 个交易日，第 9 天开盘卖出" in md
    assert "- 参考 " in md  # 通过状态给出参考股数


def test_fb_relay_shows_percent_take_profit_and_limit_up_extension():
    """S2 的止盈按入场价百分比、时间止损带「到期当天收盘涨停则顺延 1 天」。"""
    res = _scan_one("fb_relay", "通过")
    _summary, md = nt.format_daily(_rep(res), res)
    assert "- 止盈：入场价 × (1 + 8%)（成交后设置止盈条件单）" in md
    assert "- 最多持有 2 个交易日，第 3 天开盘卖出（到期当天收盘涨停则顺延 1 天）" in md


def test_observe_section_has_label_and_no_reference_shares():
    """🟡 观察：单独成节、标注「观察，不建议用真钱」，不给参考股数（§6.2）。"""
    res = _scan_one("box_breakout", "观察")
    _summary, md = nt.format_daily(_rep(res), res)
    assert "· 观察 ·" in md
    assert f"- {nt.OBSERVE_NOTE}（不给参考股数）" in md
    assert "- 参考 " not in md and "- 1 手 " not in md
    assert "- 条件：股价 ≥ **11.54** 时，以 **11.65** 限价买入" in md


def test_sections_limit_five_per_section_and_fifteen_total():
    """每节最多 5 只、全部合计最多 15 只（§2.6）。"""
    base = _scan_one("box_breakout", "通过").sections[0]
    template = base.candidates[0]
    many = []
    for idx in range(12):
        cand = dataclasses.replace(template, code=600000 + idx, name=f"股票{idx:02d}")
        many.append(cand)
    sections = [dataclasses.replace(base, name=f"s{i}", label=f"策略{i}", candidates=many) for i in range(4)]
    res = dataclasses.replace(_scan_one("box_breakout", "通过"), sections=sections)
    _summary, md = nt.format_daily(_rep(res), res)
    cards = [
        line for line in md.splitlines()
        if line.startswith("### ") and not line.startswith("### 策略")
    ]
    assert len(cards) == 15  # 3 节 × 5 只，第 4 节没有名额
    assert sum(1 for line in md.splitlines() if line.startswith("### 策略")) == 4


def test_section_shows_tested_version_count():
    """§6.3：推送里显示已测试的版本数（试过的版本越多，通过的可信度越低）。"""
    builder, t_of = F.PANELS["box_breakout"]
    panel, names = builder("positive")
    t = int(t_of(panel))
    res = ve.scan(
        panel, t, SP_OFF, RP, CAP, names, strategies=["box_breakout"],
        statuses={"box_breakout": "通过"}, versions={"box_breakout": 2},
    )
    _summary, md = nt.format_daily(_rep(res), res)
    assert "### 箱体突破（box_breakout）· 通过 · 闸门 正常 · 已测试版本 2" in md


def test_vcp_single_without_observation_keeps_legacy_layout():
    """只启用 VCP 且验证状态为「通过」→ 沿用原有版式（既有 golden 文件依赖这一点）。"""
    from tests.helpers import staggered_vcp_panel

    panel, names = staggered_vcp_panel(n_vcp=1, n_dummy=3, tail=60)
    t = int(panel.dates.size - 1 - 60)
    res = ve.scan(panel, t, SP_OFF, RP, CAP, names, statuses={"vcp": "通过"})
    _summary, md = nt.format_daily(_rep(res), res)
    assert "## VCP 收盘扫描" in md
    assert "### 箱体" not in md and "策略收盘扫描" not in md


# ---------------------------------------------------------------------------
# §6.2：未通过 / 未验证的策略不推送（只计算影子交易）
# ---------------------------------------------------------------------------


def test_failed_section_is_not_pushed_at_all():
    """只有「未通过」的策略时不推送候选股：报告里只给出状态说明。"""
    res = _scan_one("box_breakout", "未通过")
    summary, md = nt.format_daily(_rep(res), res)
    assert "## 空仓观望" in md
    assert "### 没有可推送的策略" in md
    assert "箱体突破（box_breakout）· ❌ 未通过" in md
    assert "策略收盘扫描" not in md
    assert "- 条件：" not in md and "- 参考 " not in md and "参考股数" not in summary


def test_unvalidated_section_is_not_pushed():
    """没有验证记录（未验证）也不推送。"""
    res = _scan_one("box_breakout", "")
    _summary, md = nt.format_daily(_rep(res), res)
    assert "### 没有可推送的策略" in md
    assert "箱体突破（box_breakout）· 未验证" in md
    assert "- 条件：" not in md


def test_mixed_sections_push_only_validated_and_note_the_skipped():
    """混合情况：通过的正常推送（带参考股数），未通过的不出现候选、只在末尾列一行。"""
    ok = _scan_one("box_breakout", "通过")
    bad = _scan_one("zt_pullback", "未通过")
    res = _merge(ok, bad)
    _summary, md = nt.format_daily(_rep(res), res)
    assert "### 箱体突破（box_breakout）· 通过 · 闸门 正常" in md
    assert "- 参考 " in md  # 通过状态给出参考股数
    assert "### 涨停回调低吸（zt_pullback）· 未通过" not in md  # 未通过策略不单独成节
    assert "### 已跳过（未通过验证，不推送）" in md
    assert "涨停回调低吸（zt_pullback）· ❌ 未通过" in md
    assert md.count("- 条件：") == 1  # 只有通过的那个策略给了条件单


def test_weekly_strategy_health_report():
    """周报里的策略体检（§6.4）：表格包含前向 / 近 60 日影子交易统计与提示。"""
    rows = [
        {
            "name": "vcp", "label": "VCP 形态", "status": "通过", "forward_n": 25,
            "forward_expectancy_r": 0.12, "forward_max_consec_losses": 2,
            "recent60_n": 10, "recent60_expectancy_r": -0.31, "warning": "建议停用",
        },
        {
            "name": "box_breakout", "label": "箱体突破", "status": "观察", "forward_n": 3,
            "forward_expectancy_r": float("nan"), "forward_max_consec_losses": 0,
            "recent60_n": 0, "recent60_expectancy_r": float("nan"), "warning": "",
        },
    ]
    md = nt.format_strategy_health(rows, date=20250104)
    assert "## 策略体检 2025-01-04" in md
    assert "VCP 形态（vcp） | ✅ 通过 | 25 | +0.12 | 2 | 10 | -0.31 | 建议停用" in md
    assert "箱体突破（box_breakout） | 🟡 观察 | 3 | - | 0 | 0 | - | -" in md
    assert nt.format_strategy_health([], date=20250104).endswith("没有已注册策略")
