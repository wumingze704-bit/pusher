# T07 每日增量更新 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过**（`tests/test_daily_update.py` 14 passed；真实规模冒烟 138.2MB）
- 依据：DESIGN_SPEC §3.5、§3.3、§3.1；TASKS T07

## 1. 验收结果

| 验收项（mock 两个数据源，临时目录） | 结果 | 证据 |
| --- | --- | --- |
| 正常追加 1 天；同一天重复运行时行数不变 | ✅ | `test_daily_update_appends_one_day_and_is_idempotent`（写入 3 行、库 51 行；再次运行 `rows_added=0`、警告含“已更新”、行数不变）、`test_daily_update_force_rerun_keeps_single_row_per_key`（`force=True` 按主键覆盖，行数不变） |
| 库中缺 2 个交易日 → 先用 BaoStock 回补这几天，再追加今天 | ✅ | `test_daily_update_backfills_market_gap_then_appends_today`（缺 3 天：回补 `[最大日期+1, 上一交易日]`、`repaired == 代码列表`、回补后再做除权检测） |
| 单只股票复牌 → 只对该股票调用回补 | ✅ | `test_daily_update_refills_single_stock_gap`（只对 600002 请求 `[PREV, PREV]`、`resumed=[600002]`）、`test_daily_update_ignores_suspended_stock_without_filling`（只返回停牌记录 → 不写入、不进 resumed） |
| 1 只股票 preclose ≠ 最后收盘价 → 出现在 `ex_events` 中，`load_panel` 的复权结果正确 | ✅ | `test_daily_update_detects_ex_event_and_panel_stays_continuous`（10 转 10：`ex_events=[(600000, 2.0)]`、`panel.g=2.0`、后复权 11.70 连续、`P^h/G = 5.85` 实际价） |
| r = 0.9 → 进入 pending_verify | ✅ | `test_daily_update_ratio_out_of_range_goes_to_pending_verify`（`r≈0.90` → 只用 BaoStock 重拉该股最近 30 根 K 线、`state.pending_verify` 清空）、`test_daily_update_pending_verify_keeps_failed_codes`、`test_pending_verify_caps_at_50_per_run`（每次最多 50 只） |
| 超过 1,250 天的数据被删除，删除后剩余行的 G 不变 | ✅ | `test_daily_update_prunes_old_rows_and_keeps_g_bitwise`（`RETENTION_BARS=10`：删除 `< DAYS[7]` 的行，`g/open/high/low/close/close_raw/preclose_raw/lim/traded` 逐位相等，`g_base` 更新为 2.0） |
| live：对全量真实库执行一次每日更新，`ru_maxrss ≤ 400MB` | ⚠ 真实规模（东财快照被限流，用合成快照）138.2MB | `reports/T07_scale.json`：真实全量库（396 万行 / 71.8MB）跑 `daily_update(20261225)` → 3,184 只、写入 3,184 行、删除过期行后 3,962,317 行、**RSS 138.2MB**、14.8 秒。东财接口本机 IP 被 push2 限流（`Push2RateLimitError`），`source="em"` 的 live 待 T18；`source="bs"` 全市场补跑约需 2 小时，由 T08/T17 的 catchup 与 T18 覆盖 |
| 额外 | ✅ | `test_daily_update_snapshot_integrity_error_does_not_write`（校验失败不写库、state 不变）、`test_daily_update_bs_source_fills_today`（`source="bs"` 不调用东财）、`test_daily_update_rejects_unknown_source`、`test_last_rows_before_excludes_today` |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T07 部分） | `daily_update(today, source="em"\|"bs", force=False)`、`UpdateReport` 填充、`_today_rows`、`_active_codes`、`_market_gap_rows`、`_single_gap_rows`、`_detect_ex_events`、`_last_rows_with_gaps`、`_verify_pending`、`_merge_new_rows`、`_prune_daily`（`_prune_scan / _prune_account`）、`_retention_start`、`_already_updated`；`last_rows(before=None)` 改为流式 |
| `data_manager.py`（基础设施，T05 一并修复） | `_iter_file_batches`（65536 行/批、单线程）、`_release_arrow_memory`、`_oldest_date`（行组统计）、`_merge_group_streams / _merge_code_rows`（按 (code, date) 逐日归并） |
| `tests/test_daily_update.py` | 14 个 mock 测试 |
| `reports/T07_scale.json` | 真实规模冒烟结果 |

## 3. 实现要点（§3.5 的 8 步）

1. `state.last_update_date == today` 且没有 `force` → `_already_updated`：读今天已有行数，`rows_added=0`，警告“已更新，跳过”。
2. 取今天数据：`em` → `fetch_snapshot_em` + `validate_snapshot`（致命问题抛 `DataIntegrityError`，不写库）；`bs` → `fetch_bars_baostock(全部活跃代码, today, today)`。`normalize_bars` 转 SCHEMA。
3. 全市场缺口：`last_rows(before=today)` 的最大日期 < `prev_open(today)` → 回补 `[最大日期+1, 上一交易日]`，记入 `repaired`。
4. 单只缺口：今天有成交且库中最后日期 < 上一交易日 → 逐只回补 `[最后日期+1, 上一交易日]`；只返回停牌记录视为正常停牌；记入 `resumed`。
5. 除权检测：用“回补后的最后收盘价”（`_last_rows_with_gaps`）与今日 `preclose` 比较，相差 ≥ 1 分 → `ex_events=[(code, r)]`；`r ∉ [0.999, 11]` → 进 `pending_verify`。
6. 写入：`_merge_new_rows` 把今日行 + 缺口行 + 校正行按主键流式并入（`_merge_streams`，新数据优先）；随后 `_prune_daily(倒数第 RETENTION_BARS 个交易日)`：**先**用行组流式扫描算出删除后每只股票的新 `g_base` 并写 `g_base.parquet`，再原子替换过滤后的 `daily.parquet`。
7. `pending_verify`：与本次新发现的合并去重，最多 50 只，用 BaoStock 重拉最近 30 根 K 线覆盖入库；取数失败/无数据保留在列表中并记警告。更新 `state`（`last_update_date / last_source / pending_verify`）。
8. 返回 `UpdateReport(date, source, rows_added=今日行数, n_stocks=今日代码数, ex_events, resumed, repaired, warnings)`。

内存：`last_rows` 按 65536 行小批单线程流式读（只保留每只股票最后一行的 3 个整数），`_merge_streams` 与 `_prune_scan` 都是流式；重活后调用 `pa.default_memory_pool().release_unused()` 把 Arrow 内存池还给系统。真实规模实测 RSS 从 433MB 降到 **138.2MB**。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T07-1 | `UpdateReport.rows_added` = 今日写入行数；`n_stocks` = 今日代码数；缺口回补的行数与代码分别体现在 `repaired / resumed / warnings` | §8 的字段没有单独的缺口计数；notifier 的“更新 X 只”取 `n_stocks` |
| D-T07-2 | 写入/删除改为**流式**（`_merge_streams` + `_prune_scan`），不再按 §3.5 “pyarrow Table 操作，峰值约全表 2 倍（380MB）”整表处理 | 实测整表 2 倍会到 430MB 以上，超过 T07 的 `ru_maxrss ≤ 400MB` 验收；流式后为 138MB，结果相同（主键唯一、按 (code, date) 升序） |
| D-T07-3 | `g_base` 先写、`daily.parquet` 后替换（两步之间若崩溃，`g_base` 会比数据“提前”，需要人工按 `daily.parquet` 重算） | §3.5 明确要求“删除前先更新 g_base”；这样正常路径下剩余行的 G 与删除前逐位一致 |
| D-T07-4 | `last_rows(before=today)` 只统计 `date < today` 的行；除权检测用“回补缺口后的最后收盘价” | 同一天 `--force` 重跑与“先回补、再检测”才符合 §3.5 第 3–5 步的语义（否则会把刚补上的缺口日误判为除权） |
| D-T07-5 | `source="bs"` 时不做快照校验（只检查非空），并在警告里写“数据源：BaoStock 补跑” | 快照校验（行数/旧数据/涨跌幅）只针对东财快照；§3.6 的 catchup 推送里注明数据源 |
| D-T07-6 | `pending_verify` 重拉区间取 `[today − 90 自然日, today]` 后保留最近 30 根 | §3.3 写“重拉最近 30 根 K 线”；自然日回看 90 天 ≈ 60 个交易日，足以覆盖 30 根并容忍长假 |
| D-T07-7 | `last_rows` 增加可选参数 `before`（默认 None，向后兼容） | 每日更新只用“今天之前”的最后一行来判断缺口与除权 |

## 5. 尚未解决 / 注意事项

1. 东财快照在本机被 push2 限流，`daily_update(source="em")` 的 live 运行待东京服务器（T18）；真实规模冒烟用合成快照（延续最后收盘价）跑了完整代码路径。
2. `source="bs"` 全市场补跑需要约 3,300 次 BaoStock 请求（本机约 2 小时），由 T08 的 catchup 与 T18 覆盖；失败代码不会回滚已写入的其他代码（每个代码独立 upsert）。
3. 每日更新会对 `daily.parquet` 做两次原子替换（并入 + 删除过期数据），磁盘瞬时占用约 2 倍文件（原文件 + `.tmp` + `.bak`）。
4. `_prune_daily` 判断“最早日期 ≥ 保留起点”时读行组统计信息（`date` 列有 min/max 统计）；若将来改写入参数导致统计缺失，会退回全量扫描（仍正确）。
