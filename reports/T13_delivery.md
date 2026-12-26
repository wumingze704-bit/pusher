# T13 市场风险闸门 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过**（`tests/test_vcp_regime.py` 17 passed；真实库 400 根面板 `scan` 2.5 秒 / RSS 385.5MB）
- 依据：DESIGN_SPEC §4.9；TASKS T13

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 合成恐慌日（跌停占比 4%）→ 当天及之后 4 个交易日「暂停」，第 5 个交易日恢复 | ✅ | `test_panic_day_pauses_five_days_then_recovers`（t=69 正常；70–74 暂停且原因以「恐慌：跌停占比 4.0%」开头；75 正常、reasons 为空） |
| 宽度 35% 持续 2 天后恢复到 45% → 恢复后第 3 天才回到「正常」 | ✅ | `test_breadth_weak_recovers_after_recover_days`（40–43 减半，44 正常；窗口 = RECOVER_DAYS 天） |
| `ew_below_ma50`、`vol_pctl` 在加载长度不同的面板上逐位相等 | ✅ | `test_metrics_bitwise_equal_across_load_lengths`（完整面板 / 截断面板 / 只加载最近 300 根的后缀面板，按同一交易日逐位比较） |
| 影子交易的已知性：t+1 卖出的交易在 t 日不出现；「5 个交易日内止损」可知前不计入 | ✅ | `test_shadow_trade_known_only_after_exit_date`、`test_stopped_within_five_days_known_only_at_min_of_stop_and_entry_plus_five` |
| 影子交易按 `SHADOW_CAPITAL` 计算（0 股按 1 手）；改 `CAPITAL` 闸门不变；「收盘破位」计为止损 | ✅ | `test_shadow_trades_use_shadow_capital_and_one_lot_fallback`（2,000 元影子本金 → 参考股数 0 → 100 股；`CAPITAL` 改成 50 万 / 500 元闸门一致）、`test_close_break_counts_as_stop_and_fail_rate_uses_known_trades` |
| 连续止损、突破失败率（不足 5 笔不生效）、影子回撤各有合成用例 | ✅ | `test_consecutive_stops_rule`、`test_breakout_fail_rate_requires_min_samples`、`test_shadow_drawdown_pauses` |
| **R9**：投毒 D 日之后的数据，D 日及之前的闸门状态完全不变 | ✅ | `test_r9_poison_after_d_keeps_prefix_states`（D−20..D 共 21 天：mult / level / reasons / metrics 逐项相等） |
| **Parity**：实盘扫描与回测同一天的闸门状态与原因完全相同 | ✅ | `test_parity_scan_and_backtest_regime`、`test_scan_and_backtest_signals_match_parity` |
| 400 根面板上实盘计算闸门 < 5 秒 | ✅ | `test_regime_live_speed_under_5s`；真实库实测 `load_panel(400)` 1.7 秒 + `scan`（特征 + 预筛 + 闸门）2.5 秒、RSS 385.5MB（2026-12-24 数据：宽度 29% → 暂停，无候选股，漏斗 3020 → 92 → 4 → 0 → 0） |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py` | `_regime_metrics`（宽度、等权日收益、下跌占比、跌停占比、等权指数是否跌破 MA50、20 日波动率与百分位）、`_shadow_trades`、`_shadow_stats_at`、`_pre_holiday`、`_regime_state`、`market_regime`；`scan` 改用 `market_regime(...)[t]` 取代 T11 的固定「正常」 |
| `tests/test_vcp_regime.py` | 17 个测试：规则 9（恐慌 / 宽度偏弱恢复 / 宽度极弱 / 趋势破坏 + 波动放大 / 连续止损 / 突破失败率 / 影子回撤 / 关闭闸门 / 长假规则）、影子已知性 4、指标一致性与 R9 2、Parity 1、耗时 1 |
| `tests/test_vcp_orders.py`（T11 用例） | 两处「固定正常闸门」的用例改为 `REGIME_ENABLED=False`（T11 只验证漏斗 / 条件单 / 排序；合成面板只有 4 只股票、宽度 25%，真实闸门会判「暂停」） |

## 3. 实现要点

- **指标**（`_regime_metrics`）：全部逐日按 `E_t` 计算，计数用整数、求和用 `math.fsum`；`ew_below_ma50` 在 `[t−49, t]` 内重建等权指数（`np.multiply.accumulate` + `fsum` 均值），`vol20` 为 `[t−19, t]` 的总体标准差，`vol_pctl` 为 `[t−249, t]` 内「小于 + 0.5×等于」的百分位；窗口不足时留 NaN（比较一律为 False），因此**与加载长度无关**。
- **影子交易**：`_shadow_trades` 对第一阶段信号（`prefilter` 通过的股票做 `detect_vcp` + `build_order`，`regime_mult=1.0`）逐笔调用 `simulate_exit`，股数用 `position_size(equity=cash=SHADOW_CAPITAL, mult=1)`，为 0 时按 1 手；记录 `entry_idx / exit_idx / known5_idx / r / reason / stopped5`。
- **已知性**：`_shadow_stats_at(t)` 只统计 `entry_idx ∈ [t−119, t]` 的影子交易；已成交结果按 `exit_idx ≤ t` 计入；「5 个交易日内止损」按 `known5_idx = min(exit_idx, entry_idx + FAIL_DAYS) ≤ t` 计入。
- **规则**：`_regime_state` 实现 §4.9 的 9 条规则，区间 `[t−k+1, t]` 内任一天成立即生效（宽度 / 趋势破坏 / 波动 / 失败率 / 连续止损 / 回撤用 `RECOVER_DAYS`；恐慌用 `PANIC_HOLD`；影子回撤用 `SHADOW_DD_HOLD`），`mult = min(生效规则系数)`，`level` 由 mult 决定（0 → 暂停、0.5 → 减半、1 → 正常），每条规则输出带日期与指标值的原因文字。
- **REGIME_ENABLED=False**：`market_regime` 与 `_regime_state` 都返回「正常」（仍带 breadth），用于 T11 的用例与「关闭闸门」的稳健性对比。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T13-1 | 「触发日」取**入场日** `entry_idx`（信号日 + 1）判定是否落在 `[t−119, t]` 内 | §4.9 写「触发日落在 [t−119, t]」，影子交易在 s+1 日才按成交模型触发；用入场日更严格（未成交的不会出现） |
| D-T13-2 | 「止损离场」= 离场原因是「止损」或「收盘破位」 | T13 验收明确「收盘破位离场计为止损」；「跌破 MA10 / MA20 / 被ST / 强制平仓」不算止损 |
| D-T13-3 | 「突破失败率」的最近 10 笔按 `(entry_idx, code)` 取最新 10 笔**已知 5 日结果**的交易 | §4.9 写「最近 10 笔已知结果的影子交易」，未规定排序；按入场顺序取最近 |
| D-T13-4 | `vol_pctl` 的百分位定义为 `100 × (#小 + 0.5 × #等) / VOL_PCTL_WIN`（并列取平均名次） | §4.9 只说「百分位」；与 N2 的并列平均名次口径一致 |
| D-T13-5 | `_ew_ma_window = 50`、`_LIM_CLOSE_DOWN = bit3` 作为模块常量 | §4.9 的 `[t−49, t]` 窗口与 lim 位定义是公式本身，不是可调参数 |
| D-T13-6 | `scan` 用 `config.BACKTEST` 调 `market_regime`（签名不含 bp），闸门影子交易与回测口径一致 | D-T11-3（§8 的 `scan` 没有 bp 参数） |
| D-T13-7 | `metrics` 字典额外给出 `ew_ret / down_share / limdown / ew_below_ma50 / vol20 / vol_pctl / fail_rate / consec_stops / drawdown_r` | 推送只用到 `breadth`；其余用于 `regime.csv` 与调试、测试 |

## 5. 尚未解决 / 注意事项

1. 真实库 2026-12-24 的闸门为「暂停」（宽度 29%、等权指数跌破 MA50）；这是策略在当前市场环境下的真实判断，不是错误。
2. 闸门的关键参数（阈值）尚未经稳健性检验论证——`reports/robustness_live.md` 的闸门对比显示：开闸门最大回撤 17.5%、关闸门 27.2%，但开闸门期望 R 更低（−0.36 vs −0.18）；按测试规则未据此修改参数。
3. 影子交易与回测各自独立计算一遍（`market_regime` 内部重算 `prefilter` 与 `detect_vcp`）；在 400 根面板上一次 `scan` 仍只需 2.5 秒，暂未做缓存优化。
