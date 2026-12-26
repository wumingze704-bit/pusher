# T09 A 股规则工具与向量化特征 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_vcp_rules.py` 21 passed；`tests/test_vcp_features.py` 10 passed + 1 perf）
- 依据：DESIGN_SPEC §4.0–§4.3；TASKS T09

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 涨跌停价表驱动：10.05→11.06、9.99→10.99、1.01→1.11、跌停 10.05→9.05 | ✅ | `test_limit_price_table`（另含 1000/1234 与通用公式 `(c×11+5)//10`、`(c×9+5)//10` 对照） |
| 费用：3,000 元佣金 5 元；30,000 元佣金 5.40 元；印花税 20230825=10 元、20230828=5 元；过户费 20220428≠20220429 | ✅ | `test_commission_minimum_and_rate`（5.03 = 5 + 0.03；5.70 = 5.40 + 0.30）、`test_stamp_duty_schedule_boundary`、`test_transfer_fee_schedule_boundary` |
| `roundtrip_cost`：2024 年 15 元买/卖 100 股 = 10.78 元 | ✅ | `test_roundtrip_cost_2024_one_lot_at_15` |
| `rolling_sum` 与朴素循环一致；不同长度数组上同窗口逐位相等 | ✅ | `test_rolling_sum_matches_naive_loop`（窗口 1/2/5/20/60，`np.array_equal`）、`test_rolling_sum_bitwise_equal_across_lengths`（截到 7/8/40/119） |
| **R6**：随机 50 个 (股票, t)，完整面板 vs 截断面板特征与 prefilter 完全相等 | ✅ | `test_r6_truncation_invariance_50_cells`（12 只 × 330 天随机游走，逐位比较 8 个 float 指标 + 6 个 bool 掩码 + 整行 prefilter） |
| **R9**：D 日之后投毒，D 日及之前特征与 prefilter 完全相等 | ✅ | `test_r9_poison_after_d_keeps_prefix`（D=250，先断言投毒确实改变了未来，再逐位比较前缀） |
| RS 百分位只在 t 日合格股票中排名；ST 不参与；并列取平均名次 | ✅ | `test_rs_percentile_ranks_only_eligible_ties_average`（收益 100%/50%/50%/0% → 100/62.5/62.5/25；两只 ST 剔除后 100/50；全部停牌 → NaN） |
| 3,400 × 1,250 float32：耗时 < 20 秒、内存增量 < 200MB | ✅ | `test_perf_compute_features_market_panel`：**7.54 秒**、RSS 增量 **142.0MB**（`reports/T09_feature_bench.json`） |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py`（T09 部分） | `limit_up_cents / limit_down_cents / floor_tick / ceil_tick / trade_cost / roundtrip_cost`；N1 滚动 `rolling_sum / rolling_max / rolling_min`；`Features`、`compute_features`、`prefilter`；内部 `_rolling_mean / _atr_pct / _atr_ratio / _rs_raw / _rs_percentile / _ma_trend / _true_range / _vol_ratio / _eligible / _traded_all / _yizi_clean / _range_52w / _liquidity / _rate_at` |
| `tests/helpers.py` | `make_panel(close, ...)`（由简单价格序列构造 `Panel`，其余字段可覆盖）、`truncate_panel(panel, t)`、`poison_panel(panel, d, seed)`、`random_walk_panel(...)`、`synth_dates(...)`、`rss_mb()`（Linux `/proc/self/statm`、Windows psapi、其他 `ru_maxrss`） |
| `tests/test_vcp_rules.py` | 21 个测试：涨跌停、最小价位、费用、滚动函数 |
| `tests/test_vcp_features.py` | 10 个测试：特征数值对照、预热期、合格股票、clean、52 周/流动性阈值、RS 排名、R6、R9 + 1 个 perf |
| `docs/TASKS.md` | T09 状态与验收勾选 |

## 3. Features 字段（T10–T14 的输入契约）

`Features` 全部为 `(T, N)` 数组，行/列顺序与 `panel.dates` / `panel.codes` 一致：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `dates`, `codes` | int32 (T,) / (N,) | 与面板一致 |
| `close` | float32 | 后复权收盘 `P^h`（直接引用 `panel.close`，不复制） |
| `ma50`, `ma200` | float32 | 50 / 200 日均线（`rolling_sum / n`） |
| `atr_ratio` | float32 | `ATR10 / ATR50`（§4.2 的 SMA 口径，不用 Wilder） |
| `atr20_pct`, `atr50_pct` | float32 | `ATR20 / C`、`ATR50 / C`；`atr20_q = atr20_pct × close_raw / 100`（§4.5） |
| `rs_pct` | float32 | 当日合格股票中的百分位 0–100（平均名次 / 合格数 × 100） |
| `vol_ratio` | float32 | `mean(V[5]) / mean(V[50])` |
| `eligible` | bool | §4.2 的 `E_t`：主板、非 ST、`listed_days ≥ MIN_LISTED_BARS`、当日有成交 |
| `traded_60` | bool | 近 `SUSPEND_LOOKBACK`(60) 日全部有成交 |
| `clean` | bool | 近 `YIZI_LOOKBACK`(20) 日没有一字涨停/跌停（`lim` bit0/bit1） |
| `ma_trend` | bool | `C > MA50 > MA150 > MA200` 且 `MA200` 相对 `MA_SLOW_RISING_BARS` 日前上升 |
| `range_52w` | bool | `C ≥ LOW_52W_MULT·L240` 且 `C ≥ HIGH_52W_MULT·H240` |
| `liquid` | bool | 20 日平均成交额 ≥ `MIN_AVG_AMOUNT_20`、20 日最小成交额 ≥ `MIN_DAY_AMOUNT_20`、`close_raw ≥ MIN_PRICE` |

`prefilter = eligible & traded_60 & ma_trend & range_52w & liquid & clean & (rs_pct ≥ RS_MIN_PCT) & (atr_ratio ≤ ATR_RATIO_MAX) & (vol_ratio ≤ VOL_RATIO_MAX)`。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T09-1 | `Features` 不逐项保存 §4.2 的所有指标：MA150、MA200/50 斜率、52 周高低点、20 日成交额等在 `compute_features` 里按 `sp` 折叠成布尔掩码（`ma_trend / range_52w / liquid`）；保留原始值的只有 `ma50 / ma200 / atr_ratio / atr20_pct / atr50_pct / rs_pct / vol_ratio` | §3.8 内存预算与 T09 的“内存增量 < 200MB”要求：14 个 float32 数组就已是 238MB。§4.12 敏感性检验会调的 `ATR_RATIO_MAX / VOL_RATIO_MAX / RS_MIN_PCT` 都仍是 prefilter 现算的原始值；被折叠的门槛（MA 周期、52 周倍数、成交额阈值）不在敏感性列表里 |
| D-T09-2 | 两个窗口常量放模块级：`_AMOUNT_WINDOW = 20`（Amt20 / AmtMin20）、`ATR_STOP_WINDOW = 20`（§4.5 的 `atr20_q`） | §9 参数表没有单列这两个窗口；未改动 T01 的 `config.py`，如需调参可在 T11 前移到 config |
| D-T09-3 | RS 百分位口径 = `平均名次 / 当日合格数 × 100`（与 `pandas.rank(method="average", pct=True) × 100` 一致） | §4.2 只写“百分位 × 100”，未给公式；该口径下最高分为 100、最低分为 100/N，`RS_MIN_PCT=70` 的含意在 §4.7 评分里保持一致 |
| D-T09-4 | `MA200 斜率 > 0` 用 `ma200[t] > ma200[t−20]` 直接比较，不做除法 | 与 `ma200_t / ma200_{t-20} − 1 > 0` 等价（价格为正），避免除零与 float32 噪声；T11 展示斜率时用已存的 `ma200` 现算 `ma200_t / ma200_{t-20} − 1` |
| D-T09-5 | `vcp_engine` 内部复制了一份主板前缀常量 `_MAIN_BOARD_PREFIXES`，没有导入 `data_manager.is_main_board` | 避免循环导入：T04/T07 需要使用 `vcp_engine` 的涨跌停与费用函数（data_manager → vcp_engine） |
| D-T09-6 | `floor_tick / ceil_tick` 在调用时读取 `config.RISK.TICK_EPS`（不是导入期快照）；`trade_cost` 的 `side` 接受大小写、拒绝非 buy/sell，`amount=0` 返回 0 | N4 与 T01 D2 的约定；测试通过 `dataclasses.replace` 临时改参数验证读取是动态的 |
| D-T09-7 | 滚动函数对 `w=1`、`arr.ndim==1/2`、`T<w` 有显式分支，NaN 参与窗口时结果为 NaN | §4.0 N1 + “窗口内数据不足时结果为 NaN，NaN 参与的比较一律为 False” |

## 5. 尚未解决 / 注意事项

1. `Features` 里的 `close` 与 `panel.close` 是同一块内存；调用方若就地修改 `panel.close` 会同时影响特征。T10–T14 只读使用。
2. 内存基准测的是“当前进程工作集 RSS 的增量”（Linux `/proc/self/statm`、Windows `GetProcessMemoryInfo.WorkingSetSize`），不是 `ru_maxrss`；服务器（Linux）上运行 perf 测试会使用 `/proc` 口径。
3. `rs_pct` 需要 240 日窗口，前 240 行为 NaN；`traded_60` 前 59 行为 False；`ma200` 前 199 行为 NaN（均有测试）。
4. T11 生成推送卡片所需的 `metrics` 键（`atr_ratio / vol_ratio / ma200_slope / ma50_slope / pivot_dist`）由 T11 约定，见 `notifier.py` 模块 docstring。
