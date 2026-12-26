# T17 `main.py` 调度入口 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过（离线）**（`tests/test_main.py` 17 passed；真实库 `run_scan` 4.2 秒 / RSS 385.5MB；`daily --dry-run` 的 `daily_update` 段待东京服务器验证）
- 依据：DESIGN_SPEC §6、§7；TASKS T17

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| mock 时间：非交易日退出且不推送；北京时间 15:00 退出；东京时间 00:30 按北京时间算日期 | ✅ | `test_daily_exits_on_non_trading_day_and_before_run_not_before`（2024-01-06 周六、2024-01-02 15:00 都返回 0 且未推送）、`test_beijing_date_used_when_tokyo_is_next_day`（东京 2024-01-03 00:30 → 北京 20240102 23:30） |
| `daily_update` 抛异常 → 发送告警、不执行扫描、退出码 1 | ✅ | `test_daily_update_error_sends_alert_and_skips_scan`（`send_alert("update", …)` 1 次，`run_scan` 未调用，返回 1） |
| 同时启动两个进程 → 第二个立即退出 | ✅ | `test_file_lock_is_exclusive`（第二个 `FileLock.acquire()` 为 False，释放后可再拿）、`test_second_instance_returns_immediately`（锁被占用时 `main(["daily"])` 返回 0 且不调用交易日历） |
| `catchup` 四个分支：已推送 → 只抽检；已更新未推送 → 重扫并推送；未更新 → BaoStock 补跑；抽检系统性问题且结果变化 → 更正推送，未变化 → 不发送 | ✅ | `test_catchup_already_pushed_runs_only_sample_check`、`test_catchup_updated_but_not_pushed_rescans_and_pushes`、`test_catchup_not_updated_uses_baostock_then_pushes`、`test_catchup_systemic_issue_sends_correction_when_result_changes`、`test_catchup_systemic_issue_no_correction_when_result_same` |
| `backtest --robust` 生成 §4.10 列出的全部报告文件；内存估算 > 480MB 拒绝运行 | ✅ | `test_backtest_robust_writes_all_report_files`（8 个文件齐全：summary / trades / equity / signals / shadow / regime / audit / robustness.md，audit.ok = True）、`test_backtest_refuses_when_memory_estimate_exceeds_limit`（10,000 只 × 1,250 天 → 估算 1,192MB > 480，返回 1 且未加载面板）、`test_backtest_memory_estimate_matches_design_budget`（3,400 × 1,250 → 405.4MB） |
| 其他 | ✅ | `test_daily_dry_run_prints_report_and_does_not_push`（输出「空仓观望」，不推送、不写 last_push_date）、`test_daily_exits_when_cold_start_not_done`（冷启动未完成 → 告警 + 返回 1）、`test_notify_test_command`、`test_scan_digest_changes_with_candidates` |
| `daily --dry-run` 在真实库上完整运行、耗时 < 2 分钟、RSS ≤ 400MB | 🟡 | 真实库分段实测：`load_panel(400)` 1.7 秒 + `scan`（特征 + 闸门）2.5 秒、RSS 385.5MB；`daily_update` 需要当天（2026-12-25）的东财快照，本机 IP 被限流、当日数据未入库，待东京服务器执行 |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `main.py` | `_now / _beijing / _today`（一律按 `config.TZ`）、`setup_logging`（`logs/app.log` 5MB × 3 + 控制台）、`FileLock`（POSIX `fcntl.flock` / Windows `msvcrt.locking`，非阻塞）、`_with_lock`、`scan_digest`、`load_names`、`run_scan`、`_record_push`、`cmd_init`、`cmd_daily`、`cmd_catchup`、`cmd_reconcile`、`format_reconcile`、`estimate_backtest_mb`、`_trading_days_between`、`_write_backtest_report`、`backtest_md`、`cmd_backtest`、`cmd_notify_test`、`build_parser`、`main` |
| `tests/test_main.py` | 17 个测试：时间 2、锁 2、告警 / 冷启动 / dry-run 3、catchup 5、回测报告与内存 4、摘要与 notify-test 2（共 18 个断言点，1 个为参数化辅助） |
| `deploy/`（T18） | `crontab.txt`、`vcp-daily.service`、`vcp-daily.timer` |

## 3. 实现要点

- **daily 流程**（§6.2）：`_today()` → `get_calendar()` 判交易日 → 15:30 时间闸门（`--force` 跳过）→ 冷启动未完成即告警退出 → `refresh_meta_safe()` → `daily_update(today, force=…)` → `run_scan`（`load_panel(LIVE_LOAD_BARS, today)`，断言面板最新日期 == 今天）→ `send_daily` 成功后写 `last_push_date / last_push_digest`。任何阶段异常：`send_alert(stage, exc)` 并返回 1，**不推送候选股**。
- **catchup**：`last_update_date != today` → `daily_update(today, source="bs")` 后扫描并推送；否则 `last_push_date != today` → 重扫 + 推送；随后总是执行 `daily_sample_check`，`systemic=True` 时重新扫描并与 `last_push_digest` 比较，不同则 `send_correction`。
- **文件锁**：`data/.lock`，拿不到锁直接记录日志并返回 0（第二个实例不做事）。
- **日志**：`RotatingFileHandler(maxBytes=5MB, backupCount=3)`；`setup_logging` 幂等（handler 带 `_vcp_handler` 标记）。
- **内存估算**：`estimate_backtest_mb(n_codes, n_bars) = n_codes × n_bars × 100 B / 1MB + 40MB`（§3.8：1,250 × 3,400 ≈ 430MB → 估算 405MB + 40 = 445MB < 480MB），超过 `MAX_BT_MEM_MB` 时打印原因并返回 1，不加载面板。
- **报告**：`reports/bt_<北京时间时间戳>/`，`summary.json` / `trades.csv` / `equity.csv` / `signals.csv` / `shadow.csv` / `regime.csv`（utf-8-sig）/ `audit.json`；`--robust` 追加 `robustness.md` 与 `robustness.json`；AuditError 单独捕获并告警（stage = "audit"）。
- **notify-test**：调用 `notifier.send_markdown`，打印 `notify-test: ok/failed`，返回 0/1。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T17-1 | `FileLock` 自己实现（POSIX `fcntl.flock`、Windows `msvcrt.locking`），锁文件 `data/.lock` | §6.2 只写 `fcntl.flock`；本机是 Windows，需要可测试的跨平台实现 |
| D-T17-2 | `cmd_daily` 的 `--force` 同时跳过 15:30 时间闸门并传给 `daily_update(force=True)` | §6.1 只写了 `--force`；两处语义一致（强制重复执行） |
| D-T17-3 | 冷启动未完成时 `daily` / `catchup` 返回 1 并发送告警；`daily` 仍允许 `--dry-run` 之外的所有参数 | §7「冷启动未完成时 daily 直接退出并告警」 |
| D-T17-4 | `catchup` 在「已更新但未推送」分支构造 `UpdateReport(date=today, source=state.last_source)` 用于推送头部的数据源显示 | 没有当天快照的统计信息；只影响展示 |
| D-T17-5 | 回测区间 `[start, end)`，`--end` 为不含；`load_panel(n_bars=RETENTION_BARS, end_date=end)` | §6.1 的 `--start/--end` 未说明是否含端点；与 `vcp_engine.backtest` 的 `[start, end)` 保持一致 |
| D-T17-6 | 回测报告目录名带秒级时间戳 `bt_YYYYMMDD_HHMMSS`（北京时间） | §4.10 写 `reports/bt_<时间>/` |
| D-T17-7 | `_backtest_core` 的 `regime_states` 参数供 T14 复用；`main.py` 只用公开 `ve.backtest` | D-T12-6 |
| D-T17-8 | `scan_digest` 取 sha256 前 16 位，包含 `date`、`regime.mult` 与每只候选股的 `code / trigger / buy_limit / stop / ref_shares` | §3.6 只要求「用 last_push_digest 比较」 |

## 5. 尚未解决 / 注意事项

1. `daily --dry-run` 的 `daily_update` 段未在本机对真实数据跑通（东财快照被本机 IP 限流、2026-12-25 当日数据尚未入库）；在东京服务器上执行 `python main.py daily --dry-run` 即可完成该验收（见 `docs/TEST-PLAN.md` T17-1）。
2. 未发送真实的 `notify-test`（避免在未告知的情况下推送消息）；代码路径与 T15 的 `send_markdown` 已单测，T15 的 live 验收已在 T15 用 `test_live_send_markdown` 实测过。
3. `daily_update` 目前用默认 `source="em"`；按 `docs/DATA-PLAN.md`（T07A，尚未执行）的计划未来会改为 `source="auto"` 的数据源链，届时只需改这一处调用。
