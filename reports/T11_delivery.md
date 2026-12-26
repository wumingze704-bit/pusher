# T11 条件单参数、参考股数与实盘扫描 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_vcp_orders.py` 25 passed；依赖的 T10 已同轮完成）
- 依据：DESIGN_SPEC §4.5、§4.7、§4.8；TASKS T11

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `build_order`：正常；触发价 ≥ 涨停价拒绝；限价被涨停价截断；止损放宽到 4%；收紧到 8%；1 手金额超过本金拒绝（开关关闭时不拒绝） | ✅ | `test_build_order_normal_case`（12.35 / 12.47 / 11.90 / 500 股 / 涨停 13.53）、`test_build_order_trigger_at_limit_up_is_rejected`（`突破需涨停`）、`test_build_order_buy_limit_capped_by_limit_up`（11.00 = 涨停价）、`test_build_order_stop_widened_to_min_stop`（9.89 = floor_tick(10.31×0.96)）、`test_build_order_stop_tightened_to_max_stop`（9.49 = ceil_tick(10.31×0.92)）、`test_build_order_unaffordable_one_lot_rejected_unless_switch_off`（0 股但输出 1 手风险金额） |
| `position_size`：正常；不足 1 手但 1 手风险 ≤ 2.5% → 100 股；> 2.5% → 0 股；现金约束；mult 0.5 减半；mult 0 → 0 | ✅ | `test_position_size_table`、`test_position_size_mult_zero_and_half`（300→100 / 200→100）、`test_position_size_degenerate_inputs`、`test_build_order_unaffordable_one_lot_rejected_unless_switch_off` |
| 本金 20,000、含最低 5 元佣金：15 元/5% → 300（不含费用 400）；65 元/5% → 100；65 元/8% → 0；120 元/4% → 100；122 元/4% → 0 | ✅ | `test_position_size_table`（5 组全中）、`test_position_size_without_fees_is_400_shares`（零费率 `BacktestParams` → 400） |
| 兜底上限乘闸门系数：mult=0.5 时 1 手止损亏损（含费）≤ 250 → 100 股，> 250 → 0 股 | ✅ | `test_position_size_one_lot_cap_scaled_by_regime_mult`（40 元/5% → 100；50 元/5%：正常 100、减半 0，含费 1 手风险约 262 元） |
| 现金检查使用实际买入费用：15 元买 1 手需 1,505.02 元，现金 1,506 → 100、1,505 → 0 | ✅ | `test_position_size_cash_check_uses_actual_buy_cost`（`1500 + trade_cost(1500,"buy")` = 1505.015 ≈ 1505.02） |
| `ref_loss` / `one_lot_risk` 含往返费用；`est_roundtrip_fee`、`fee_pct` 与 `roundtrip_cost` 一致 | ✅ | `test_build_order_normal_case`（与 `ve.roundtrip_cost` 逐项对照：500 股往返费用 13.2422、`ref_loss` 298.10、`one_lot_risk` 67.62）、`test_build_order_outputs_satisfy_price_and_lot_constraints` |
| 浮点噪声：枢轴 12.339999 → 触发价 12.35 | ✅ | `test_build_order_float32_pivot_noise`（`floor_tick` + `TICK_EPS` 吸收 float32 误差） |
| 所有输出满足 `stop < trigger ≤ buy_limit ≤ limit_up_next`、`stop > down_next`、股数为 100 的倍数、整数分比较 | ✅ | `test_build_order_outputs_satisfy_price_and_lot_constraints`（固定种子 200 组合法输入，>100 组有效输出全部满足；`build_order` 内部也有断言兜底） |
| `scan` 返回漏斗计数且逐级不增；排序与“优先”标记正确 | ✅ | `test_scan_single_candidate_funnel_and_fields`（漏斗 `[4, 1, 1, 1, 1]`、候选 600000、trigger 19.15 / buy 19.34 / stop 18.56 / 300 股、评分公式核对、metrics 键齐全）、`test_scan_sorts_candidates_and_builds_compact_list`（40 只 × 12 个 VCP：评分与 RS 降序、简表 = 第 11–12 名）、`test_scan_prefilter_pass_without_pattern_reports_rejects`、`test_scan_handles_early_index_empty_names_and_invalid_index`、`test_scan_result_formats_with_notifier`（与 T15 的 `format_daily` 字段约定实测打通） |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py`（T11 部分） | `OrderPlan`、`Reject`、`position_size`、`build_order`、`RegimeState`、`Candidate`、`ScanResult`、`scan`；内部 `_cents / _stop_loss / _breadth_row / _normal_regime / _score / _slope / _candidate_metrics / _scan_stock` |
| `tests/test_vcp_orders.py` | 25 个测试：`build_order` 10、`position_size` 6、约束性质 1、尺度/参数校验 2、`scan` 5、notifier 联调 1 |
| `docs/TASKS.md` | T11 状态与验收勾选 |

## 3. 实现要点



## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T11-1 | `Reject` 在 `reason` 之外增加可选字段 `code / name / rs_pct`（默认 0 / "" / NaN），`Reject("突破需涨停")` 仍可用 | §8 只定义 `reason: str`，但 `ScanResult.rejects` 要在空仓日展示“600xxx 某某：原因”（notifier 的 `_reject_line` 读取 code/name/reason） |
| D-T11-2 | `scan` 的 `next_date` 固定为 0，由调用方（`main.py` / T16 的 `annotate_next_day_ex`）填写 | §2.1 规定 `vcp_engine` 不做任何 I/O，`scan` 不能读交易日历；notifier 对 `next_date == 0` 会自动省略“（适用于 MM-DD）” |
| D-T11-3 | `scan` 使用 `config.BACKTEST`（模块级默认回测参数）计算费用；签名不含 `bp` | §8 的 `scan(panel, t_idx, sp, rp, capital, names)` 没有 `bp` 参数 |
| D-T11-4 | `compact_list` 元素是 `(code, name, trigger, stop)` 四元组 | §4.7 只要求“一行简表（代码、触发价、止损价）”；notifier 的 `_compact_line` 原生支持元组 |
| D-T11-5 | `build_order` 用 `rp.TRIGGER_TICK`（0.01 元）既作触发价的加价，也作止损价“低点 − 0.01”的一档最小价位；断言失败抛 `AssertionError` | §9 只配置了一个 0.01 元的最小价位参数；约束在 `detect_vcp` 的合法输入下必然成立（C ≤ pivot ≤ C/0.94、止损夹在 4–8%），断言用于兜底发现编程/数据错误 |
| D-T11-6 | `build_order` 在 `EXCLUDE_UNAFFORDABLE` 判断之前先做价格约束断言；0 股时 `ref_loss = 0.0`、`ref_shares` 仍为 0 | §4.5 的顺序；0 股候选仍要输出 `one_lot_risk`（推送“参考 0 股（1 手止损亏损约 X 元）”） |
| D-T11-7 | 漏斗的“趋势”一级定义为 `eligible & ma_trend & range_52w & rs_pct ≥ RS_MIN_PCT`（不含流动性/干净/收缩） | §4.3 把 RS 与趋势放在同一个 `trend` 表达式里；这样 `prefilter ⊆ trend ⊆ eligible` 恒成立，漏斗单调不增 |
| D-T11-8 | `_MA50_SLOPE_BARS = 10` 作为模块常量 | §4.2 写死“MA50 斜率 = MA50_t / MA50_{t−10} − 1（只用于展示）”，§9 参数表没有单列该项 |
| D-T11-9 | `regime.metrics["breadth"]` 由 `scan` 现算（`#(C > MA50) / #E_t`） | notifier 的标题行显示“宽度 xx%”；T13 接入 `market_regime` 时会提供同名字段 |

## 5. 尚未解决 / 注意事项

1. `scan` 每次都对整个面板调 `compute_features`（实盘 400 根 × 3,400 只约 1–2 秒，见 T09 基准）；T13 接入闸门后会把特征与影子交易复用一次，届时需要保持 `scan` 与 `backtest` 共用同一份 `Features`。
2. T11 的测试用分段线性价格路径 + 0.5% 影线构造 VCP 合成面板（`_vcp_panel`）；真实库上的 Parity（`scan(load_panel(400, D))` 与回测 D 日信号完全相同）属于 T12 的验收项。
3. `build_order` 的断言对极端 `atr20_q`（远大于价格）会因 `stop ≤ down_next` 报错；正常数据下 `atr20_q ≤ 0.05×close`，不会触发。
4. 推送中的“优先”标记由 notifier 按 `PRIORITY_N`（前 3 个）生成，`scan` 只负责按评分排好序。
5. `scan` 对每个通过预筛的股票在循环内调用 `np.asarray(panel.xxx)` 切片（视图，不复制）；真实面板上预筛通过的股票通常只有几十只，耗时可忽略。

- **价格换算**：`scale = 1 / G_t`，`pivot_q = pivot × scale`、`low_q = last_low × scale`；`trigger = floor_tick(pivot_q) + TRIGGER_TICK(0.01)`；`buy_limit = min(floor_tick(trigger × BUY_LIMIT_MULT), 涨停价)`；止损 `max(floor_tick(low_q) − 0.01, floor_tick(trigger − ATR_STOP_MULT × atr20_q))` 再夹到 `[4%, 8%]`；输出前 `round(…, 2)` 去掉浮点噪声，内部一律用整数分比较（`_cents`）。
- **ATR 尺度**：`scan` 传 `atr20_q = feats.atr20_pct[t, j] × close_raw / 100`（t 日实际价格尺度，与 T09 交付说明中的约定一致）。
- **参考股数**：风险预算 `equity × RISK_PCT × mult` 按 `loss(n) = n×(buy−stop) + roundtrip_cost(buy, stop, n, date)` 向下取整到 100 股；1 手兜底上限 `equity × ONE_LOT_RISK_CAP × mult`；`MAX_POSITION_PCT` 上限；现金按 `shares × buy_limit + trade_cost(shares × buy_limit, "buy", date)` 检查；`mult ≤ 0` 或止损距离 ≤ 0 时直接 0 股。
- **`scan`**：`compute_features` → `prefilter[t]` → 对通过预筛的股票取最后 `VCP_WINDOW` 根做 `detect_vcp_detail` → `build_order(..., regime_mult=regime.mult)`；漏斗 `eligible → trend → prefilter → vcp → order`（`trend = eligible & ma_trend & range_52w & rs_pct ≥ RS_MIN_PCT`，单调不增）；候选按评分降序（并列按代码升序），`compact_list` 为 `TOP_N` 之后最多 `COMPACT_N` 个 `(code, name, trigger, stop)`；`rejects` 带 `code / name / rs_pct / reason`，按 `rs_pct` 降序（空仓日取前 3）。
- **闸门**：本任务固定 `RegimeState(date, mult=1.0, level="正常", reasons=[], metrics={"breadth": B_t})`，`B_t = #(C > MA50) / #E_t` 只用于推送展示；T13 会把它换成 `market_regime`。
- **候选指标**：`atr_ratio / vol_ratio / ma200_slope（MA_SLOW_RISING_BARS 日）/ ma50_slope（10 日）/ pivot_dist = (C − pivot) / pivot`，键名与 `notifier._metric_lines` 的约定一致。
