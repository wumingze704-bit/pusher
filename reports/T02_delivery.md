# T02 交易日历、BaoStock 会话与股票元数据 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（本机 Python 3.12.10：`tests/test_data_manager.py` 38 passed；live 2 项实测通过）
- 依据：DESIGN_SPEC §2.3、§2.4、§3.1、§3.2；TASKS T02

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `is_main_board` 前缀判定 | ✅ | `test_is_main_board`（15 个代码，含 000001=1、002001=2001 这类整数丢前导零的情况） |
| 日历 `prev_open / next_open / nth_back` 跨周末/跨国庆 | ✅ | `test_calendar_prev_next_open_across_weekend_and_holiday`、`test_calendar_nth_back`（fixture：2025-09-25…10-10，10-01~10-08 休市） |
| 回退顺序：BaoStock → 新浪 → 缓存；仍失败抛错 | ✅ | `test_get_calendar_prefers_baostock / falls_back_to_sina / uses_cache_and_warns / stale_cache_raises / no_cache_no_source_raises / refresh_false_skips_sources` |
| `bs_query`：非 0 错误码 → 重新登录后成功 | ✅ | `test_bs_query_relogin_on_error_code`（`10002007`） |
| `bs_query`：读到一半报错 → 丢弃已读部分 | ✅ | `test_bs_query_mid_read_error_discards_partial`（前 2 行后置错误码，返回重试后的完整 4 行） |
| `bs_query`：`socket.timeout` → 重新登录重试 | ✅ | `test_bs_query_socket_timeout_relogin` |
| `bs_query`：连续重试失败 → `DataSourceError`，不返回空表 | ✅ | `test_bs_query_raises_after_retries_never_empty`（`BS_RETRIES=2` → 3 次尝试、3 次登录） |
| `bs_query`：第 200 次请求后登录次数 +1 | ✅ | `test_bs_query_relogin_every_200_requests`（logins=2，relogins=1，原因含 “200”） |
| 本地哑 socket 超时测试（2 秒） | ✅ | `test_bs_query_timeout_with_silent_local_socket`：`BS_TIMEOUT=2` → **2.03 秒**抛出 `DataSourceError`（`error_code=10002007`） |
| live：2025-10-01 非交易日 / 2025-09-30 交易日 | ✅ | `test_live_calendar_2025_october` + 手工复测：来源 `baostock`，1,701 个交易日，覆盖到 20261231，耗时 11.5s |
| live：`refresh_meta_safe()` 3,000–3,600 只主板、含已退市 | ✅ | `test_live_refresh_meta_safe` + 手工复测：**3,490 只**，其中 `out_date > 0` **297 只**，耗时 34.2s |

## 2. **baostock 是否遵守 `socket.setdefaulttimeout`：是**

- baostock 0.9.4 的 `baostock/util/socketutil.py::SocketUtil.connect()` 创建 `socket.socket(...)` 后直接 `connect(...)`，未显式传 `timeout`；`send_msg()` 的 `recv()` 同样没有 timeout。
- 用本地哑 socket（只 accept 不回复）实测：登录阶段在 `BS_TIMEOUT=2` 秒时被 `socket.timeout` 打断，`bs_query` 在 2.03 秒按网络错误处理（登录返回 `10002007`），不会卡死。
- 因此 `bs_query` 在每次登录前调用 `socket.setdefaulttimeout(config.BS_TIMEOUT)`，并在登出时恢复进入会话前的默认超时（避免污染进程内其它 socket）。

## 3. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T02 部分） | `DataSourceError / DataIntegrityError`；`bs_session()`（可嵌套）、`bs_query()`（B1–B6）、`bs_stats()`、`reset_bs_stats()`；`Calendar` + `get_calendar()`（BaoStock `query_trade_dates` → AKShare `tool_trade_date_hist_sina` → `calendar.parquet` 缓存）；`is_main_board / parse_bs_code / to_bs_code`；`refresh_meta_safe()` + `meta.parquet`；按 §8 先定义 `Panel`、`UpdateReport` 供后续任务使用 |
| `tests/test_data_manager.py` | 38 个单元测试（不联网）+ 2 个 live 测试 |
| `docs/TASKS.md` | T02 状态与验收勾选 |

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T02-1 | 模块级常量 `_CALENDAR_HISTORY_DAYS=2555`（回看约 7 年）、`_CALENDAR_FORWARD_DAYS=30`、`_BS_BACKOFF_BASE=1.0` 放在 `data_manager.py`，未改动 T01 的 `config.py` | §9 没有这三个参数；7 年是覆盖 `RETENTION_BARS=1250` 个交易日的自然日上限，30 天对应 §3.2 的日历覆盖要求，1s/2s/4s 来自 §2.4 B4 |
| D-T02-2 | `calendar.parquet` 在 schema metadata 里保存 `covers_until` 与 `source`；“缓存是否覆盖今天”按 `covers_until` 判断（自然日口径） | §3.2 只定义 `date / is_open` 两列，而“覆盖到今天 + 30 个自然日”需要记住覆盖终点；周末/节假日也能正确判断 |
| D-T02-3 | `nth_back(d, n)` 语义：d 为交易日则含 d（n=0 返回 d），d 非交易日则取其之前最近的交易日作为起点 | §8 未细化；这个口径与 §3.4“倒数第 1250 个交易日”一致，文档写在 `Calendar` docstring 中 |
| D-T02-4 | `bs_session()` 支持嵌套（内层复用同一连接、最外层退出才登出）；首次失败时 `bs_query` 会自动惰性登录（`initial`） | 冷启动/对账会在外层开一个长会话，内部函数（`get_calendar`、`refresh_meta_safe`）又要开会话，嵌套避免反复登录 |
| D-T02-5 | 新增 `bs_stats()`（报告快照）与 `reset_bs_stats()`（测试隔离） | B6 要求把重新登录次数和原因写进任务报告；后者只用于测试复位状态 |
| D-T02-6 | 失败重试次数按 `config.BS_RETRIES`（默认 3 → 首次 + 3 次重试） | §2.4 B4“最多 3 次重试”与 §9 `BS_RETRIES=3` 对齐 |
| D-T02-7 | 日历只保留交易日数组（`Calendar.dates`），`all_dates` 仅用于把 `is_open=0` 的行写进缓存文件 | §8 的 `Calendar` 只要求 `dates`；缓存文件仍保留自然日标记 |
| D-T02-8 | live 日历测试直接把缓存写进项目 `data/`（gitignored）；live 元数据测试改用临时目录 | 保留真实日历缓存便于后续任务；元数据只做数量/退市校验，不污染仓库 |

## 5. 尚未解决 / 注意事项

1. 新浪备用日历只有交易日（没有 `is_open=0` 的行），`covers_until` 取最后一个交易日；跨年时（11–12 月之后）最后一个已知交易日可能不足“今天 + 30 天”，此时下一次运行会优先尝试 BaoStock，只有两者都失败才走缓存。
2. `bs_query` 的请求间隔按 `time.monotonic()` 计算，测试里通过 `monkeypatch config.BS_MIN_INTERVAL=0` 加速；生产默认 0.05 秒（B1）。
3. baostock 库自身在登录/失败时会 `print` 中文信息，无法从我们这边关闭；本项目模块只用 `logging`。
4. `refresh_meta_safe()` 每次全量覆盖 `meta.parquet`（3,490 行，约 56KB），按 `code` 去重排序后写入。
