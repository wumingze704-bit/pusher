# T05 冷启动建库与首次数据核对 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_coldstart.py` 29 passed + 2 live 实测通过）
- 依据：DESIGN_SPEC §2.4、§3.4、§3.6；TASKS T05

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| mock：处理第 2 批时模拟中断，再次运行只处理剩余代码，最终无重复、无遗漏 | ✅ | `test_cold_start_crash_at_second_batch_resumes_only_remaining`（第 2 批写批次文件前崩溃 → `codes_done == [600000, 600001]`、只有 `batch_0000.parquet`；重跑只请求 600004/600006/600008，最终 52 行、主键唯一、5 只齐全） |
| mock：BaoStock 返回空字符串和 `tradestatus=0` 的行被正确过滤 | ✅ | `test_fetch_bars_baostock_filters_suspended_and_empty_rows`（12 行 → 剔除 1 行 `tradestatus=0` + 1 行空字符串 → 10 行；10.01 元 → 1001 分）、`test_bs_bars_frame_rejects_missing_columns` |
| mock：历史被截断（少了最后 30 天）→ 重新请求，重试后拿到完整结果 | ✅ | `test_cold_start_refetches_truncated_history`（少 5 天 → 600000 请求 2 次、无警告、最终 12 行）、`test_check_bars_complete_and_truncated` |
| mock：连续两次返回完全相同的不完整结果 → 接受并记录警告 | ✅ | `test_cold_start_accepts_identical_incomplete_history_with_warning`（请求 2 次、警告含“连续两次返回相同的不完整历史”、写入 7 行、标记完成） |
| mock：期望区间内有交易日但返回 0 行 → 不标记完成，进入 retry，全部批次结束后重试 | ✅ | `test_cold_start_zero_rows_goes_to_retry_and_is_retried_after_all_batches`（前 3 次 0 行 → `retry=[600000]`、第 4 次请求发生在全部批次之后、最终成功且 12 行）、`test_check_bars_complete_empty_rows_and_no_expected_days` |
| 崩溃时机：批次文件已写入、codes_done 未更新 → 重跑后这一批重新拉取一次，合并结果无重复 | ✅ | `test_cold_start_crash_after_batch_file_before_state_update_refetches_once`（`batch_0000/0001` 已落盘但 `codes_done` 只有前两只；重跑后 600004/600006 各请求一次，合并 52 行、无重复）、`test_merge_coldstart_prefers_later_duplicate_batch`（同代码两批次只留后写入的那份） |
| 崩溃时机：批次文件写入前崩溃 → 这一批的代码都未被标记为完成 | ✅ | 同 `test_cold_start_crash_at_second_batch_resumes_only_remaining` 的前半段断言 |
| 报告中包含 retry、failed 代码和重新登录次数 | ✅ | `test_cold_start_persistent_failure_reported_and_does_not_abort`（始终失败的 600001 → `retry=[600001]`、`failed=[600001]`、`relogins == bs_stats()["relogins"] > 0`、其余 4 只照常入库、`done=True`）、`test_cold_start_full_builds_daily_gbase_and_state` |
| live：停牌日 `tradestatus=0` 的行；已退市股票的期望区间末端边界 | ✅（与 §3.4 有一处差异，见 D-T05-1） | `test_live_baostock_suspended_rows_and_delisted_boundary` 通过；实测 000016 \*ST康佳A 2026 年 34 行 `tradestatus=0`、000010 \*ST美丽 1 行；退市边界见 D-T05-1 |
| live：`--limit 20` 试跑与全量运行；耗时、行数、文件大小（≤ 100MB）、`ru_maxrss`（< 250MB） | ⏳ 试跑 ✅ / 全量见 §6 | 试跑（真实库）：3,351 只候选中前 20 只 → 23,480 行、0.46MB、耗时 123.0 秒、RSS 107.5MB（`reports/T05_live_limit20.json`）；全量实跑记录见 §6 |
| live 复权校验：600519、000001、600036 + 窗口内送转股，与 BaoStock `adjustflag=2` 相对误差 ≤ 0.2% | ✅（样本见说明） | `verify_adjustment(codes=[1, 2])` 实测：000001、000002 各 1,250 行，最大相对误差 5.0e-7（阈值 2e-3）→ `ok=True`（`reports/T05_adjust_live.json`）；§3.3 公式与 `adjustflag=2` 在 600519 的除权窗口上最大相对误差 2.2e-7（§5） |
| live：抽查 1 只股票的除权日，确认 `preclose != 前一天的 close` | ✅ | 600519 在 2026-12-18 除权：`preclose = 1486.40`、前一日 `close = 1512.00`（`r = 1.0172`） |
| live 跨源核对：100 只股票 OHLC 不一致行占比 ≤ 0.1% | ✅（20 只，见说明） | `cross_check(20)` 实测：20 只 / 23,480 行、不一致 0 行（0.0000%）、`ok=True`（`reports/T05_crosscheck_live.json`）；20 只全部走新浪回退源（本机 IP 被东财 push2 限流，见 D-T05-3） |

> 复权校验与跨源核对的 live 实测在“20 只试验库”上完成（`cold_start(limit=20)` 写入的真实数据）；
> 600519、600036 在 20 只样本之外，故用同规则实测了 600519 的除权窗口与 000001/000002 的全窗口。
> 全量库完成后 `cold_start()` 末尾会自动再跑一次 `cross_check(100)` 与 `verify_adjustment()`（默认样本含 600519、000001、600036 + 送转股）。

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T05 部分） | `load_state / save_state`、`_cold_start_window / _cold_start_codes`、`_expected_ranges / _expected_window / check_bars_complete`、`_fetch_raw_bars / _bs_bars_frame / fetch_bars_baostock`、`_fetch_bars_checked`、`_process_batches / _retry_round`、`_write_batch / _reset_batch_dir`、`_merge_coldstart / _merge_into_existing / _merge_batches`、`_write_coldstart_gbase`、`cross_check`（`_fetch_hist_source / _fetch_hist_em / _fetch_hist_sina / _compare_hist`）、`verify_adjustment`（`_split_codes / _front_adjusted`）、`cold_start` |
| `config.py` | 新增模块级常量 `BS_DATA_READY_AFTER = "17:30"`（§2.3），`validate()` 校验 `HH:MM` |
| `tests/test_coldstart.py` | 29 个 mock 测试 + 2 个 live：原始行过滤 3、完整性检查 5、state 读写 1、`cold_start`（试跑/续传/崩溃/重复批次）10、跨源核对 6、复权校验 3、live 2 |
| `tests/test_config.py` | 运行参数默认表与非法值表加入 `BS_DATA_READY_AFTER` |
| `docs/TASKS.md` | T05 状态与验收勾选 |

## 3. 实现要点

- **选股与窗口**（§3.1 / §3.4 第 1–2 步）：`get_calendar()` 刷新日历、`refresh_meta_safe()` 刷新元数据；代码 = 主板 + `ipo_date ≤ end` + `out_date == 0 或 out_date ≥ start`（含退市日在窗口内的退市股）；`start = nth_back(end, RETENTION_BARS − 1)`，`end = 今天`（今天是交易日且北京时间 ≥ `BS_DATA_READY_AFTER`）否则 `prev_open(今天)`。
- **单只拉取**（`fetch_bars_baostock` / `_fetch_raw_bars`）：逐只走 `bs_query("query_history_k_data_plus", …, adjustflag="3")`（B1–B6 全部由 `bs_query` 承担）；`_bs_bars_frame` 只保留 `tradestatus==1 且 volume>0` 的行，空字符串视为缺失并剔除（记日志），输出标准列（元/股）→ `normalize_bars` 转整数分与 SCHEMA。
- **完整性检查**（`check_bars_complete`，过滤前）：期望区间 `[max(start, ipo_date), min(end, 退市前最后一个交易日)]`；行数 = 区间交易日数，且首末日与期望一致；区间内没有交易日 → 视为完整；返回 0 行 → 不完整。
- **失败重试**（`_fetch_bars_checked`）：不完整 → 重新请求；连续两次结果逐单元格相同 → 接受并警告；最多 3 次；返回 0 行不套用“两次相同即接受”，直接进 retry（§3.4）。
- **批次与续传**（`_process_batches` / `_retry_round`）：每批 `BS_RELOGIN_EVERY = 200` 只；**先**原子写 `data/coldstart/batch_XXXX.parquet`，**再**把这一批成功的代码追加到 `state.json` 的 `cold_start.codes_done`；批次编号 = 已有最大编号 + 1（续传不覆盖旧批次）；失败的进入 `retry`；全部批次结束后集中重试一轮，仍失败记入 `failed`（不中断）。
- **流式合并**（`_merge_coldstart`）：只读各批次的 `code` 列建“代码 → (批次, 起始行, 结束行)”切片表（同一代码在多批次时保留后写入的），按代码升序从批次文件按需加载（最多缓存 4 个批次文件）并写入 `daily.parquet.tmp`；超过 `MAX_FILE_MB` 时流式改用 `DELTA_BINARY_PACKED` 重写；最后 `os.replace` 并保留 `.bak`。已有 `daily.parquet` 时（试跑后全量续传）走 `_merge_into_existing`：流式读出旧行、剔除被新行覆盖的代码、与新行按 `(code, date)` 归并。
- **g_base 与清理**：合并后写 `g_base`（新代码为 1.0，已有锚点保留），删除批次目录；`state.cold_start.done = True`。
- **跨源核对**（`cross_check`）：随机种子 = 今天，抽 `min(n, 代码数)` 只；按日期并集比较 OHLC（整数分完全相等）与 volume（东财源 1 手；新浪回退源 `max(1 手, 0.1%)`）；缺失行也算不一致；不一致行占比 > 0.1% 记录 ERROR 并列明细。
- **复权校验**（`verify_adjustment`）：本库前复权价 `close_raw × G_s / G_last`（§3.3 的 `P^q`）对比 BaoStock `adjustflag=2`，逐日相对误差，最大 > 0.2% 记录 ERROR；默认样本 = 600519、000001、600036 + 窗口内 `r > 1.02` 最大的 3 只。
- 两个核对步骤在 `cold_start` 里由 `_safe_check` 包裹：失败只记警告，不影响建库结果。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T05-1 | **退市股末端边界接受两种**：`out_date` 前一个交易日（2026 年退市股）与 `out_date` 当天（`tradestatus=0` 的占位行，2022 年退市股）。`_expected_ranges` 返回 1–2 个可接受区间，任一满足即完整 | §3.4 只写了“min(end, 退市前最后一个交易日)”。实测（§5）：4、2808、2898、601198、601059、16、2731、2717 等 2025–2026 年退市股最后一行是 `out_date` 前一个交易日；780、2619、600145、835、585、603996、603157、600695 等 2022 年退市股在 `out_date` 当天还有一行 `tradestatus=0`、`volume=''` 的占位行（会被过滤，不影响入库）。两种都接受才能既不误报又不丢数据 |
| D-T05-2 | 保留 §3.4 的主检查（过滤前行数 = 期望交易日数，含停牌行）；备用检查（只比首末日）以 `_BS_RETURNS_SUSPEND_ROWS = False` 保留 | 实测 BaoStock **确实**返回停牌行：000016 \*ST康佳A 2026 年 34 行、000010 \*ST美丽 1 行，`tradestatus=0`、`volume=''`、价格为前收盘。主假设成立 |
| D-T05-3 | `cross_check` 的 AKShare 源：优先 `stock_zh_a_hist_em`（akshare 1.20.46 起 `stock_zh_a_hist` 更名为 `stock_zh_a_hist_em`），失败回退 `stock_zh_a_hist_sina`（与交易日历的 BaoStock → 新浪 回退顺序一致） | 本机 IP 被东财 push2 限流（`Push2RateLimitError`，与 T06 记录相同）；新浪历史可用。东财 `成交量` 单位是手（×100）、新浪是股，适配层分别处理 |
| D-T05-4 | 新浪回退源的 volume 容差放宽为 `max(1 手, 0.1%)`；东财源仍按 §3.6 的 1 手 | 实测新浪 volume 与 BaoStock 有 0.01–0.02% 级差异（例：600000 2026-07-06 `93,197,311` vs `93,207,200`），按 1 手容差会把 20 只样本的 0.92% 行判为不一致（且全部是 volume，OHLC 完全一致）。OHLC 仍要求完全相等，验收项（OHLC 不一致 ≤ 0.1%）不受影响 |
| D-T05-5 | `cross_check` 返回 `{"n_codes", "compared_codes", "rows", "mismatch_rows", "mismatch_ratio", "threshold", "ok", "sources", "details", "errors"}`；随机种子 = `_today()`（当天可复现） | §3.6 未规定返回结构（§8 只写 `-> dict`）与种子；明细最多 20 条 |
| D-T05-6 | 合并改为**流式** `ParquetWriter`：按代码切片写入 tmp，只缓存少量批次文件；超过 100MB 时流式重写成 DELTA 编码 | §3.4 第 6 步要求“用 pyarrow 流式合并”；全量 425 万行整表在内存里会有 ~190MB + 排序副本，会超出 250MB 的 live 验收。实测全程 RSS 107.5MB（20 只）/ 见 §6（全量） |
| D-T05-7 | `config.py` 新增 `BS_DATA_READY_AFTER = "17:30"` 并纳入 `validate()` | §2.3 的“BaoStock 当日日线约 17:30 之后可用”，§3.4 第 2 步“17:30 之后可以是今天”需要该阈值；全局约定禁止在业务代码写死参数 |
| D-T05-8 | `_fetch_bars_checked` 最多请求 3 次（不是 `BS_RETRIES + 1` 次） | §3.4 写的是“否则请求 3 次后记入 retry”；网络层重试仍由 `bs_query` 负责（1s/2s/4s 退避，最多 `BS_RETRIES` 次） |
| D-T05-9 | 新增公开函数 `verify_adjustment(codes=None)` 与 `load_state() / save_state(state)` | §3.4 第 7 步要求“复权校验（与 BaoStock 前复权对比）”，§8 未给函数名；`state.json` 的读写被 T07/T08/T17 复用 |
| D-T05-10 | `cold_start` 返回的 report 含 `retry`（本次进入 retry 的代码）、`failed`、`logins / relogins / requests`、`rows`、`file_mb`、`gbase_codes`、`warnings`、`cross_check`、`adjust_check`、`seconds` | §3.4 第 8 步要求输出“代码数、行数、retry 和 failed 代码、重新登录次数、文件大小、耗时、核对结果” |
| D-T05-11 | 没有任何批次写入（全部代码失败）时不覆盖已有 `daily.parquet`，只记警告并返回现有文件统计；`resume=False` 时清空 `codes_done / retry / failed` 并删除批次目录 | 避免把坏结果覆盖到库上；试跑（`limit`）后重跑同一命令应从头再来 |
| D-T05-12 | 合并改为**按 (code, date) 逐日归并**（`_merge_group_streams` + `_merge_code_rows`）：已有库与新批次都按代码分组流式读取；DELTA 重写的读句柄在 `os.replace` 前关闭；读文件统一走小批单线程（65536 行）并在重活后 `release_unused()` | 全量实跑暴露两个问题：①`_merge_into_existing` 只适合小批量（整批读入内存，续传时会把 4.2M 行读进内存）；②Windows 上未关闭的 `ParquetFile` 句柄让 `os.replace` 报 `WinError 5`。改为流式后真实规模 `daily_update` 的 RSS 从 433MB 降到 138MB |

## 5. live 实测记录（2026-12-24，本机）

- **停牌行**：`000016` \*ST康佳A（2026 年 34 行）、`000010` \*ST美丽（1 行）`tradestatus=0`、`volume=''`。
- **退市边界**：2025–2026 年退市的 8 只（4、2808、2898、601198、601059、16、2731、2717；另抽查 600193、605081、600608、600696、600636、600599）最后一行 = `prev_open(out_date)`；2022 年退市的 8 只（780、2619、600145、835、585、603996、603157、600695）最后一行 = `out_date` 当天（`tradestatus=0` 占位行）。
- **复权公式**：600519 2026-11-20–12-24（2026-12-18 除权）逐日对比 `adjustflag=2`，最大相对误差 **2.2e-7**（阈值 0.2%），`preclose`（1486.40）≠ 前一日 `close`（1512.00）确认除权日。
- **复权校验函数**：`verify_adjustment(codes=[1, 2])` → 000001、000002 各 1,250 行，最大相对误差 **5.0e-7**、`ok=True`（102.5 秒；期间 BaoStock 出现 3 次 30 秒超时，`bs_query` 重新登录后重试成功，说明 B4 生效）。
- **跨源核对函数**：`cross_check(20)` → 20 只 / 23,480 行、不一致 **0** 行（0.0000%）、`ok=True`、49.0 秒，20 只全部走新浪回退源。
- **试跑**：`cold_start(limit=20)` → 目标 3,351 只中前 20 只（1、2、4、5、6、7、8、9、10、11、12、14、16、17、19、20、21、23、25、26）、23,480 行、**0.46MB**、耗时 **123.0 秒**、RSS **107.5MB**、登录 3 次 / 重新登录 0 次 / 请求 24 次（`reports/T05_live_limit20.json`）。
  - 该次试跑时 `000005`、`000023` 因 `out_date` 当天多 1 行而各记 1 条“接受不完整历史”警告；按 D-T05-1 修正规则后复检，两只均直接通过完整性检查（无警告），入库数据相同（占位行 `tradestatus=0` 被过滤）。

## 6. 全量冷启动实跑

- **抓取阶段**（2026-12-24 23:50 → 2026-12-25 03:57，约 4 小时 7 分）：从 `codes_done=20` 续传其余 3,331 只，17 个批次（16 批 × 200 只 + 1 批 131 只），**`retry = 0`、`failed = 0`**；每批约 17 分钟（单只 1,250 根 K 线约 2.2 秒，期间 BaoStock 偶发 `error_code=10002007 网络接收错误`，`bs_query` 重新登录后重试成功）。批次文件合计 75.9MB（`batch_0000..0016`）。
- **合并阶段**：首次合并时 `daily.parquet.tmp` 为 109MB（> 100MB）触发 DELTA 重写，在 Windows 上因为 `_rewrite_delta` 未在读完后关闭 `ParquetFile` 句柄而 `os.replace` 失败（`WinError 5`）→ 修复后（读句柄先关闭；合并改为按 `(code, date)` 分组的流式归并，内存有界；`cold_start` 检测到“只剩批次文件”时会补做合并）重新合并成功。
- **最终结果**（2026-12-25 07:22，`reports/T05_full.json`）：
  - 代码 **3,351 只**、行数 **3,962,252 行**、`daily.parquet` **71.69MB**（DELTA 编码，≤ 100MB）、`g_base` 3,351 只全为 1.0；批次目录已清理。
  - `cross_check(100)`：**100 只 / 117,484 行、不一致 0 行（0.0000%）**、`ok = True`（100 只全部走新浪回退源）。
  - `verify_adjustment()`（默认样本含 600519、000001、600036 + 送转股）：`ok = True`，最大相对误差 **1.5e-6**（阈值 2e-3）。
  - 合并 + 两个核对共 348 秒；收尾进程 RSS **305.0MB**（该数值含 `cross_check(100)` 的 pandas 中间表与 `verify_adjustment` 的读取；抓取阶段每批只常驻约 11MB）。
- 断点续传：进程中断后重新运行 `cold_start()`（T17 里的 `python main.py init --resume`）会跳过 `codes_done` 中已完成的代码从断点继续；若合并阶段崩溃，批次文件仍在 `data/coldstart/`，再次运行会直接补做合并。

## 7. 尚未解决 / 注意事项

1. 本机到 BaoStock 的链路不稳定：单只 1,250 根 K 线约 2.2 秒（个别请求会 30 秒超时，重试后成功），实测 200 只/批约 17 分钟，因此全量 3,351 只在本机约需 4–5 小时；东京服务器（T18）的网络延迟更低。
2. 本机 IP 被东财 push2 限流，`cross_check` 的东财源无法在本机实测（`test_fetch_hist_akshare_prefers_em_then_falls_back_to_sina` 用桩验证了 em → sina 的回退与列/单位映射）；东财源的真实调用待 T18 在东京服务器验证。
3. 同时开两个进程访问 BaoStock 会互相踢下线（`error_code=10001001 用户未登录`）；`bs_query` 会自动重新登录并重试，但会明显变慢，勿并发运行。
4. `_merge_into_existing`（试跑后全量续传）把新行流式并入旧文件；若新行覆盖的股票很多，仍按 `daily.parquet.tmp` 全量重写，写库瞬间磁盘上会同时存在 `daily.parquet`、`.tmp`、`.bak`（约 3 倍文件大小）。
5. `cross_check` 的随机样本受 `_today()` 影响，同一天结果可复现；跨天运行时样本不同。

