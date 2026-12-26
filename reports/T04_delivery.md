# T04 复权推导与 `load_panel` —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_load_panel.py` 16 passed）
- 依据：DESIGN_SPEC §3.3、§3.7；TASKS T04

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 10 转 10（preclose = 前收盘 / 2）→ 后复权序列连续，第 5 天 G 变为 2 倍 | ✅ | `test_compute_g_share_split_doubles_g`（G=[1,1,1,1,2,2]、后复权 10.00→10.20）、`test_load_panel_share_split_post_adjusted_continuous_and_dtypes`（G=[1,1,1,1,2,2,2,2]、high 10.30 / low 9.96、V^h 减半） |
| 每股派现 0.5 元：前复权价与手工计算一致 | ✅ | `test_compute_g_cash_dividend_matches_manual`（g[4] == 1000/950 逐位相等；第 4 天前复权 9.50 = 10.00−0.5）、`test_load_panel_cash_dividend_forward_adjusted_price_matches_manual` |
| 停牌 3 天后复牌：G 不变、`traded` 正确 | ✅ | `test_load_panel_suspension_fills_price_and_keeps_g`（traded=[T,T,F,F,F,T]、价格前值填充、volume/amount=0、lim=0、is_st 沿用、close_raw 沿用） |
| **锚点一致**：`n_bars=400` 与 `None` 重叠区间逐位相等 | ✅ | `test_load_panel_anchor_consistency_bitwise`（430 天 × 3 只、含 10 转 10 与停牌；13 个字段 `np.array_equal`；另验证 `end_date` 截断与 400 根面板一致） |
| **删除过期数据**：删除最早 200 天后更新 g_base，剩余行 G 逐位相等 | ✅ | `test_prune_with_gbase_keeps_g_bitwise`（`np.array_equal(g_after.g, g_before.g[cut:])`；反向验证：g_base 归 1 则 G 从头开始，说明固定锚点必需） |
| `lim` 各个位与按整数分手工判断一致；`r < 0.999` 异常会被记录 | ✅ | `test_load_panel_lim_bits_match_manual_cents`（6 种情形 → [21, 20, 16, 10, 8, 0]，与独立的手工整数分函数逐位对照）；`test_load_panel_logs_ratio_anomalies`（r=0.952 与 r=200 两个代码出现在 WARNING 日志）、`test_find_g_anomalies_flags_bad_ratios_only` |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T04 部分） | `compute_g(codes, close, preclose, g_base)`、`find_g_anomalies(codes, close, preclose)`、`load_panel(n_bars=None, end_date=None)`；内部 `_code_runs / _gbase_array / _ex_ratios / _lim_bits / _fill_forward / _panel_dates / _listed_days_matrix / _panel_listed_days` |
| `tests/test_load_panel.py` | 16 个测试：compute_g 5 个 + load_panel 11 个（复权、停牌、字段 dtype、锚点、删除、lim、异常日志、listed_days、无日历、错误分支） |
| `docs/TASKS.md` | T04 状态与验收勾选 |

## 3. 实现要点

- **G 的计算**（§3.3）：先读全历史 `code, date, close, preclose` 四列（列裁剪），每组内 `seg[0] = g_base` 后用 `np.cumprod` 逐时间顺序累乘（`G_0 = g_base`，`G_s = G_{s-1} × close_{s-1}/preclose_s`），再按目标日期过滤；`preclose ≤ 0` 或缺失取 `r = 1`，不做任何调整。
- **日期轴**：交易日历缓存中的交易日与数据自身日期的并集（`end_date` 之前），`n_bars` 取最后 N 个；没有 `calendar.parquet` 时退回数据日期并记录警告（不联网，`get_calendar` 由调用方负责）。
- **宽表**：`np.searchsorted(dates)` / `np.searchsorted(codes)` 直接赋值，不用 `pivot_table`；价格 `raw × G / 100`（float64 计算后转 float32），成交量 `volume / G`，`close_raw / preclose_raw` 为不复权整数分，`lim` 用整数分判断（§4.1 公式），`traded` 为“有行”。
- **停牌填充**：只有 `traded=True` 的行写入；随后对价格、`g`、`close_raw`、`preclose_raw`、`is_st` 做前值填充（`volume / amount / lim` 保持 0、`traded=False`）。股票上市前的行保持 NaN（不参与任何特征）。
- **listed_days**：交易日轴上 `[ipo_date, date]` 的交易日数（int16，上限 32767），因此与 `load_panel` 的加载长度无关（R6 / Parity 成立）。缺 `ipo_date` 时保守地以库中第一根 K 线为上市日。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T04-1 | `g_base` 参数接受 dict / Series / 带 `code, g_base` 列的 DataFrame / 与行等长的数组 / 标量 / None（缺省 1.0） | §8 未规定 `compute_g` 的 `g_base` 形态；宽表与长表调用都方便，内部只在每组第一行取值 |
| D-T04-2 | `load_panel` 的日期轴 = 日历交易日 ∪ 数据日期（而不是只用日历日期） | 若数据里有日历没有的日期，只取日历会丢数据；并集在正常情况下与“日历日期”完全相同（`test_load_panel_share_split_...` 断言日历多出的 3 天不会出现在面板里） |
| D-T04-3 | `codes` 只包含窗口内有行情的股票（不是全库代码） | 长期停牌/早已退市的代码在窗口内没有数据，保留会白白占用 N 列；共享代码的数值不受影响，Parity 仍逐位成立（不可交易代码的 `traded=False`，不参与 RS / 宽度） |
| D-T04-4 | `r` 异常（`< 0.999` 或 `> 11`）只在 `load_panel` 里记录 WARNING 日志，并通过 `find_g_anomalies` 暴露明细；`pending_verify` 的写入留给 T07 | T04 的输出契约（`Panel`）没有警告字段；T07 的 `daily_update` 会直接调用 `find_g_anomalies` 加入 `pending_verify` |
| D-T04-5 | `lim` 的“最高触及涨停”用 `high ≥ 涨停价` 判断；`preclose ≤ 0` 的行 `lim = 0` | 与 §4.1 的等式判断等价（有效行情不会超过涨停价），并对缺失前收盘的脏数据更宽容 |
| D-T04-6 | 前复权/后复权计算没有引入 `vcp_engine` 的 `limit_up_cents`，`_lim_bits` 用向量化整数公式（与 §4.1 相同） | `limit_up_cents` 是标量实现，向量化版本在同一公式上直接对数组运算；测试用 `vcp_engine.limit_up_cents / limit_down_cents` 逐行对照 |
| D-T04-7 | 上市前的行价格保持 NaN；退市/停牌后的行前值填充 | §3.7 要求“停牌日价格用前值填充”；未上市期间用 NaN 才能让 MA/RS 等指标自然为 NaN（§4.2“窗口内数据不足时结果为 NaN”） |

## 5. 尚未解决 / 注意事项

1. `load_panel` 需要两次读取 `daily.parquet`（全历史 4 列 + 区间内其余列），并用 `code/date` 逐行校验两次读取的对齐；若在加载过程中文件被改写会抛 `DataSourceError`（正常运行由文件锁保证）。全库 4.25M 行时实测内存见 T05/T07 的验收。
2. 没有 `meta.parquet` 时 `listed_days` 退化为“库中第一根 K 线起算”（保守），生产环境每日都会刷新 `meta`，不受影响。
3. `load_panel` 的 `listed_days` 依赖日历覆盖到 `ipo_date`：日历覆盖约 7 年（`_CALENDAR_HISTORY_DAYS = 2555`），更早上市的老股按日历首日计（面板起点处仍有 400+ 天，满足 250 天门槛）。
4. 真实的复权准确性验证（与 BaoStock `adjustflag=2` 比较、跨源核对）属于 T05 的 live 验收项，本次未在真实库上执行。
