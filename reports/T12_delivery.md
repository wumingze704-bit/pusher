# T12 回测核心与自动审计 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过**（`tests/test_vcp_backtest.py` 26 passed；真实库全区间回测 14.7 秒 / RSS 378.6MB / 审计通过）
- 依据：DESIGN_SPEC §4.10、§4.11、§4.13；TASKS T12

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 入场模型：跳空高于限价不成交 / 一字涨停不成交 / 涨停排队不成交 / 盘中触发按触发价 × 1.002 / 最高价 < 触发价作废 | ✅ | `test_entry_gap_above_limit_without_pullback_no_fill`、`test_entry_yizi_limit_up_no_fill`、`test_entry_limit_up_queue_no_fill`、`test_entry_intraday_trigger_fills_at_trigger_with_slippage`（10.00 × 1.002 = 10.02）、`test_entry_high_below_trigger_voids_signal` |
| 收盘破位：入场日收盘 9.30 < 止损 9.40 → 第 2 天按开盘 9.50 卖出（收盘破位）；一字跌停顺延到下一可交易日；连续两天一字跌停 → 第 3 天开盘卖出 | ✅ | `test_close_break_sells_next_open_even_if_gap_up`、`test_yizi_limit_down_defers_then_sells_at_open`、`test_two_yizi_limit_down_days_defer_to_third_day` |
| 盘中止损成交价：开盘 9.60 / 最低 9.20 / 止损 9.40 / 滑点 0.2% → 9.38 | ✅ | `test_intraday_stop_fills_with_slippage_and_floor_tick`（`max(9.20, floor_tick(9.40 × 0.998)) = 9.38`） |
| 保本价按实际股数：15 元 1 手、费用 10.78 → 15.11 | ✅ | `test_breakeven_price_uses_actual_shares`（`ceil_tick(15 + 10.78/100)`） |
| 离场测试：入场当天跌破止损次日才卖 / 一字跌停顺延 / 1.5R 后止损上移 / 收盘跌破 MA20 次日开盘卖 / ≥20% 后改 MA10 / 被 ST 次日开盘卖 / 停牌持有 / 数据结束强制平仓 | ✅ | `test_close_break_*`、`test_yizi_*`、`test_breakeven_*`、`test_ma20_close_exit_sets_pending_and_sells_next_open`、`test_st_exit_sells_next_open`、`test_suspension_holds_until_resume`、`test_force_close_at_data_end` |
| 组合约束：当天卖出所得不用于当天买入；可开仓数按开盘前持仓数计算 | ✅ | `test_portfolio_does_not_use_same_day_sale_proceeds`（第 3 天现金 = 期初 − 买入 + 卖出所得 − 卖出费用，当日买入被跳过并记「现金不足」）、`test_backtest_capacity_skips_when_positions_full`（同日 4 信号 → 3 笔成交 + 1 笔「持仓已满」） |
| 跨越 2023-08-28 的交易，印花税按卖出日期计算 | ✅ | `test_fees_use_sell_date_schedule_across_stamp_change` |
| 手工 3 笔交易：胜率、盈亏比、最大回撤与手工一致 | ✅ | `test_trade_stats_manual_three_trades`（胜率 2/3、盈亏比 2.5、PF 5.0、期望 R 4/3、最大回撤 1 − 20500/21000） |
| 跳过信号按原因分类计数，各类之和 = 全部跳过数 | ✅ | `test_backtest_staggered_panel_produces_trades_and_summary`（`skipped_total == sum(skipped.values())`，四个原因键齐全）、`test_backtest_capacity_skips_when_positions_full` |
| `summary.json` 含 0 股信号分析（数量、占比、股价分布、与其余信号的影子表现对比） | ✅ | 同上（`zero_share` 的 5 个键、`price_distribution` 的 6 个键、`shadow_stats` 的 4 个键全部断言） |
| 审计：正常通过；篡改成交价 / T+1 / 现金为负 / 收盘破位后仍未卖出 → `AuditError` | ✅ | `test_audit_passes_on_clean_backtest`、`test_audit_detects_tampering`（5 组参数化，另含股数不是整手） |
| 费用按实际股数、成交日期与最低 5 元佣金；summary 报告总费用与占比；R = 扣费后盈亏 / 计划止损亏损（含费） | ✅ | `test_backtest_staggered_panel_produces_trades_and_summary`（逐笔重算 `trade_cost` 对照、`r == pnl / planned_loss`、费用占比 = 总费用 / |总盈亏|） |
| **Parity**：`scan` 与回测同日信号完全相同 | ✅（合成面板） | `test_scan_and_backtest_signals_match_parity`（`booked ⊆ scanned`，3 个日期）、`test_parity_scan_and_backtest_regime`（闸门状态与原因逐字一致）；真实库 5 个日期待 Tokyo 回归 |
| 真实库全区间回测：< 15 分钟、RSS ≤ 480MB | ✅ | 20211103–20261224（1,249 个交易日 × 3,351 只）：**14.7 秒**、RSS **378.6MB**（`load_panel(1250)` 峰值 468.3MB）；`audit_trades` 通过 |

## 2. 真实库回测摘要（20211102–20261225，本金 20,000 元）

| 项 | 值 |
| --- | --- |
| 交易日 / 信号 / 影子成交 / 组合成交 | 1,249 / 408 / 83 / 33 |
| 胜率 / 期望 R / 最大回撤 / 总收益 | 27.3% / −0.36 / 17.5% / −14.1% |
| 总费用 | 432.73 元（占总盈亏 15.3%） |
| 闸门天数 | 正常 332 / 减半 201 / 暂停 716 |
| 跳过信号 | 221（四项之和） |
| 0 股信号 | 2 个（占 0.49%），影子期望 R −0.81；其余信号 −0.15 |
| 耗时 / 内存 | 回测 14.7 秒；`load_panel(1250)` 3.1 秒；RSS 378.6MB（加载期峰值 468.3MB） |

## 3. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py` | `ExitResult`、`simulate_exit`、`_entry_fill`、`_step_position`、`_update_position`、`_exit_result`、`BacktestResult`、`AuditError`、`backtest`、`_backtest_core`、`_make_signals`、`_signal_row`、`_shadow_frame`、`_run_portfolio`、`_build_summary`、`_period_stats`、`_max_drawdown`、`_regime_frame`、`audit_trades`（含 `_audit_trade`、`_audit_cash`、`_audit_fees`、`_audit_equity`、`_audit_r6`、`_independent_exit`、`_ma_naive`） |
| `tests/test_vcp_backtest.py` | 26 个测试：入场 5、离场 8、组合 3、统计 / 费用 / Parity 3、审计 6（含 5 组篡改）、1 个重复覆盖 |
| `tests/helpers.py` | 新增 `vcp_block`、`staggered_vcp_panel`（错开日期的 VCP 形态 + 稳定上涨股 + 下跌股），供 T12–T14 共用 |
| `main.py`（T17） | `backtest` 子命令：内存估算、回测、审计、写 8 个报告文件、`--robust`、`--no-regime`、`--push` |

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T12-1 | 引入私有 `_Position` / `_PlanView`（含 `shares` / `buy_limit`），`simulate_exit(plan_or_signal)` 读取 `trigger / buy_limit / stop` 与股数（`shares` 优先、其次 `ref_shares`、都没有按 1 手） | §8 的 `plan_or_signal` 未规定具体类型；组合回测要用「实际成交股数」而条件单只带 `ref_shares` |
| D-T12-2 | 交易记录的 `pnl` 是**扣费后净额**；审计第 6 条按 `初始资金 + Σ pnl = 期末权益` 核对 | §4.10 要求「支付费用 … R = 扣费后盈亏 / 计划止损亏损（含费）」；`pnl` 再扣一次费用会双重计数 |
| D-T12-3 | 回测区间**最后一天不入场**（`x >= i1 − 1` 时跳过买入）；数据结束时未平仓部位按最后收盘价强制平仓 | 最后一天入场无法满足 T+1，且强制平仓会违反审计的 `exit_idx > entry_idx` |
| D-T12-4 | 持仓期间所有价格都换算到**信号日尺度** `P^h_x / G_t`（含涨跌停价 `× G_d / G_t`）；买入限价与触发价在同一尺度上比较 | §4.10 的「价格尺度」；d 日除权等价于条件单已按 §4.6 换算 |
| D-T12-5 | 保本上移与「浮盈曾 ≥ 20% 改用 MA10」都用**收盘价**判断（`close ≥ entry + 1.5R`、`close ≥ entry × 1.2`） | 设计写「达到 1.5R」「浮盈曾 ≥ 20%」未指明用最高价还是收盘价；收盘价口径与 R8（收盘决定的动作次日执行）一致、可审计 |
| D-T12-6 | 公开 `backtest(...)` 签名不变，内部拆出 `_backtest_core(panel, feats, i0, i1, …, regime_on, regime_states=None)` 供 T14 复用同一份特征与闸门状态 | §4.12 要求「特征只计算一次」 |
| D-T12-7 | 审计第 7 条（R6 复核）最多取 50 个信号、最多覆盖 5 个不同交易日（每个日期重算一次截断面板的特征） | 真实库 1,250 × 3,351 重算一次特征约 7.5 秒，50 个不同日期会超过 6 分钟；5 个日期 × 每日期全部抽样信号仍覆盖 50 个单元 |
| D-T12-8 | 0 股信号的「占全部触发信号比例」分母用全部信号数（`len(shadow)`，含未成交） | §4.10 未规定分母；用全部信号便于与推送的「漏斗」对齐 |
| D-T12-9 | 跳过原因「现金不足」与「参考股数为 0」的区分：先看 1 手金额（含买入费用）是否超过当天开盘前现金，否则记「参考股数为 0」并进入 0 股信号分析 | `position_size` 已保证成交金额 ≤ 可用现金，所以「现金不足」只在连 1 手都买不起时出现 |
| D-T12-10 | `trades.csv` 增加 `planned_loss`、`buy_limit`、`regime_mult`、`return_pct`、`hold_days`、`signal_date` 等列；`shadow.csv` 含未成交信号（`filled=False`） | §4.10 只规定文件名；审计与 0 股分析需要这些字段，未成交信号也要保留以便统计 |
| D-T12-11 | 回测默认 `regime_on=True` 且 `REGIME_ENABLED=True` 时使用真实闸门（T13 同轮完成）；`regime_on=False` 时闸门固定「正常」但仍输出 breadth | §4.10 的 `regime_on` 语义；T13 与 T12 同轮交付 |

## 5. 尚未解决 / 注意事项

1. **真实库 5 个日期的 Parity 回归**：合成面板上已验证信号、闸门状态与原因逐字一致；真实库上的 5 个日期对比留待东京服务器执行（`docs/TEST-PLAN.md` T12-3）。
2. `audit_trades` 的 R6 抽样会重算特征（真实库上 3 个日期约 28 秒）；每次回测最多重算 5 个日期。
3. 回测在最后一天强制平仓时同步修正最后一行权益（`equity` / `cash` 都改为平仓后现金），因此最后一个交易日的 `n_positions = 0`。
4. `trades.csv` 的 `pnl` 是净额（见 D-T12-2）：`summary.total_pnl == Σ pnl`、`final_equity == initial_capital + total_pnl`。

