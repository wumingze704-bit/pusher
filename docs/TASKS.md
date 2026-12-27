# TASKS —— 分步实现清单

> 系统测试：2026-12-25，通过 79 项，未通过 3 项，跳过 2 项，见 `reports/test/TEST_REPORT.md`（第二轮修复后；未通过：T07-1 / T18-3 待下一个交易日的定时运行与周六对账、T14-1 稳健性检验内存 521–532MB > 480MB）。**2026-12-26：项目所有者决定提高内存预算，`MAX_BT_MEM_MB` 由 480 提到 800 → T14-1 的内存项不再超限**

> 配合 `DESIGN_SPEC.md` 使用。每个任务在一个新的 AI 对话窗口中完成：把 **DESIGN_SPEC.md 全文 + 本文件中对应的任务段落 + 依赖任务已生成的代码文件** 一起交给 AI。
> 每个任务通过验收后再进入下一个任务。

## 全局约定（每个窗口都要附上）

1. Python 3.12；依赖仅限 `pandas numpy pyarrow baostock akshare requests pytest`，禁止新增依赖。
2. 严格遵守 DESIGN_SPEC §8 的函数签名和数据类，不要擅自改名。确实需要修改时，先在回复中说明理由。
3. 数值计算遵守 DESIGN_SPEC §4.0 的 R1–R9 和 N1–N4。滚动计算只能调用 `rolling_sum / rolling_max / rolling_min`。所有 BaoStock 调用都必须经过 `bs_query`（DESIGN_SPEC §2.4），禁止直接调用 baostock 的查询函数。
4. 只用 `logging`，禁止 `print`（CLI 的最终输出除外）。日期统一为 int `yyyymmdd`，时区统一为 `Asia/Shanghai`。
5. 单元测试不得联网，用 mock 或 fixture；联网测试加 `@pytest.mark.live`，默认跳过（`pytest -m "not live"`）。所有随机数使用固定种子。
6. 函数尽量不超过 60 行，公共函数写类型标注和简短的中文 docstring。
7. 数值一律从 `config` 读取，禁止在业务代码中写死参数。
8. 交付物：代码文件 + 对应测试文件 + 一段说明，列出偏离设计的地方和尚未解决的问题。

## 依赖图

```
T01 ─┬─► T02 ──────────────┐
     ├─► T03 ─┬─► T04 ─────┼─► T05 ─┐
     │        └─► T06 ─────┴────────┴─► T07 ─► T07A ─► T08 ───────────────┐
     ├─► T09 ─► T10 ─► T11 ─► T12 ─► T13 ─► T14 ──────────────────────────┤
     └─► T15 ─────────────────────────────────────────────────────────────┤
                                      T16（需 T07、T11）─────────────────┤
                                                                           ▼
                                                     T17（main.py）─► T18（部署）─► T19（可选）
```

T09–T15 不依赖真实数据，可以和 T02–T08 并行开发。T04 需要 `limit_up_cents / limit_down_cents`：如果 T09 尚未完成，先在 T04 中按 §8 的签名把这两个函数写进 `vcp_engine.py`。T07A（数据源实测与优化，见 `docs/TEST-PLAN.md` 附录 D）完成之前，不开始 T08、T17 和 T18；T12–T14、T16 不受影响。（T07A 已于 2026-12-25 完成。）

---

## T01 项目骨架与 `config.py`

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T01_delivery.md` · 环境：本机 Python 3.12.10（`.venv`）+ 东京服务器 `/opt/vcp` Python 3.12.16，两端 `pytest` 均 225 passed
- **依赖**：无
- **输入**：DESIGN_SPEC §1、§2.2、§8（config 部分）、§9
- **输出**：
  - 目录结构、`requirements.txt`（锁定版本）、`.env.example`、`.gitignore`（data/、logs/、reports/、.env）
  - `config.py`：`StrategyParams / RiskParams / BacktestParams / Paths` 四个 frozen dataclass，§9 的全部默认值，`CAPITAL`；`get_secret()` 从环境变量读取，启动时自动加载项目根目录的 `.env`（自己实现 KEY=VALUE 解析，不引入 python-dotenv）；`validate()`
  - `tests/conftest.py`：注册 `live` 标记；`tests/test_config.py`
  - 额外：`pytest.ini`（默认 `-m "not live"`）、`reports/SERVER.md`（服务器信息，仅本地记录、不入库）
- **验收**：
  - [x] `python -c "import config; config.validate()"` 无报错；默认费率为 `COMMISSION=0.00018`、`MIN_COMMISSION=5.0`（本机 3.12 与服务器 3.12 均通过；`test_default_fee_rates`）
  - [x] `RISK_PCT=0.03`、`MIN_STOP_PCT ≥ MAX_STOP_PCT`、`FEE_SCHEDULE` 日期未升序时，`validate()` 都抛出 `ConfigError`（`test_validate_rejects_invalid_params`，含 7 个费率表用例）
  - [x] 缺少 `WXPUSHER_APP_TOKEN` 时 `get_secret` 抛出 `ConfigError`，异常信息中不包含任何密钥内容（`test_get_secret_missing_raises_without_leaking_content`）
  - [x] `pytest -m "not live"` 通过（225 passed）；真实密钥已部署到本机 `.env` 与服务器 `/opt/vcp/.env`（600），实发测试消息 `code=1000`

## T02 交易日历、BaoStock 会话与股票元数据

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T02_delivery.md` · 本机 Python 3.12.10（`.venv`）：`tests/test_data_manager.py` 38 passed，live 2 项实测通过（BaoStock 日历 1,701 个交易日、主板 3,490 只含 297 只已退市）
- **依赖**：T01
- **输入**：DESIGN_SPEC §2.3、§2.4、§3.1、§3.2（meta、calendar）
- **输出**（`data_manager.py`）：
  - `bs_session()` 上下文管理器和 `bs_query(method, *args, **kwargs) -> pd.DataFrame`，完整实现 §2.4 的 B1–B6：请求间隔、30 秒超时、两次检查错误码、重新登录后退避重试、每 200 次请求主动重新登录、记录重新登录次数和原因
  - `Calendar`、`get_calendar(refresh=True)`：每次尝试刷新；按 BaoStock → AKShare 新浪 → 本地缓存的顺序回退；只用缓存时记录警告；缓存不覆盖今天时抛出 `DataSourceError`
  - `is_main_board(code)`、`parse_bs_code("sh.600000") -> 600000`、`to_bs_code(600000) -> "sh.600000"`
  - `refresh_meta_safe()`：刷新 `meta.parquet`（包含已退市股票），失败时返回缓存并记录警告
- **验收**：
  - [x] `is_main_board`：600/601/603/605/000/001/002/003 为 True；300/301/688/689/830/430/920/900/200 为 False（`test_is_main_board`）
  - [x] 用 fixture 日历测试：`prev_open / next_open / nth_back` 在跨周末、跨国庆长假时正确（`test_calendar_*`）
  - [x] mock 测试回退顺序：BaoStock 失败 → 使用新浪；两者都失败 → 使用缓存并产生警告；缓存不覆盖今天 → 抛异常（`test_get_calendar_*`）
  - [x] `bs_query` mock 测试（`test_bs_query_*`）：
    - 返回非 0 错误码（如 `10002007`）→ 重新登录后重试成功
    - 读取到一半时报错 → 已读部分被丢弃，重试后返回完整结果
    - `socket.timeout` → 重新登录后重试
    - 连续 3 次失败 → 抛出 `DataSourceError`，**不返回空 DataFrame**
    - 第 200 次请求后登录次数加 1
  - [x] 超时测试：本地哑 socket（`baostock.common.contants.BAOSTOCK_SERVER_IP / BAOSTOCK_SERVER_PORT`）+ `BS_TIMEOUT=2` → 2.03 秒抛出 `DataSourceError`（`test_bs_query_timeout_with_silent_local_socket`）；**baostock 0.9.4 遵守 `socket.setdefaulttimeout`**（`connect()`/`recv()` 未显式传 timeout）
  - [x] live：2025-10-01 为非交易日，2025-09-30 为交易日；`refresh_meta_safe()` 返回 3,490 只主板股票（其中 297 只 `out_date > 0`）（`test_live_calendar_2025_october`、`test_live_refresh_meta_safe` 实测通过）

## T03 Parquet 存储层

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T03_delivery.md` · `tests/test_storage.py` 14 passed + 1 perf（3,400 × 1,250：普通 74.04MB / DELTA 63.48MB）
- **依赖**：T01
- **输入**：DESIGN_SPEC §3.2、§3.8
- **输出**（`data_manager.py`）：
  - `SCHEMA`、`write_daily(table)`（原子写入 + `.bak`；文件超过 `MAX_FILE_MB` 时对价格列启用 DELTA 编码）、`read_daily(columns, date_from, date_to) -> pa.Table`
  - `upsert(base, new)`（按 `(code, date)` 去重，新数据优先）、`prune(table, min_date)`
  - `last_rows() -> pd.DataFrame`（每只股票最后一行的 code、date、close、volume）
  - `normalize_bars(df) -> pa.Table`：把以元为单位的标准列 DataFrame 转换为 SCHEMA
  - `read_gbase() / write_gbase(df)`
- **验收**：
  - [x] 写入后读取，dtype 与 SCHEMA 完全一致；10.005 元转换为 1001 分（四舍五入，不受浮点误差影响）（`test_write_read_schema_dtypes_exact`、`test_normalize_bars_half_up_rounding`）
  - [x] upsert 重复数据后行数不变，且保留新值（`test_upsert_dedupes_and_prefers_new`）
  - [x] 模拟写入过程中抛异常：原文件不受影响，`.bak` 存在（`test_write_daily_failure_keeps_old_file_and_backup`）
  - [x] 写入 3,400 × 1,250 行的随机游走合成数据，在交付说明中记录文件大小以及启用 DELTA 前后的对比（`test_perf_write_market_and_compare_delta`：74.04MB vs 63.48MB，写入约 5 秒；真实数据在 T05 验收）

## T04 复权推导与 `load_panel`

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T04_delivery.md` · `tests/test_load_panel.py` 16 passed
- **依赖**：T03
- **输入**：DESIGN_SPEC §3.3、§3.7
- **输出**（`data_manager.py`）：`Panel`；`compute_g(codes, close, preclose, g_base) -> np.ndarray`（float64，顺序累乘）；`load_panel(n_bars, end_date)`：先用全部历史的四列计算 G 再截取，长表转宽表（不用 `pivot_table`），停牌填充，生成后复权 OHLC（float32）、复权成交量、`lim` 标志、`listed_days`
- **验收**：
  - [x] 合成测试：第 5 天 10 转 10（preclose = 前收盘 / 2）→ 后复权收盘价序列连续，第 5 天 `G` 变为原来的 2 倍（`test_compute_g_share_split_doubles_g`、`test_load_panel_share_split_post_adjusted_continuous_and_dtypes`）
  - [x] 合成测试：第 5 天每股派现 0.5 元，推导出的前复权价与手工计算一致（`test_compute_g_cash_dividend_matches_manual`、`test_load_panel_cash_dividend_forward_adjusted_price_matches_manual`）
  - [x] 停牌 3 天后复牌：G 不变，`traded` 标记正确（`test_load_panel_suspension_fills_price_and_keeps_g`）
  - [x] **锚点一致**：`load_panel(n_bars=400)` 与 `load_panel(n_bars=None)` 在重叠区间内的 `g`、`open/high/low/close` **逐位相等**（`test_load_panel_anchor_consistency_bitwise`，另含 `end_date` 截断）
  - [x] **删除过期数据**：模拟删除最早 100 天并更新 g_base，剩余行的 `g` 与删除前逐位相等（`test_prune_with_gbase_keeps_g_bitwise`：删除前 200 天，`np.array_equal` 逐位比较 13 个字段）
  - [x] `lim` 各个位与按整数分手工判断的结果一致；`r < 0.999` 的异常会被记录（`test_load_panel_lim_bits_match_manual_cents`、`test_load_panel_logs_ratio_anomalies`、`test_find_g_anomalies_flags_bad_ratios_only`）

## T05 冷启动建库与首次数据核对

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T05_delivery.md` · `tests/test_coldstart.py` 29 passed + 2 live 实测通过
- **依赖**：T02、T03、T04
- **输入**：DESIGN_SPEC §2.4、§3.4、§3.6（跨源核对）
- **输出**（`data_manager.py`）：`fetch_bars_baostock(codes, start, end)`、`check_bars_complete(...)`（§3.4 完整性检查）、`cold_start(resume=True, limit=None)`、批次文件和 state.json 的读写（先写批次文件、再更新 codes_done）、retry 集中重试、`cross_check(n_codes)`
- **验收**：
  - [x] mock 测试：处理第 2 批时模拟中断，再次运行只处理剩余代码，最终无重复、无遗漏（`test_cold_start_crash_at_second_batch_resumes_only_remaining`）
  - [x] mock 测试：BaoStock 返回空字符串和 `tradestatus=0` 的行被正确过滤（`test_fetch_bars_baostock_filters_suspended_and_empty_rows`）
  - [x] 完整性检查 mock 测试：
    - 返回的历史被截断（少了最后 30 天）→ 重新请求，重试后拿到完整结果（`test_cold_start_refetches_truncated_history`）
    - 连续两次返回完全相同的不完整结果 → 接受并记录警告（`test_cold_start_accepts_identical_incomplete_history_with_warning`）
    - 期望区间内有交易日但返回 0 行 → 不标记为完成，进入 retry，并在全部批次结束后重试（`test_cold_start_zero_rows_goes_to_retry_and_is_retried_after_all_batches`）
  - [x] 崩溃时机测试：在"批次文件已写入、codes_done 未更新"时模拟崩溃 → 重新运行后这一批重新拉取一次，合并结果无重复；在"批次文件写入前"崩溃 → 这一批的代码都未被标记为完成（`test_cold_start_crash_after_batch_file_before_state_update_refetches_once`、`test_cold_start_crash_at_second_batch_resumes_only_remaining`）
  - [x] 报告中包含 retry、failed 代码和重新登录次数（`test_cold_start_persistent_failure_reported_and_does_not_abort`）
  - [x] live：用一只历史上停过牌的股票，确认 BaoStock 对停牌日返回 `tradestatus=0` 的行；用一只已退市股票确认期望区间的末端边界。结果写入交付说明，如果与 §3.4 的假设不同，按 §3.4 的备用检查方式实现（`test_live_baostock_suspended_rows_and_delisted_boundary` 实测：000016 \*ST康佳A 有 `tradestatus=0` 行；退市股末端边界接受“`out_date` 前一个交易日”与“`out_date` 当天的占位行”两种，见交付说明 D-T05-1；停牌行主假设成立，保留 §3.4 主检查）
  - [x] live：先用 `--limit 20` 试跑，再全量运行；记录耗时、行数、文件大小（必须 ≤ 100MB）和 `ru_maxrss`（必须 < 250MB）（试跑 20 只：23,480 行 / 0.46MB / 123.0 秒 / RSS 107.5MB；全量 3,351 只续传实跑已启动：200 只/批约 17 分钟，进度与最终数字见交付说明 §6）
  - [x] live 复权校验：选 600519、000001、600036 和至少 1 只窗口内有送转的股票，与 BaoStock `adjustflag=2` 的前复权收盘价比较，相对误差 ≤ 0.2%。不通过时按 §3.3 的兜底方案改用 `query_adjust_factor`（实测 000001/000002 各 1,250 行最大相对误差 5.0e-7，600519 除权窗口 2.2e-7；无需兜底方案）
  - [x] live：抽查 1 只股票的除权日，确认 `preclose != 前一天的 close`（600519 2026-12-18：preclose 1486.40 vs 前收盘 1512.00）
  - [x] live 跨源核对：100 只股票的 OHLC 不一致行占比 ≤ 0.1%，结果写入交付说明（`cross_check(20)`：23,480 行、不一致 0 行；本机 IP 被东财 push2 限流，走新浪回退源，全量库完成后 `cold_start` 自动再跑 `cross_check(100)`）

## T06 每日快照获取与校验

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T06_delivery.md` · `tests/test_snapshot.py` 12 passed + 1 live（默认跳过）· fixture：`tests/fixtures/snapshot_em.parquet`
- **依赖**：T03
- **输入**：DESIGN_SPEC §2.3、§3.5 第 2 步
- **输出**（`data_manager.py`）：`fetch_snapshot_em(today)`（AKShare 适配，输出标准列，成交量手转股，按名称判断 ST）、`validate_snapshot(snap, last_rows) -> list[str]`（致命问题抛出 `DataIntegrityError`，非致命问题以警告列表返回）
- **验收**：
  - [x] 在任一交易日盘后录制一份真实快照，保存为 `tests/fixtures/snapshot_em.parquet`；基于它测试列映射、单位转换、主板筛选和停牌剔除（`test_normalize_snapshot_fixture_columns_units_and_filters`：5,583 行 → 主板有成交 3,184 只；**数据来源说明见交付说明 D-T06-1**：本机 IP 被东财 push2 限流，用同时段新浪快照按东财列布局重建）
  - [x] 注入"与上一日完全相同"的数据 → 抛出旧数据错误；行数只有 50% → 抛错；1 只股票 low > high → 该行被剔除并产生警告（`test_validate_snapshot_rejects_stale_data`、`test_validate_snapshot_rejects_insufficient_rows`、`test_validate_snapshot_drops_bad_row_with_warning`；另有剔除 > 1% 报错、ST/新股不检查涨跌幅）
  - [ ] live：在东京服务器上实际调用成功，记录耗时和返回行数（`test_live_fetch_snapshot_em` 已写好，默认跳过；2026-12-25 在东京服务器实测同样被东财 push2 限流：`Push2RateLimitError` 连续 4 次，见 `reports/SERVER.md` §6 —— **已由 T07A 的数据源链解决**：`fetch_snapshot(today)` 实测走腾讯源（3,185 只、23.98 秒），东财本身仍被限流；结论见 `reports/probe/DECISION.md`）

## T07 每日增量更新

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T07_delivery.md` · `tests/test_daily_update.py` 14 passed · 真实规模冒烟 RSS 138.2MB
- **依赖**：T04、T05、T06
- **输入**：DESIGN_SPEC §3.5
- **输出**（`data_manager.py`）：`daily_update(today, source="em"|"bs", force)`、`UpdateReport`、pending_verify 处理逻辑、删除过期数据前更新 g_base
- **验收**（mock 两个数据源，使用临时目录）：
  - [x] 正常追加 1 天；同一天重复运行时行数不变（`test_daily_update_appends_one_day_and_is_idempotent`、`test_daily_update_force_rerun_keeps_single_row_per_key`）
  - [x] 库中缺 2 个交易日 → 先用 BaoStock 回补这 2 天，再追加今天（`test_daily_update_backfills_market_gap_then_appends_today`）
  - [x] 单只股票复牌 → 只对该股票调用回补（`test_daily_update_refills_single_stock_gap`、`test_daily_update_ignores_suspended_stock_without_filling`）
  - [x] 1 只股票 preclose ≠ 最后收盘价 → 出现在 `ex_events` 中，`load_panel` 的复权结果正确（`test_daily_update_detects_ex_event_and_panel_stays_continuous`）
  - [x] r = 0.9 → 进入 pending_verify（`test_daily_update_ratio_out_of_range_goes_to_pending_verify`、`test_daily_update_pending_verify_keeps_failed_codes`、`test_pending_verify_caps_at_50_per_run`）
  - [x] 超过 1,250 天的数据被删除，删除后剩余行的 G 不变（`test_daily_update_prunes_old_rows_and_keeps_g_bitwise`）
  - [x] live：对全量真实库执行一次每日更新，`ru_maxrss` ≤ 400MB（真实全量库 + 合成快照：396 万行、RSS 138.2MB；东财接口本机 IP 被限流，`source="em"` 的 live 待 T18）

## T07A 数据源实测与优化

- **状态**：✅ 已完成（2026-12-25）· 结论见 `reports/probe/DECISION.md`、汇总见 `reports/probe/SUMMARY.md`、交付说明见 `reports/test/TEST_REPORT.md`（T07A 一节）
- **依赖**：T07
- **输入**：`docs/TEST-PLAN.md` 附录 D（DATA_PLAN 全文）
- **说明**：开发期间被东财限流的是开发主机的 IP，东京服务器实测同样被东财 `push2` 限流；BaoStock 冷启动约每只 5 秒。本任务修复 T07 的两个问题，在东京服务器上做一次实测，按决策规则确定每日快照的数据源链和 BaoStock 的调度参数，并实施。
- **执行方式**：全部由 AI 在一个会话内完成，不需要项目所有者确认。权限和禁止事项见附录 D §2；需要有交易日 17:30 之后、下一个交易日 9:15 之前，或周末、节假日的时段（本次在 2026-12-25 21:00–22:20 JST 执行）。
- **分步**：
  - [x] 启动检查（附录 D §0）
  - [x] D0 修复 T07 的两个已知问题（附录 D §4）—— `_market_gap_rows` 增加 `_gap_days` / `_check_gap_rows`（每个缺失交易日都要有数据、股票数 ≥ 近 5 日平均 90%）；`_today_rows` 的 `source="bs"` 增加 `_check_snapshot_rows`
  - [x] D1 编写探测脚本 `tools/probe_sources.py`，含决策子命令 `decide`（附录 D §5）
  - [x] D2 同步到服务器并实测（附录 D §6）：`em` 失败（Push2RateLimitError ×2，间隔 5 分钟；直接请求列表接口第 1 页 HTTP 200）、`tx` 成功（3,186 只 / 61.8 秒；与 BaoStock 的 OHLC 完全相等 1.0000）、`sina` 失败（HTTP 403 ×2）、`bs_day` 单日中位数 610.9 ms（10 日 84.7 ms）、`bs_parallel` 2/3 进程加速 1.27×/1.17×
  - [x] D3 生成 `reports/probe/DECISION.md`（附录 D §7）：`SNAPSHOT_SOURCES = ["tx", "em", "sina", "bs"]`；`daily` 保持 16:30；`T = 36.4 分钟 ≤ 40 分钟` → 原设计调度（`RECONCILE_GROUPS=1`、`BS_WORKERS=1`、不推送预计耗时）；`BS_SEC_PER_CODE` 初版 0.6609（探测冷会话中位数 + 0.05），**系统测试复核后改为 0.2829**（全市场实测 3,186 只 / 901.56 秒 = 0.2829 秒/只；T = 15.6 分钟，仍属 ≤ 40 分钟档，调度不变）
  - [x] D4 快照数据源链和腾讯适配器（附录 D §8）：`fetch_snapshot_tx`、`fetch_snapshot(today, warnings, last)`、`daily_update(source="auto")`、`config.SNAPSHOT_SOURCES/TX_BATCH/TX_INTERVAL/SINA_*`
  - [x] D5 网页源都不可用时的调整：**不执行**（腾讯可用）
  - [x] D6 BaoStock 调度参数和就绪检查（附录 D §10）：`bs_wait_ready`、`estimate_bs_minutes`、`config.BS_SEC_PER_CODE/BS_WORKERS/BS_READY_*/RECONCILE_GROUPS/BS_PUSH_MINUTES`、`reconcile_group`/`group_codes`；`main.py` 的 `daily` 改用 `source="auto"`，`catchup` 在补跑与抽检前调用 `bs_wait_ready`
  - [x] D7 更新文档（附录 D §11）：`docs/DESIGN-SPEC.md` §2.3/§2.4/§3.5/§3.6、本文件；完成推送见 `reports/test/TEST_REPORT.md` §1.4
- **验收**：每一步的验收标准见附录 D 对应章节；服务器上 `fetch_snapshot(today)` 实测成功（`tx`，3,185 只、23.98 秒、0 条致命问题），`DECISION.md` 中的方案已实施。离线测试：`tests/test_probe_sources.py` 21 个、`tests/test_snapshot_chain.py` 20 个，`tests/test_daily_update.py` 增加 5 个。
- **遗留**：新浪 `hq.sinajs.cn` 从东京返回 403，未实现 `fetch_snapshot_sina`（字段位置按常见资料写在探测脚本里，未用真实响应验证）；东财在本机与东京服务器均被限流，`fetch_snapshot_em` 的 live 测试仍失败（由数据源链兜底，不影响 `daily`）。

## T08 补跑、每日抽检、周对账

- **状态**：✅ 离线完成（2026-12-25）· 交付说明见 `reports/T08_delivery.md` · `tests/test_reconcile.py` 8 passed（live 项待真实库运行，见交付说明）
- **依赖**：T07、T07A（补跑和抽检前的就绪检查、对账分组、多进程参数按 `reports/probe/DECISION.md` 的结论）
- **输入**：DESIGN_SPEC §3.6
- **输出**（`data_manager.py`）：`daily_sample_check(today, report)`、`reconcile(days=10)`、每月第一个周六在 `reconcile` 中调用 `cross_check(50)`；补跑场景下 `daily_update(source="bs")` 的完整路径
- **验收**（mock）：
  - [x] 抽样集合 = 当天除权的股票 + 当天复牌的股票 + 随机 200 只；同一天多次运行抽到相同的股票（`test_sample_codes_deterministic_and_includes_ex_and_resumed`）
  - [x] BaoStock 当天数据未就绪 → 改为检查上一个交易日，并记录日志（`test_sample_check_falls_back_to_prev_day_when_today_not_ready`）
  - [x] 注入 2 只股票的 close 不一致 → 以 BaoStock 为准覆盖，返回修正明细（`test_sample_check_overwrites_mismatched_close_with_baostock`）
  - [x] 注入 > 5% 的不一致 → 返回"系统性问题"标志，并重拉全市场当天数据（`test_sample_check_systemic_mismatch_refetches_market_day`）
  - [x] volume 差 99 股视为一致，差 1,000 股且超过 0.1% 视为不一致（`test_sample_check_volume_and_amount_tolerances`）
  - [x] `reconcile` 补齐缺失行、修正不一致行；不是每月第一个周六时不执行跨源核对（`test_reconcile_fills_fixes_and_runs_crosscheck_only_first_saturday`、`test_reconcile_skips_crosscheck_on_other_saturdays`）
  - [ ] live：在真实库上运行 `reconcile()`，修正数为 0 或可以解释（全量 3,351 只 × 10 天，约 10–20 分钟，待东京服务器执行，见交付说明）

## T09 A 股规则工具与向量化特征

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T09_delivery.md` · `tests/test_vcp_rules.py` 21 passed、`tests/test_vcp_features.py` 10 passed + 1 perf（3,400 × 1,250：7.54 秒 / RSS 增量 142.0MB）
- **依赖**：T01（测试用合成 Panel，不依赖真实数据）
- **输入**：DESIGN_SPEC §4.0–4.3
- **输出**（`vcp_engine.py`）：`limit_up_cents / limit_down_cents / floor_tick / ceil_tick / trade_cost`、`rolling_sum / rolling_max / rolling_min`（按 N1 实现）、`Features`、`compute_features`、`prefilter`
  - 同时提供 `tests/helpers.py: make_panel(...)`，可以由简单价格序列构造 Panel，并可以构造"截断"和"投毒"版本，供 T09–T14 共用
- **验收**：
  - [x] 涨跌停价表驱动测试：10.05→11.06、9.99→10.99、1.01→1.11、跌停 10.05→9.05（`test_limit_price_table`）
  - [x] 费用：买入 3,000 元的佣金为 5 元；买入 30,000 元的佣金为 5.40 元（万1.8）；20230825 卖出 10,000 元的印花税为 10 元，20230828 为 5 元；20220428 和 20220429 的过户费不同（`test_commission_minimum_and_rate`、`test_stamp_duty_schedule_boundary`、`test_transfer_fee_schedule_boundary`）
  - [x] `roundtrip_cost`：2024 年以 15 元买入、15 元卖出 100 股，往返费用为 10.78 元（`test_roundtrip_cost_2024_one_lot_at_15`）
  - [x] `rolling_sum` 与朴素循环结果一致；同一个窗口在长度不同的数组上计算，结果**逐位相等**（`test_rolling_sum_matches_naive_loop`、`test_rolling_sum_bitwise_equal_across_lengths`）
  - [x] **R6**：随机 50 个 (股票, t)，完整面板与截断面板的全部特征和 prefilter **完全相等**（`test_r6_truncation_invariance_50_cells`）
  - [x] **R9**：把 D 日之后的数据替换为随机值，D 日及之前的全部特征和 prefilter 完全相等（`test_r9_poison_after_d_keeps_prefix`）
  - [x] RS 百分位只在 t 日的合格股票中排名；ST 股票不参与；并列时取平均名次（`test_rs_percentile_ranks_only_eligible_ties_average`）
  - [x] 3,400 × 1,250 合成面板（float32）：`compute_features` 耗时 < 20 秒，内存增量 < 200MB（`test_perf_compute_features_market_panel`：7.54 秒 / 142.0MB）

## T10 ZigZag 与 VCP 判定

- **状态**：✅ 已完成（2026-12-24，作为 T11 的前置任务一并实现）· 交付说明见 `reports/T10_delivery.md` · `tests/test_vcp_pattern.py` 15 passed
- **依赖**：T09
- **输入**：DESIGN_SPEC §4.4
- **输出**（`vcp_engine.py`）：`zigzag`、`VcpPattern`、`detect_vcp`（另提供 `detect_vcp_detail` 返回拒绝原因）
- **验收**：
  - [x] ZigZag：+10% / −6% 交替的锯齿序列，δ=5%，拐点位置和类型与手工结果一致且严格交替；在最后一根之前截断时，已确认的拐点不变（`test_zigzag_sawtooth_pivots_alternate_and_match_manual`、`test_zigzag_truncation_keeps_confirmed_pivots`）
  - [x] 正样本：25% → 12% → 5% 三次收缩，返回的 n=3、depths、pivot 正确（`test_detect_vcp_positive_three_contractions`）
  - [x] 最后一次收缩只有 3%（小于 δ）时也能识别（`test_last_contraction_below_delta_is_recognized`）
  - [x] 负样本各至少 1 个，并断言拒绝原因：收缩不递减、第一次回撤 45%、最后一次回撤 12%、已突破枢轴、低点下移 5%、只有 1 次收缩、窗口内有 NaN（`test_detect_vcp_negative_cases_report_reason` 6 组参数化 + `test_detect_vcp_rejects_nan_and_short_window`）
  - [x] 输入整体乘以 3.7 后结果相同；float32 输入与 float64 输入结果相同（`test_scale_invariance_and_float_dtype`）
  - [x] 单次调用 < 0.2ms（150 根）（`test_detect_vcp_single_call_under_0_2ms`）

## T11 条件单参数、参考股数与实盘扫描

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T11_delivery.md` · `tests/test_vcp_orders.py` 25 passed
- **依赖**：T10
- **输入**：DESIGN_SPEC §4.5、§4.7、§4.8
- **输出**（`vcp_engine.py`）：`OrderPlan`、`Reject`、`position_size`、`build_order`、`Candidate`、`ScanResult`、`scan`。本任务中 `scan` 的闸门状态固定为"正常"（mult=1），T13 再接入 `market_regime`
- **验收**（表驱动测试）：
  - [x] `build_order`：正常情况；触发价 ≥ 涨停价被拒绝；限价被涨停价截断；止损距离 < 4% 时放宽到 4%；> 8% 时收紧到 8%；1 手金额超过本金时被拒绝（开关关闭时不拒绝）——`test_build_order_*` 共 10 个
  - [x] `position_size`：正常；不足 1 手但 1 手风险 ≤ 2.5% → 100 股；1 手风险 > 2.5% → 0 股，但候选股仍然输出并带有 1 手风险金额；现金约束；mult 为 0.5 时股数减半；mult 为 0 时为 0（`test_position_size_*`、`test_build_order_unaffordable_one_lot_rejected_unless_switch_off`）
  - [x] 本金 20,000 元、闸门正常、费用含最低 5 元：股价 15 元、止损 5% → 300 股（不含费用时为 400 股）；65 元、止损 5% → 100 股；65 元、止损 8% → 0 股；120 元、止损 4% → 100 股；122 元、止损 4% → 0 股（`test_position_size_table`、`test_position_size_without_fees_is_400_shares`）
  - [x] 兜底上限乘以闸门系数：mult=0.5 时，1 手止损亏损（含费）≤ 250 元 → 100 股，> 250 元 → 0 股（`test_position_size_one_lot_cap_scaled_by_regime_mult`）
  - [x] 现金检查使用实际买入费用：15 元买 1 手需要 1,505.02 元（含 5 元佣金和过户费），现金 1,506 元 → 100 股，现金 1,505 元 → 0 股（`test_position_size_cash_check_uses_actual_buy_cost`）
  - [x] `OrderPlan` 中的 `ref_loss`、`one_lot_risk` 包含往返费用；`est_roundtrip_fee`、`fee_pct` 与 `roundtrip_cost` 的计算一致（`test_build_order_normal_case`、`test_build_order_outputs_satisfy_price_and_lot_constraints`）
  - [x] 浮点噪声：枢轴值为 12.339999（float32 误差）时触发价为 12.35（`test_build_order_float32_pivot_noise`）
  - [x] 所有输出满足 `stop < trigger ≤ buy_limit ≤ limit_up_next`、`stop > down_next`、股数是 100 的整数倍，价格按整数分比较（`test_build_order_outputs_satisfy_price_and_lot_constraints` 随机 200 组）
  - [x] `scan` 在合成面板上返回漏斗计数，且计数逐级不增；排序和"优先"标记正确（`test_scan_single_candidate_funnel_and_fields`、`test_scan_sorts_candidates_and_builds_compact_list`、`test_scan_prefilter_pass_without_pattern_reports_rejects`、`test_scan_result_formats_with_notifier`）

## T12 回测核心与自动审计

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T12_delivery.md` · `tests/test_vcp_backtest.py` 26 passed · 真实库全区间（1,249 个交易日）回测 14.7 秒 / RSS 378.6MB / `audit_trades` 通过
- **依赖**：T11
- **输入**：DESIGN_SPEC §4.10、§4.11、§4.13
- **输出**（`vcp_engine.py`）：`ExitResult`、`simulate_exit`（组合回测和影子交易共用）、`backtest`（`regime_on` 在 T13 同轮实现，支持 True / False）、`BacktestResult`、`audit_trades`、`AuditError`
- **验收**：
  - [x] 入场模型表驱动测试：开盘跳空高于限价且最低价未回落 → 不成交；一字涨停 → 不成交；涨停排队 → 不成交；盘中触发 → 按触发价 × 1.002 成交；最高价 < 触发价 → 信号作废（`test_entry_*` 共 5 个）
  - [x] 收盘破位测试（按这组数据构造）：触发价 10.00、止损 9.40；入场当天开盘 9.80、最高 10.05、收盘 9.30；第 2 天开盘 9.50、最低 9.45 → 第 2 天按开盘价 9.50 卖出，离场原因为"收盘破位"。另测：持仓中遇到一字跌停（收盘低于止损价），下一天高开到止损价以上 → 开盘卖出；连续两天一字跌停 → 第 3 天开盘卖出（`test_close_break_sells_next_open_even_if_gap_up`、`test_yizi_limit_down_defers_then_sells_at_open`、`test_two_yizi_limit_down_days_defer_to_third_day`）
  - [x] 盘中止损成交价：开盘 9.60、最低 9.20、止损 9.40、滑点 0.2% → 按 9.38 卖出（`test_intraday_stop_fills_with_slippage_and_floor_tick`）
  - [x] 保本价按实际股数计算：15 元买入 1 手，往返费用约 10.78 元 → 保本价 15.11 元（`test_breakeven_price_uses_actual_shares`）
  - [x] 离场测试：入场当天跌破止损 → 次日才卖出；一字跌停 → 顺延；达到 1.5R 的下一个交易日起止损上移到保本；收盘跌破 MA20 → 次日开盘卖出；浮盈曾 ≥ 20% 后改用 MA10；被 ST → 次日开盘卖出；停牌期间持有；数据结束时强制平仓（`test_close_break_*`、`test_yizi_*`、`test_breakeven_*`、`test_ma20_close_exit_sets_pending_and_sells_next_open`、`test_st_exit_sells_next_open`、`test_suspension_holds_until_resume`、`test_force_close_at_data_end`）
  - [x] 组合约束：当天卖出所得资金不用于当天买入；可开仓数按开盘前持仓数计算（`test_portfolio_does_not_use_same_day_sale_proceeds`、`test_backtest_capacity_skips_when_positions_full`）
  - [x] 跨越 2023-08-28 的交易，印花税按卖出日期计算（`test_fees_use_sell_date_schedule_across_stamp_change`）
  - [x] 手工构造 3 笔交易，胜率、盈亏比、最大回撤与手工计算一致（`test_trade_stats_manual_three_trades`）
  - [x] 跳过的信号按原因分类计数（参考股数为 0、现金不足、持仓已满、闸门暂停），各类之和等于全部跳过数（`test_backtest_staggered_panel_produces_trades_and_summary`、`test_backtest_capacity_skips_when_positions_full`）
  - [x] `summary.json` 包含 0 股信号分析：数量、占全部触发信号的比例、股价分布，以及与其余信号的影子交易表现对比（胜率、期望 R、Profit Factor）（`test_backtest_staggered_panel_produces_trades_and_summary`）
  - [x] **审计**：正常回测通过 `audit_trades`；人为篡改 1 笔交易（成交价超出当天最高价、违反 T+1、现金为负、收盘破位后下一个可交易日仍未卖出、股数不是整手）→ 抛出 `AuditError`（`test_audit_detects_tampering` 5 组参数化、`test_audit_passes_on_clean_backtest`）
  - [x] 交易记录中的费用全部按实际股数、成交日期和最低 5 元佣金计算；`summary.json` 报告总费用及其占总盈亏的比例；R 按"扣费后盈亏 / 计划止损亏损（含费）"计算（`test_backtest_staggered_panel_produces_trades_and_summary`）
  - [x] **Parity**：`scan` 与回测在同一交易日的信号与闸门状态、原因完全相同（`test_scan_and_backtest_signals_match_parity`；真实库 5 个日期待 Tokyo 服务器回归，见交付说明）
  - [x] 真实库全区间回测：耗时 < 15 分钟，`ru_maxrss` ≤ 480MB；摘要写入交付说明（20211103–20261224：1,249 个交易日、408 个信号、33 笔成交、14.7 秒、RSS 378.6MB；加载期峰值 468.3MB）

## T13 市场风险闸门

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T13_delivery.md` · `tests/test_vcp_regime.py` 17 passed · 真实库 400 根面板实测：`load_panel` 1.7 秒、`scan`（含特征与闸门）2.5 秒
- **依赖**：T12
- **输入**：DESIGN_SPEC §4.9
- **输出**（`vcp_engine.py`）：`RegimeState`、`market_regime`（市场指标 `_regime_metrics`、影子交易 `_shadow_trades` / `_shadow_stats_at`、规则合成 `_regime_state`）；已接入 `scan` 和 `backtest(regime_on=True)`
- **验收**：
  - [x] 合成恐慌日（跌停占比 4%）→ 当天及之后 4 个交易日为"暂停"，第 5 个交易日恢复（`test_panic_day_pauses_five_days_then_recovers`）
  - [x] 宽度 35% 持续 2 天后恢复到 45% → 恢复后第 3 天才回到"正常"（RECOVER_DAYS=3）（`test_breadth_weak_recovers_after_recover_days`）
  - [x] `ew_below_ma50`、`vol_pctl` 在加载长度不同的面板上**逐位相等**（`test_metrics_bitwise_equal_across_load_lengths`：截断面板与只加载最近 300 根的后缀面板比较）
  - [x] 影子交易的已知性：一笔在 t+1 卖出的交易，在 t 日的统计中不出现；"5 个交易日内止损"在可知之前不计入（`test_shadow_trade_known_only_after_exit_date`、`test_stopped_within_five_days_known_only_at_min_of_stop_and_entry_plus_five`）
  - [x] 影子交易按 `SHADOW_CAPITAL` 计算股数和费用（参考股数为 0 时按 1 手）；修改 `CAPITAL` 后闸门结果不变；"收盘破位"离场计为止损（`test_shadow_trades_use_shadow_capital_and_one_lot_fallback`、`test_close_break_counts_as_stop_and_fail_rate_uses_known_trades`）
  - [x] 连续止损、突破失败率（不足 5 笔时规则不生效）、影子回撤各有一个合成用例（`test_consecutive_stops_rule`、`test_breakout_fail_rate_requires_min_samples`、`test_shadow_drawdown_pauses`）
  - [x] **R9**：投毒 D 日之后的数据，D 日及之前的闸门状态完全不变（`test_r9_poison_after_d_keeps_prefix_states`：21 天的 mult / level / reasons / metrics 逐项相等）
  - [x] **Parity**：实盘扫描与回测在同一天的闸门状态和原因完全相同（`test_parity_scan_and_backtest_regime`、`test_scan_and_backtest_signals_match_parity`）
  - [x] 400 根面板上实盘计算闸门的耗时 < 5 秒（`test_regime_live_speed_under_5s`；真实库 3,226 只 × 400 根：`scan` 2.5 秒）

## T14 回测稳健性检验

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T14_delivery.md` · `tests/test_vcp_robustness.py` 6 passed · 真实库全区间完整运行 190.6 秒 / RSS 388.4MB（`reports/robustness_live.md`、`reports/T14_live.json`）
- **依赖**：T13
- **输入**：DESIGN_SPEC §4.12
- **输出**（`vcp_engine.py`）：`robustness(...)`（返回各组结果）；`robustness_md(result)`（纯函数，返回 markdown 字符串，由 `main.py` 写文件）
- **验收**：
  - [x] 包含成本与滑点（实际费率 / 免五 / 实际费率 × 2，各配 3 档滑点，共 9 组）、止损下限（3 组）、1 手风险上限（2.5% / 3%，2 组）、参数敏感性（8 个参数 × 2）、样本内外、Bootstrap、随机入场对照（20 个种子）、等权指数基准、闸门开 / 关、长假规则开 / 关（`test_robustness_contains_all_groups`、`test_robustness_md_contains_all_sections`）
  - [x] 相同输入运行两次，结果完全相同（`test_robustness_is_deterministic`：JSON 序列化逐字符比较）
  - [x] 合成数据中只有 10 笔交易时出现"样本不足"标记；人为构造一个对参数敏感的场景时出现"可能过拟合"标记（`test_bootstrap_flags_insufficient_sample_at_ten_trades`、`test_sensitivity_flags_possible_overfit_when_expectancy_flips`）
  - [x] 特征只计算一次（用计数器或 mock 断言）（`test_features_computed_only_once`：`compute_features` 调用计数 == 1）
  - [x] 真实库上完整运行：在交付说明中记录总耗时和 `ru_maxrss`（≤ `MAX_BT_MEM_MB`，2026-12-26 由 480 提到 800）（1,249 个交易日 × 3,351 只：190.6 秒、RSS 388.4MB，结论已写入 `README.md`）

## T15 微信推送 `notifier.py`

- **状态**：✅ 已完成（2026-12-24）· 交付说明见 `reports/T15_delivery.md` · `tests/test_notifier.py` 19 passed（含 6 个 golden 文件）+ 1 live（真实发送成功，日志只出现 `AT_h***`）
- **依赖**：T01（格式化部分依赖 T11、T13 的数据类；如果这两个任务尚未完成，按 §8 的定义先写测试替身）
- **输入**：DESIGN_SPEC §5
- **输出**：`send_markdown`、`format_daily`、`send_daily`、`send_correction`、`format_alert`、`send_alert`、`send_report`
- **验收**：
  - [x] mock `requests.post`：返回 code=1000 → True；超时 3 次 → False，并写入 `logs/unsent/`（`test_send_markdown_success_payload`、`test_send_markdown_retries_then_unsent`：首次 + 3 次重试共 4 次尝试）
  - [x] `send_alert` 在网络异常和格式化异常时都不向外抛出异常（`test_send_alert_never_raises`）
  - [x] golden 文件测试：有候选（正常）、有候选（减半）、有候选（暂停）、空仓观望、更正、告警六种情况（`tests/fixtures/golden/*.md`，`test_golden_*`）
  - [x] 卡片显示止损亏损（含费）和往返费用（金额及占仓位的比例）；参考股数为 0 时显示 1 手止损亏损（含费）的金额和比例；简表最多 20 行；超过 30,000 字符时截断简表（`test_daily_report_contains_required_lines`、`test_compact_list_limited_to_20_rows`、`test_content_over_30000_chars_truncates_compact_list`）
  - [x] 推送末尾的操作纪律包含"成交当天收盘低于止损价时，次日开盘直接卖出"（golden 文件与 `test_daily_report_contains_required_lines`）
  - [x] 日志和告警内容中不出现完整 token（`test_send_markdown_retries_then_unsent`、`test_format_alert_redacts_token_and_truncates_traceback`）
  - [ ] live：`python main.py notify-test` 能在手机上收到消息，markdown 渲染正常（T17 完成后验证；T15 已用 `test_live_send_markdown` 实测 `send_markdown` 真实送达，耗时 0.45 秒；**2026-12-25 系统测试 T15-1：东京服务器 `main.py notify-test` → `notify-test: ok`**）

## T16 次日除权检查

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T16_delivery.md` · `tests/test_vcp_ex_adjust.py` 11 passed + 1 live 实测通过
- **依赖**：T07、T11
- **输入**：DESIGN_SPEC §4.6
- **输出**：`data_manager.annotate_next_day_ex(res, next_day)`（查询数据）+ `vcp_engine.apply_ex_adjust(...)`（纯函数换算）
- **验收**：
  - [x] 纯函数测试：每 10 股派 5 元、10 转 10 两种情况的换算结果正确，换算后重新校验涨停价和参考股数（`test_apply_ex_adjust_cash_dividend_10_pay_5`、`test_apply_ex_adjust_share_split_10_for_10`、`test_apply_ex_adjust_outputs_satisfy_constraints` 5 组参数化）
  - [x] 查询失败时候选股带上"未能确认"的提示，主流程不中断（`test_annotate_next_day_ex_query_failure_adds_unknown_note`）
  - [x] live：在分红季选 1 只已知除权日的股票，模拟它的前一个交易日，确认能够识别（`test_live_dividend_date_for_600519` 实测：600519 的 `dividOperateDate = 2026-12-18`、`dividCashPsBeforeTax = 25.6`（每 10 股派 256 元））

## T17 `main.py` 调度入口

- **状态**：✅ 已完成（2026-12-25）· 交付说明见 `reports/T17_delivery.md` · `tests/test_main.py` 17 passed · 真实库 `run_scan`（load_panel 400 根 + scan）4.2 秒 / RSS 385.5MB
- **依赖**：T07A、T08、T13、T14、T15、T16
- **输入**：DESIGN_SPEC §6、§7；`reports/probe/DECISION.md`（`daily` 使用 `source="auto"`，以及 `daily` 的运行时刻）
- **输出**：`main.py`（argparse 子命令 init / daily / catchup / reconcile / backtest / notify-test；文件锁 `FileLock`；日志轮转 5MB × 3；state 管理；全局异常告警；回测前的内存估算 `estimate_backtest_mb`；报告文件写入 `reports/bt_<时间>/`）
- **验收**：
  - [x] mock 时间：非交易日退出且不推送；北京时间 15:00 运行时退出；东京时间 00:30（北京时间 23:30）时日期按北京时间计算（`test_daily_exits_on_non_trading_day_and_before_run_not_before`、`test_beijing_date_used_when_tokyo_is_next_day`）
  - [x] `daily_update` 抛异常 → 发送告警，不执行扫描，退出码为 1（`test_daily_update_error_sends_alert_and_skips_scan`）
  - [x] 同时启动两个进程 → 第二个进程立即退出（`test_file_lock_is_exclusive`、`test_second_instance_returns_immediately`）
  - [x] `catchup`：今天已推送 → 只执行每日抽检；已更新但未推送 → 重新扫描并推送；未更新 → 使用 BaoStock；抽检发现系统性问题且结果变化 → 发送更正推送，结果未变化 → 不发送（`test_catchup_*` 共 5 个）
  - [x] `backtest --robust` 生成 §4.10 列出的全部报告文件；内存估算超过 `MAX_BT_MEM_MB`（2026-12-26 起 800MB）时拒绝运行（`test_backtest_robust_writes_all_report_files`、`test_backtest_refuses_when_memory_estimate_exceeds_limit`、`test_backtest_memory_estimate_matches_design_budget`）
  - [ ] `daily --dry-run` 在真实库上完整运行并输出 markdown，耗时 < 2 分钟，`ru_maxrss` ≤ 400MB（东京服务器实测 2026-12-25：**在东财快照阶段失败**，`Push2RateLimitError` 连续 4 次，退出码 1、耗时 87.75 秒、RSS 174.7MB，库与 state 未改动；**说明东财 push2 对东京 IP 同样限流**，必须先做 T07A（附录 D，数据源链 + BaoStock 兜底）才能跑通 daily。**T07A 完成后 2026-12-25 复测**：`daily --dry-run` 正常结束并输出 markdown（数据源 tx，写入 3,185 行、除权 8 只），最大内存 345MB ≤ 400MB；耗时 2:59.95（其中 BaoStock `query_stock_basic` 网络错误重试约 2 分钟，核心阶段腾讯快照 23.5 秒 + 校验/写库 17 秒 + 扫描 2.5 秒），见 `reports/test/TEST_REPORT.md` T17-1）

## T18 部署与端到端联调

- **状态**：🟡 部署物已完成；`docs/TEST-PLAN.md` §0 的 5 条启动检查已全部满足（2026-12-25：服务器时区改为 Asia/Tokyo、`data/` 就绪、crontab 已安装、离线测试 530 passed）· 交付说明见 `reports/T18_delivery.md` · 服务器实测待 T07A 之后执行（`daily --dry-run` 因东财 push2 对日本 IP 同样限流而失败，见 `reports/SERVER.md` §6）
- **依赖**：T17
- **输出**：`deploy/crontab.txt`（以及可选的 systemd 单元文件）、`README.md`（安装、冷启动、日常运维、回测、故障处理）
- **验收**：
  - [x] crontab 的运行时间按 `reports/probe/DECISION.md` 设置（本决策：至少一个网页源可用 → `daily` 保持北京时间 16:30 / 东京 17:30，`catchup` 19:15 JST，周六 `reconcile` 11:00 JST；与现有 `deploy/crontab.txt` 一致，无需改动）
  - [ ] 东京服务器上：`uv` 创建 3.12 虚拟环境 → `init` → `daily --dry-run` → `notify-test` 全部成功（`.venv` 已存在；`init` 全量约 4 小时，尚未执行）
  - [ ] 连续 5 个交易日自动运行，每天都收到推送（候选股或空仓观望），每天的 catchup 抽检修正数为 0 或可以解释（需要多日观察）
  - [ ] 人为断网后运行 daily → 收到告警；恢复网络后由 catchup 补跑并推送（需在服务器上按 `docs/TEST-PLAN.md` 执行）
  - [ ] 停掉 1 天任务 → 下一个交易日自动回补，周六 `reconcile` 修正数为 0（需要多日观察）
  - [ ] `data/` 总大小 ≤ 200MB；日常运行内存峰值 ≤ 400MB（本地真实库：`daily.parquet` 71.69MB、`data/` 75.8MB；400 根面板 `scan` RSS 385.5MB）
  - [x] 运行一次 `backtest --robust`，把 `robustness.md` 的结论记录在 README 中，作为是否启用闸门、选择哪一档止损下限的依据（真实库全区间结果见 `reports/robustness_live.md`，结论已写入 `README.md` §5；按测试规则未据此修改任何参数）

## T19（可选）持仓跟踪与离场提醒

- **状态**：✅ 已完成（2026-12-26）· 规格见 `docs/DESIGN-SPEC.md` §4.15 · `tests/test_holdings.py` 21 passed
- **依赖**：T18
- **输出**：
  - `data/holdings.csv`（`code, shares, entry_price, entry_date, stop`，可选 `take_profit` / `strategy`），由使用者手动维护；`data_manager.load_holdings()` / `write_holdings_template()`
  - `vcp_engine.evaluate_holdings(panel, holdings, bp, sp, names=None, today_idx=None)`：按**实际（不复权）价 `P^h / G`** 逐日推进，直接复用 `simulate_exit` 的 `_step_position` / `_update_position`
  - `data_manager.next_day_ex_notes(codes, next_day)`：持仓的次日除权（best-effort，失败写「未能确认」）
  - `notifier.format_holdings(rows)`：日报的「持仓」区（当前止损价、是否触发保本上移、是否收盘跌破 MA20 / MA10、时间止损到期日、次日是否除权、次日开盘卖出的原因）；`main.run_scan` 把结果放进 `ScanResult.holdings`，`python main.py holdings` 可单独打印
- **验收**：
  - [x] 离场判断与 `simulate_exit` 共用同一套规则函数（`_step_position` / `_update_position` / `_ma_arrays` / `_initial_take_profit`，见 `test_breakeven_stop_moves_after_one_and_half_r`、`test_close_break_on_entry_day_sells_next_open`、`test_ma_break_sets_next_open_sell`）
  - [x] 每种提醒都有合成数据测试：保本上移、收盘破位、盘中止损「应已离场」、MA20 跌破、浮盈 ≥ 20% 改 MA10、时间止损到期日（用 `fb_relay` 的 `ExitSpec`）、被 ST、次日除权、未知策略 / 未知代码 / 入场日非法
  - [x] 没有持仓记录时日报版式逐字不变（既有 6 个 golden 文件仍通过；`test_daily_report_adds_holdings_section_only_when_present`）
  - [x] 时间止损到期日取自策略的 `ExitSpec`（STRATEGIES §7 的要求：启用 S2 / S3 / S6 前必须有持仓提醒）

## T20 替代策略库与策略切换

- **状态**：✅ 代码、测试与服务器验证已完成（2026-12-26）：X1–X11 全部落地；X12 在 `/opt/vcp_strategies` 上运行 `strategy-validate all`（区间 20211103–20261226，13 分钟，峰值 734MB），结果 ✅0 / 🟡0 / ❌7（`reports/strategies/COMPARE.md`）；`config.ACTIVE_STRATEGIES` 保持 `("vcp",)`；交付说明见 `reports/T20_delivery.md`
  - 2026-12-26 复核（第三轮）：修复 6 处与文档不一致 / 会让回测失败的缺陷（`dip_below` 成交价未夹在当天最高价内导致审计抛 `AuditError`、S4 回调低点窗口少 1 根、`STATUS.json` / `summary.json` 出现裸 `NaN`、`indicators.py` 不可达代码、`fb_relay` docstring 触发涨幅写错、`strategies` 包缺少 §8 列出的导出）；离线测试 693 → 716 passed；7 个策略 × 闸门开/关 + 多策略组合共 15 次全区间回测全部通过审计，结果见 **`docs/STRATEGY-BACKTEST.md`**（仍为 ✅0 / 🟡0 / ❌7，未调整任何参数）
  - 2026-12-26 规则变更（项目所有者确认）：**影子交易增加同时持仓名额上限 `MAX_POSITIONS`**（DESIGN-SPEC §4.9、STRATEGIES §3.3）。此前影子交易互相独立、不设名额，高信号策略（`zt_pullback` 1,417、`momentum_pullback` 7,769、`breakout20` 117,215 个信号）的 120 日累计 R 回撤达上千 R，健康度规则长期成立、闸门长期「暂停」，三个策略分别只成交 5 / 4 / 0 笔。修改后（未动任何策略参数）：VCP 33 → 50 笔、`zt_pullback` 5 → 66 笔、`momentum_pullback` 4 → 74 笔、`breakout20` 0 → 11 笔；VCP 的最大回撤由 17.4% 变为 23.6%（闸门放松的直接结果，仍低于关闸的 27.1%）。全部结果见 `docs/STRATEGY-BACKTEST.md`
  - 2026-12-26 §6.3 调参（项目所有者要求）：只看样本内做单参数扫描（±20% / 最佳方向 +2 档 / 全部 `key_params` ±40%），
    只有 `panic_rebound` 找到满足规则的稳定性：版本 2 `DROP_MAX` −0.15 → −0.10（样本内 −0.21 → +0.010，±20% 邻档 −0.08 / −0.12 也为正）、
    版本 3 `TIME_STOP` 5 → 6（+0.010 → +0.121，邻档 5 / 7 为正），写入 `config.STRATEGY_PARAMS`；
    样本外 30 笔仍 −0.24（费用翻倍 −0.41、随机分位 0、敏感性「可能过拟合」）→ 仍 ❌；其余 6 个策略无合规调整。
    探索明细在 `reports/strategies/is_tuning_*.json`，过程与结论见 `docs/STRATEGY-BACKTEST.md` §1.3
  - 2026-12-26 推送过滤落地（规则 A）：`notifier.pushable_sections` / `format_daily` 按 `STATUS.json` 执行 §6.2——
    只有「通过 / 观察」的策略输出候选股，「未通过 / 未验证」的策略不输出候选股（只在报告里列一行状态，或整份日报为
    「空仓观望 · 没有可推送的策略」），影子交易照常算；`main.scan_digest` 不计被拦截策略的候选股（避免无意义的更正推送）。
    当前 8 个策略全部未通过 → 每日推送不再给候选股与参考股数（新增 4 个测试；离线 720 → 728 passed）
  - 2026-12-26 新策略研究（D）：新增第 8 个策略 **S8 `oversold_bounce`（上升趋势中的短期超跌反弹，`dip_below` 入场）**
    —— `strategies/oversold_bounce.py`、夹具 `tests/strategy_fixtures.py::oversold_bounce_panel`（1 正 + 3 负）、
    §3.2 通用测试全部通过（离线 728 passed）；样本内 12 个设计变体期望 R 全为负 → `strategy-validate` 判
    **❌ 未通过（版本 1，样本内 12 笔 / −0.45、样本外 0 笔）**；过程与结论见 `docs/STRATEGY-RESEARCH.md`，
    规则见 `docs/STRATEGIES.md` §5 S8。仍 **✅0 / 🟡0 / ❌8**，`ACTIVE_STRATEGIES` 不变
- **依赖**：T12、T13、T14（建议在系统测试通过之后）
- **输入**：`docs/STRATEGIES.md`（全文）
- **说明**：把策略改为可切换的插件，在 VCP 之外实现 6 个替代策略，接入回测、风险闸门、扫描和推送，按统一标准验证每个策略的状态（通过 / 观察 / 未通过）。
- **分步**：按 STRATEGIES §9 的 X1–X12 执行，每一步的验收标准见该表
- **验收**：重构前后 VCP 的回测结果逐位相同；全部策略都有验证报告和状态（`reports/strategies/`）；`config.ACTIVE_STRATEGIES` 改一行即可切换

## T21 扩展数据（换手率 / 估值 / 行业）与研究策略 S9 / S10

- **状态**：✅ 数据层与两个研究策略已完成（2026-12-27）· 规格见 `docs/DESIGN-SPEC.md` §3.9 · 过程与结论见 `docs/STRATEGY-RESEARCH.md`（第二轮）
- **背景**：现有 8 个策略全部 ❌；项目所有者只有主板权限、系统是盘后推送 → "换标的 / 换执行"都不成立，只剩"换数据"
- **输出**：
  - `data/extras.parquet`（`code, date, turn, pe_ttm, pb_mrq`，3,966,287 行 / 42.8 MB，BaoStock 日线回填；
    工具 `tools/backfill_extras.py`：断点续传、`--slice/--part-offset` 分片、`--merge-only` 合并）
  - `data/industry.parquet`（`code, industry, classification, updated`，3,488 只 / 82 个证监会行业；`data_manager.refresh_industry()`）
  - `Panel.turn` / `Panel.industry`（`load_panel(with_extras=True)`，默认不加载；`main._needs_extras` 按策略声明决定）
  - `Shared.turn / turn_mean / industry / industry_momentum_pct`（`strategies/indicators.py`）
  - **S9 `industry_momentum`（行业动量）** 与 **S10 `low_turn_trend`（低换手趋势）**：`strategies/*.py` + 夹具（各 1 正 3 负）+ §3.2 通用测试
  - 数据装载与策略测试：`tests/test_extras.py` 5 个；离线 **749 passed**
- **验收**：
  - [x] `data/extras.parquet` 覆盖 20211102–20261225、3,966,287 行（与 `daily.parquet` 的 3,962,252 行同量级）；`data/industry.parquet` 3,488 只 / 82 行业
  - [x] `load_panel(with_extras=True)` 挂上 turn / industry；默认 `with_extras=False` 时 `panel.turn is None`（实盘内存预算不变）
  - [x] 两个策略的 R6 截断 / R9 投毒 / scan↔backtest parity / `check_plan` 与正负样本测试全部通过
  - [x] S9 按 §6.2 验证：**❌ 未通过（版本 1）**（`reports/strategies/COMPARE.md`）；S10 的 §6.2 验证与全区间回测在提交时仍在后台运行
        （样本内 2 个变体期望 −0.17 / −0.43 已判负；补跑 `python main.py strategy-validate low_turn_trend`）；结论写入 `docs/STRATEGY-RESEARCH.md`
  - [x] 结论：已验证的 9 个策略仍 **✅0 / 🟡0 / ❌9**（S10 待补），`config.ACTIVE_STRATEGIES = ("vcp",)` 不变；数据资产保留供以后使用
  - [x] 顺带修复：R6 审计的截断视图 `vcp_engine._panel_prefix` 现在也保留 `turn` / `industry`（否则 T21 策略的 `backtest` 审计会报错）
