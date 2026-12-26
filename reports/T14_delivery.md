# T14 回测稳健性检验 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过**（`tests/test_vcp_robustness.py` 6 passed；真实库全区间完整运行 190.6 秒 / RSS 388.4MB）
- 依据：DESIGN_SPEC §4.12；TASKS T14

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 包含成本与滑点 9 组、止损下限 3 组、1 手风险上限 2 组、参数敏感性 8×2、样本内外、Bootstrap、随机入场 20 种子、等权指数基准、闸门开 / 关、长假规则开 / 关 | ✅ | `test_robustness_contains_all_groups`（9 / 3 / 2 / 16 组与 8 个参数名逐一断言，样本内外起止日期、随机种子数、基准字段、闸门开 / 关字段）、`test_robustness_md_contains_all_sections`（9 个检验组 + 结论 + 已知偏差） |
| 相同输入运行两次，结果完全相同 | ✅ | `test_robustness_is_deterministic`（JSON 序列化逐字符相同，含固定随机种子 `_BOOTSTRAP_SEED = 20250101` 与 `1000 + seed` 的随机入场种子） |
| 10 笔交易时出现「样本不足」；人为构造对参数敏感的场景出现「可能过拟合」 | ✅ | `test_bootstrap_flags_insufficient_sample_at_ten_trades`（10 笔 → 标记，30 笔 → 不标记）、`test_sensitivity_flags_possible_overfit_when_expectancy_flips`（mock `_backtest_core`：D1_MAX 被调整时期望 R 变号 → 标记「可能过拟合」，只有 D1_MAX 被标记） |
| 特征只计算一次 | ✅ | `test_features_computed_only_once`（包装 `ve.compute_features` 计数，`robustness` 全程调用 1 次） |
| 真实库上完整运行，记录耗时与 `ru_maxrss` | ✅ | 1,249 个交易日 × 3,351 只：**190.6 秒**、RSS **388.4MB**（`reports/T14_live.json`、`reports/robustness_live.md`） |

## 2. 真实库结论摘要（详见 `reports/robustness_live.md`，已写入 `README.md` §5）

| 检验 | 结果 |
| --- | --- |
| 基线（本金 20,000） | 33 笔、胜率 27.3%、期望 R −0.36、最大回撤 17.5%、总费用占盈亏 15.3% |
| 成本与滑点（9 组） | 实际费率 / 0.2% 滑点最优（−0.36）；实际费率 ×2 + 0.5% 滑点 −0.49 |
| 止损下限 3% / 4% / 5% | −0.36 / −0.36 / −0.30 |
| 1 手风险上限 2.5% / 3% | 跳过数相同（221），期望 R 相同 |
| 参数敏感性 | DECAY_MAX↓、ATR_RATIO_MAX↑、VOL_RATIO_MAX↓、RS_MIN_PCT↑、TRAIL_MA↑ 标记「可能过拟合」 |
| 样本内 / 样本外 | 21 笔 −0.29 / 12 笔 −0.47 |
| Bootstrap（2,000 次） | 期望 R 90% CI [−0.55, −0.14]、胜率 [15.2%, 39.4%] |
| 随机入场（20 种子） | 平均期望 R −0.09；VCP 期望 R 位于第 0 百分位 |
| 基准（等权指数） | 收益 35.7%、最大回撤 29.1% |
| 闸门开 / 关 | 开：−0.36R / 回撤 17.5%；关：−0.18R / 回撤 27.2% |
| 长假规则开 | −0.42R / 回撤 16.7%（默认仍关闭） |

**按 `docs/TEST-PLAN.md` §1.1「禁止根据回测结果调整参数」，未修改任何策略或风控参数。**

## 3. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py` | `robustness`、`_sensitivity_group`、`_sens_value`、`_bootstrap_group`、`_random_entry_group`、`_simulate_open_entry`、`_benchmark_group`、`_bt_brief`、`_robustness_conclusions`、`robustness_md`、`_safe` |
| `tests/test_vcp_robustness.py` | 6 个测试（组完整性、可复现、样本不足、可能过拟合、特征只算一次、markdown） |
| `reports/robustness_live.md`、`reports/T14_live.json` | 真实库全区间稳健性检验的 markdown 与原始结果 |
| `README.md` §5 | 稳健性检验结论（T14-3 / T18-5） |

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T14-1 | 随机入场对照：止损幅度取当天 VCP 信号的 `stop_pct`（按升序与随机抽到的股票一一对应），股数固定 300 股，入场价 = 次日开盘价 | §4.12 只写「止损幅度与对应的 VCP 信号相同」；股数固定为 300 股（约 2,000–6,000 元仓位）使每笔 R 的口径一致，减少最低 5 元佣金对差异的干扰 |
| D-T14-2 | 敏感性只对 `TRAIL_MA`（属于 `BacktestParams`）与 `ATR_STOP_MULT`（`RiskParams`）做 ±20%，其余 6 个在 `StrategyParams`；整数参数四舍五入且 ≥ 1 | 8 个参数分散在三个 dataclass 里 |
| D-T14-3 | 样本内 / 样本外是**两次独立回测**（`[i0, mid)` 与 `[mid, i1)`），不是从基线交易里切分 | 区间独立的组合模拟才有各自的权益曲线与最大回撤 |
| D-T14-4 | `robustness` 复用 `compute_features` 一次，其余 34 次 `_backtest_core` 共用这份特征；闸门状态在各组重新计算（因为 `MIN_STOP_PCT`、`FILL_SLIPPAGE`、`ONE_LOT_RISK_CAP` 会改变影子交易与规则） | §4.12 只要求特征只算一次 |
| D-T14-5 | 随机入场对照输出 `per_seed`（20 个种子的平均期望 R）与 `pct_of_vcp`（VCP 期望 R 在随机结果中的百分位） | §4.12 要求「报告 VCP 结果在随机结果中的分位」 |
| D-T14-6 | 「可能过拟合」的判定：调整后仍有成交且（期望 R 变号 或 相对基线变化 > 50%）；无成交的组不标记 | 无成交时期望 R 为 0，不代表过拟合 |
| D-T14-7 | `robustness.md` 末尾附「已知偏差」8 条（含 D-T12-3 的最后一天不入场） | §4.13 要求自动写入回测报告 |

## 5. 尚未解决 / 注意事项

1. 真实样本只有 33 笔已成交交易（Bootstrap 未触发「样本不足」的 30 笔门槛但接近），参数敏感性的「可能过拟合」标记主要来自个别参数放宽后少量新信号带来的变化，解读时应结合样本量。
2. 真正库全量 `backtest --robust` 通过 `main.py backtest --robust` 运行时还会额外执行 `audit_trades`（本次实测的 190.6 秒只含 `robustness`，不含审计）。
3. 随机入场对照的取样池沿用 `trend & 52w & liquid & clean`（不含 RS 条件，按 §4.12「通过 trend、liquidity、clean」的口径）。
