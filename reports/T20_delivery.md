# T20 交付说明：替代策略库与策略切换（STRATEGIES）

> 依据 `docs/STRATEGIES.md` §9 的 X1–X12 执行；全部离线测试通过（本地 687 passed / 9 deselected；
> 东京服务器测试副本 686 passed，Linux 环境）。X12 的验证在服务器测试副本 `/opt/vcp_strategies`
> （代码 + `data/` 副本，不触碰生产目录）上运行。

## 1. 交付内容（对应 §2.1 的文件结构）

| 位置 | 内容 |
| --- | --- |
| `strategies/base.py` | `Strategy` 协议、`Setup`、`ExitSpec`、`OrderPlan`、`Reject`、A 股规则工具（整数分）、N1 滚动函数、共用下单辅助（`position_size` / `clamp_stop` / `check_plan` / `make_order_plan`） |
| `strategies/indicators.py` | §4 共用指标（`zt/yz/touch/zb/ld/lb`、`ZT/LD/ZBR/LBH`、`ATRP/BIG60/ZT120/R20P`、`elastic`、MA / ATR / 成交额 / 均量），按 `min_listed` 缓存、按需计算 |
| `strategies/vcp.py` | S1 VCP：从 `vcp_engine.py` 迁移的 `VcpPattern` / `zigzag` / `detect_vcp*` / `build_order` + `VcpStrategy`（行为逐位不变） |
| `strategies/{fb_relay,zt_pullback,momentum_pullback,box_breakout,panic_rebound,breakout20}.py` | S2–S7 六个替代策略（参数为 §5 的预设初始值，未按回测结果调参） |
| `strategies/__init__.py` | `REGISTRY`、`get_strategy`、`get_strategies`、`STRATEGY_PARAMS` 覆盖（只允许 `key_params`） |
| `strategies/validation.py` | 策略验证（§6）：`SPLIT.json`、`STATUS.json`、`decide_status`、`validate_strategy/all`、`COMPARE.md`、`robustness_for`、每周策略体检 `strategy_health` |
| `vcp_engine.py` | 只保留通用部分：`dip_below` 成交模型（§2.3）、`ExitSpec` 离场引擎（§2.4，含同日顺序）、多策略回测（§2.6，共用名额与资金、分策略统计）、按策略的闸门（`regime_exempt`、按策略影子交易健康度）、`scan` 分节、审计扩展；原函数名全部再导出 |
| `config.py` | `ACTIVE_STRATEGIES`、`STRATEGY_PARAMS`、`SHADOW_ALL_STRATEGIES`（+ 校验）；`Paths.strategies_dir` |
| `notifier.py` | 分节推送（每节 ≤ 5 只、合计 ≤ 15 只）、两种入场类型的条件单写法、止盈 / 时间止损显示、🟡 观察标注（不给参考股数）、已测试版本数、周报策略体检表 |
| `main.py` | `backtest --strategy <名称>\|all`、`strategy-list`、`strategy-validate <名称>\|all [--start] [--end]`；`run_scan` 传入验证状态；`reconcile` 附带策略体检 |
| `data_manager.py` | `annotate_next_day_ex` 支持多策略分节（每节用各自的闸门系数换算） |
| `docs/DESIGN-SPEC.md` | 新增 §4.14「策略插件框架」；§6.1 CLI、§8 接口契约、§9 参数表更新 |
| `docs/TASKS.md` | 新增 T20 |
| `tests/` | `strategy_fixtures.py`（S2–S7 合成正/负样本）、`test_strategies_common.py`、`test_strategies_s2_s7.py`、`test_strategy_exit.py`、`test_strategy_validation.py`、`test_notifier_strategies.py` |

## 2. 关键验收

- **X1 VCP 迁移**：重构前后在同一组合成面板上的回测，`trades`（原 17 列）、`signals`（原 12 列）、`equity`、
  `regime` 逐位相同（SHA256 一致）；T12–T14 原有测试全部通过。
- **X2 离场引擎**：`dip_below` 成交、止盈 / 时间止损（含 `hold_while_limit_up`）/ 唐奇安 / 均线规格表驱动测试；
  「同日同时触及止损与止盈 → 按止损」有测试；审计能发现伪造的止盈 / 时间止损离场。
- **X3 共用指标**：截断不变性（R6）与未来数据投毒（R9）在 7 个策略上全部通过。
- **X4–X9**：每个新策略 1 个合成正样本 + 3 个合成负样本；S2 有「首板 / 烂板 / 一字板」用例，S3 有「一字跌停当天低吸成交」用例，
  S6 有闸门豁免与健康度规则照常生效的用例。
- **X10**：`decide_status` 每条判定有用例；`SPLIT.json` 写入后不覆盖；多策略组合共用 3 个名额与同一份资金。
- **X11**：分节推送、两种入场类型写法、止盈与时间止损、观察状态、多策略同时启用、合计 15 只上限、周报体检表。
- **X12**：见 §3。

## 3. X12 服务器验证结果（`strategy-validate all`，测试副本 `/opt/vcp_strategies`）

- 区间 20211103–20261226（1,250 根 × 3,351 只）；样本外起点 20241205（`SPLIT.json`，首次写入后固定）。
- 实际费率、滑点 0.5%；耗时 13 分 03 秒；峰值内存 734 MB（高于 480MB 指引，原因是 1,250×3,351 面板 + VCP 特征本身就是
  ~400MB，验证还要多次回测；服务器 3.6GB 内存下运行正常）。
- 结论：**✅ 通过 0、🟡 观察 0、❌ 未通过 7**（详见 `reports/strategies/COMPARE.md`）。

| 策略 | 状态 | 样本外笔数 | 样本外期望 R | 样本外期望 R（费用×2） | 样本外 PF | 样本内期望 R | 随机分位 | 最大回撤 | 敏感性 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| vcp | ❌ 未通过 | 10 | -0.48 | -0.45 | 0.22 | -0.33 | 0 | 16.9% | 可能过拟合 |
| fb_relay | ❌ 未通过 | 14 | -0.62 | -0.65 | 0.18 | -0.31 | - | 23.8% | 稳定 |
| zt_pullback | ❌ 未通过 | 0 | 0.00 | 0.00 | 0.00 | -0.87 | 100 | 2.9% | 可能过拟合 |
| momentum_pullback | ❌ 未通过 | 0 | 0.00 | 0.00 | 0.00 | -0.18 | 100 | 1.4% | 可能过拟合 |
| box_breakout | ❌ 未通过 | 18 | -0.39 | -0.41 | 0.39 | -0.23 | 0 | 12.1% | 可能过拟合 |
| panic_rebound | ❌ 未通过 | 6 | +0.33 | +0.29 | 1.48 | +0.48 | 100 | 4.3% | 可能过拟合 |
| breakout20 | ❌ 未通过 | 0 | 0.00 | 0.00 | 0.00 | 0.00 | 100 | 0.0% | 稳定 |

**结果解读（未做任何调参）**

1. **VCP 与 T14 稳健性报告一致**：样本外期望 R −0.47、随机对照第 0 百分位、敏感性标记「可能过拟合」。
   验证口径（实际费率 + 滑点 0.5%、固定样本外起点）与原 `robustness_live.md` 完全吻合，说明验证实现忠实。
2. **新策略的预设参数信号量极大**（400 根面板上 `breakout20` 约 1.7 万个形态、`zt_pullback` 约 1,800 个），
   影子交易的健康度规则（连续止损、影子回撤 ≥ 7R）因此几乎一直成立 → 闸门「暂停」，
   `zt_pullback`、`momentum_pullback`、`breakout20` 的组合回测没有成交（样本外 0 笔），
   `box_breakout`、`fb_relay` 只有少量成交且期望 R 为负。
3. 按 STRATEGIES §0「禁止根据回测结果调参」，未修改任何预设参数，也未启用任何新策略：
   **`config.ACTIVE_STRATEGIES` 保持 `("vcp",)`**，扫描 / 推送行为与之前一致（单 VCP 版式逐字不变）。

## 4. 需要项目所有者决定的事项

- 是否需要为高信号策略降低影子健康度规则的敏感度（例如按信号数量归一化的影子回撤阈值）——这属于参数/规则变更，
  必须先书面确认，并会改变闸门语义。
- S2 / S3 / S6 依赖时间止损，启用前需要 T19（持仓跟踪与离场提醒）先完成（STRATEGIES §7）。
- 如需切换策略：`python main.py strategy-list` 查看状态 → `python main.py strategy-validate <名称>` → 修改
  `config.ACTIVE_STRATEGIES` → 同步服务器。

## 5. 复现命令

```bash
# 本地 / 服务器测试副本
python -m pytest -q
python main.py strategy-list
python main.py strategy-validate all                 # 约 13 分钟，产出 reports/strategies/*
python main.py backtest --start 20211103 --end 20261226 --strategy box_breakout
python main.py backtest --start 20211103 --end 20261226 --strategy vcp,box_breakout
```

## 6. 第三轮复核（2026-12-26）

按项目所有者要求把 `docs/` 全部读一遍、核对实现是否完整，并修掉不通过的地方；随后对全部策略各跑一次回测
（结果见 **`docs/STRATEGY-BACKTEST.md`**）。

修复的 6 处缺陷：

| # | 位置 | 问题 | 修复与回归用例 |
| --- | --- | --- | --- |
| 1 | `vcp_engine._entry_fill` / `_audit_trade` | `dip_below` 成交价 `min(触发价 × 1.002, 限价)` 可能高于当天最高价 → 审计按 §4.11 判失败，`zt_pullback` 的 `backtest` 直接抛 `AuditError`（2546 入场价 9.04806 超出当天最高价） | 成交价同时夹在当天最高价以内，审计侧独立实现同步；`test_dip_below_fill_never_above_day_high_and_passes_audit` |
| 2 | `strategies/momentum_pullback.py` | 回调深度与止损用 `L[t−3..t]`，STRATEGIES §5 S4 规定 `L[t−4..t]` | 改回 5 根；`test_momentum_pullback_uses_five_bar_low_window` |
| 3 | `strategies/validation.py`、`main.py` | `STATUS.json` / `summary.json` / `audit.json` / `robustness.json` 出现裸 `NaN` / `Infinity`（0 笔交易、PF 无穷）→ 不是合法 JSON | 写入前统一清洗为 `null`（`sv.sanitize_json`）；`test_save_status_writes_valid_json_when_metrics_contain_nan`、`test_backtest_report_json_is_strict_when_summary_has_nan` |
| 4 | `strategies/indicators.py` | `market_counts()` 的 `return` 之后有不可达代码 | 删除 |
| 5 | `strategies/fb_relay.py` | 模块 docstring 的触发涨幅写成 1.03（规则与实现是 1.02） | 改正 |
| 6 | `strategies/__init__.py` | DESIGN-SPEC §8 把 `Setup / ExitSpec / Reject` 列在 `strategies/` 下，包未导出 | 补充导出与 `__all__` |

同步把「成交价不超过当天最高价」补进 DESIGN-SPEC §4.10 / §4.14 与 STRATEGIES §2.3 的成交模型表；
策略规则、参数与闸门语义**未做任何修改**。

复核结果：

- 离线测试 **693 passed**（+4 个回归用例）。
- 用本地真实库（`daily.parquet` 3,962,252 行、20211102–20261224）重跑 `strategy-validate`：7 个策略仍为 ❌ 未通过（版本 1），
  `COMPARE.md` / `STATUS.json` / `<名称>_validation.md` 已按修复后的代码刷新，`STATUS.json` 不再含 `NaN`。
- 15 次全区间回测（7 策略 × 闸门开/关 + `--strategy all`）全部通过 `audit_trades`；VCP 仍是 33 笔 / 期望 R −0.35 / 最大回撤 17.4%，
  与 `reports/robustness_live.md` 的基线（33 笔 / −0.36 / 17.5%）一致，说明修复没有改变既有策略的行为。
- 结论未变：**✅ 0 / 🟡 0 / ❌ 7**，`config.ACTIVE_STRATEGIES` 保持 `("vcp",)`；没有按回测结果调整任何参数。

## 7. 第四轮：预算、T19 与影子名额上限（2026-12-26，项目所有者确认）

| 项 | 变更 | 证据 |
| --- | --- | --- |
| 内存预算 | `config.BACKTEST.MAX_BT_MEM_MB` 480 → **800** | T14 稳健性实测峰值 521–532MB；`test_config` / `test_main` 跟着改断言 |
| T19 持仓提醒 | `data/holdings.csv`、`dm.load_holdings` / `write_holdings_template` / `next_day_ex_notes`、`ve.evaluate_holdings`、`nt.format_holdings`、`main.py holdings`、`ScanResult.holdings` | `tests/test_holdings.py` 21 passed；DESIGN-SPEC §4.15；`docs/TASKS.md` T19 |
| 闸门健康度 | 影子交易**同时持仓名额上限 `MAX_POSITIONS`**（同一信号日按评分取前列，占用口径与组合回测一致） | `ve._shadow_trades(..., capacity=None)` 默认 `rp.MAX_POSITIONS`；`test_shadow_trades_respect_position_capacity`；DESIGN-SPEC §4.9、STRATEGIES §3.3 |
| live 测试 | 只走联网路径，**不影响回测/验证结果** | 离线用例覆盖全部计算；本轮未重跑 live |

影响（同一段区间、同一批参数，只改影子名额上限）：

| 策略 | 交易（前 → 后） | 期望 R（前 → 后） | 最大回撤（前 → 后） |
| --- | --- | --- | --- |
| vcp | 33 → 50 | −0.35 → −0.23 | 17.4% → 23.6% |
| fb_relay | 40 → 53 | −0.39 → −0.35 | 22.9% → 23.3% |
| zt_pullback | 5 → 66 | −0.78 → −0.30 | 2.7% → 21.5% |
| momentum_pullback | 4 → 74 | −0.03 → −0.15 | 0.7% → 19.7% |
| box_breakout | 33 → 33 | −0.28 → −0.28 | 11.1% → 11.1% |
| panic_rebound | 15 → 45 | **+0.48 → −0.16** | 3.8% → 9.7% |
| breakout20 | 0 → 11 | — → −0.89 | 0.0% → 7.5% |

- 高信号策略不再被闸门"压死"；`panic_rebound` 之前的正期望被证明是小样本假象。
- 验证的样本外笔数明显增加（VCP 10 → 23、`momentum_pullback` 0 → 47），但 7 个策略的样本内 / 样本外期望 R 仍全为负 → 仍 ✅0 / 🟡0 / ❌7。
- 离线测试 **716 passed**；15 次全区间回测 + 7 次 `strategy-validate` + VCP `--robust` 全部重跑，结果写入 `docs/STRATEGY-BACKTEST.md`、`reports/robustness_live.md`、`reports/strategies/`。

## 8. §6.3 调参（2026-12-26 晚，项目所有者要求）

只按 STRATEGIES §6.3 做：只调 `key_params`、每次一个、只看样本内（`[20211102, 20241205)`）、选定值必须处在稳定区间
（±20% 邻档的样本内期望 R 也 > 0）、每策略最多 5 个版本。

- 样本内扫描：±20%（`strategy-validate` 敏感性表）、每策略最佳方向再走 2 档、全部 `key_params` ±40%
  （脚本 `reports/_is_scan.py` / `_is_scan2.py` / `_is_stability.py` / `_is_stability2.py` / `_is_stability3.py`，
  结果 `reports/strategies/is_tuning_*.json`）。
- 唯一满足"样本内为正 + 稳定区间"的策略是 `panic_rebound`：
  - 版本 2：`DROP_MAX` −0.15 → **−0.10**（样本内 −0.21 → +0.010；邻档 −0.08 = +0.015、−0.12 = +0.010）
  - 版本 3：`TIME_STOP` 5 → **6**（+0.010 → +0.121；邻档 5 = +0.010、7 = +0.121）
  - `TAKE_PROFIT=0.12`（+0.122）下邻 0.096 = −0.015 → 不稳定，未采纳。
- 其余 6 个策略在上述范围内**没有**样本内为正的单参数取值（最近的是 `fb_relay.BAD_BOARD↓` −0.002、
  `zt_pullback.VOL_RATIO_MAX=0.288` +0.105 但上邻 0.3456 = −0.152 不稳定、`breakout20.ATR_MULT=1.2` 只有 4 笔）→ 不调整。
- 写入 `config.STRATEGY_PARAMS = {"panic_rebound": {"DROP_MAX": -0.10, "TIME_STOP": 6}}`；
  `strategy-validate panic_rebound` → **版本 3，样本内 +0.12、样本外 30 笔 −0.24（费用翻倍 −0.41、PF 0.67、
  随机分位第 0、敏感性「可能过拟合」）→ 仍 ❌**。全区间回测：闸门开 49 笔 / −0.05、关闸 76 笔 / +0.08。
- 结论：7 个策略仍 **✅0 / 🟡0 / ❌7**，`ACTIVE_STRATEGIES` 仍 `("vcp",)`；`panic_rebound` 已用 3 个版本（剩 2 个，建议不再调）。

## 9. 推送过滤落地（2026-12-26 晚，规则 A）

项目所有者确认"按 §6.2 的规则来做"后，把 §6.2 的状态语义真正接进推送：

| 状态 | 推送行为（现在） |
| --- | --- |
| ✅ 通过 | 正常分节 / 原版式，给参考股数 |
| 🟡 观察 | 单独成节，标注「观察，不建议用真钱」，不给参考股数（不变） |
| ❌ 未通过 | **不推送候选股**，只在报告末尾列一行状态；影子交易照常计算 |
| 未验证（STATUS.json 无记录） | 同上（不推送） |

- 实现：`notifier.pushable_sections` / `_blocked_note_lines` / `_format_blocked`；`format_daily` 按状态分流；
  `main.scan_digest` 不再把被拦截策略的候选股计入摘要（否则每天都会认为"结果变化"而发更正推送）。
- 现状（7 个策略全部 ❌）：每日推送变成「## 空仓观望 + ### 没有可推送的策略 + 各策略状态 + 持仓提醒」，
  **不再出现候选股、条件单与参考股数**；每周策略体检（§6.4）照旧。
- 测试：新增 4 个用例（未通过不推、未验证不推、混合时只推通过并列出被跳过、摘要不受被拦截候选影响），离线 **720 passed**；
  既有 6 个 golden 文件全部保持逐字一致（单 VCP + 「通过」时仍走原版式）。
- 恢复推送的办法：让某个策略重新通过 `python main.py strategy-validate <名称>`（状态变为 ✅ 或 🟡）；`STATUS.json` 由验证写，不要手工改。

## 10. 新策略研究：S8 `oversold_bounce`（2026-12-26 晚）

按"再设计一轮"的要求做一个**新设计**（不是调参），并走完整流程。**结论：失败，未通过。**

- 方向：S1–S7 全是动量/突破族且全负，唯一样本内转正的是 `panic_rebound`（超跌反弹）；于是把反转逻辑下沉到个股层面：
  **上升趋势 + 5 日急跌 + 缩量 → 次日再跌 2% 挂限价低吸（`dip_below`）**。
- 代码：`strategies/oversold_bounce.py`（第 8 个注册策略，`key_params = DROP_MAX / VOL_RATIO_MAX / TREND_MA / TIME_STOP`）；
  夹具 `tests/strategy_fixtures.py::oversold_bounce_panel`（1 正 + 3 负）；`test_strategies_common` 的 R6/R9/parity/check_plan
  与 `test_strategies_s2_s7` 的正负样本测试全部通过（离线 **728 passed**）。设计里带 `ENTRY_MODE` 开关（`break_above` / `dip_below`），
  `entry_type` 为随参数变化的属性。
- 样本内迭代（只看 `[20211102, 20241205)`）：**12 个设计变体**（入场方式、跌幅 −8%/−10%/−12%、缩量 1.0/0.8、
  收盘位置过滤、前日放量过滤、止盈 5%/12%、时间止损 5/10/15、保本 1.0/1.5/2.0）的信号级期望 R 全部为负（−0.14 ~ −0.20）；
  `dip_below` 优于 `break_above`，筛得更严只减少样本不提高期望。明细见 `docs/STRATEGY-RESEARCH.md` §3。
- §6.2 验证：`strategy-validate oversold_bounce` → **❌ 未通过（版本 1）**：样本内 12 笔 / −0.45，样本外 0 笔，最大回撤 8.6%，
  敏感性「可能过拟合」。样本外 0 笔是因为信号级期望 −0.139R → 健康度规则长期触发 → 闸门几乎一直暂停。
- 全区间回测：闸门开 11 笔 / −0.35 / 回撤 10.1%；关闸 773 笔 / −0.22 / PF 0.70 / 回撤 92.7%；
  `--strategy all`（8 个策略）231 笔 / −0.26 / 回撤 53.4%。
- 结论：仍 **✅0 / 🟡0 / ❌8**，`ACTIVE_STRATEGIES = ("vcp",)`，推送仍按 §6.2 过滤（没有可推送的策略）。
  下一步建议（换标的 / 换数据 / 换执行）见 `docs/STRATEGY-RESEARCH.md` §6，需要项目所有者决定。
