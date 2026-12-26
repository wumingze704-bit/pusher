# T08 补跑、每日抽检、周对账 —— 交付说明

- 完成日期：2026-12-25
- 状态：**离线通过**（`tests/test_reconcile.py` 8 passed；live 项待真实库运行，见 §4）
- 依据：DESIGN_SPEC §3.6；TASKS T08

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 抽样集合 = 当天除权的股票 + 当天复牌的股票 + 随机 200 只；同一天多次运行抽到相同的股票 | ✅ | `test_sample_codes_deterministic_and_includes_ex_and_resumed`（随机种子 = 日期；`600050/600051` 一定包含在内；换一天种子变化） |
| BaoStock 当天数据未就绪 → 改为检查上一个交易日，并记录日志 | ✅ | `test_sample_check_falls_back_to_prev_day_when_today_not_ready`（每只请求两次：先今天 0 行，再上一个交易日；`check_date == PREV`，警告含「未就绪」） |
| 注入 2 只股票的 close 不一致 → 以 BaoStock 为准覆盖，返回修正明细 | ✅ | `test_sample_check_overwrites_mismatched_close_with_baostock`（`mismatch_rows=2`、`ratio=2/60`、`details` 含 600000/600001、库中 close 已按 BaoStock 覆盖） |
| 注入 > 5% 的不一致 → 返回"系统性问题"标志，并重拉全市场当天数据 | ✅ | `test_sample_check_systemic_mismatch_refetches_market_day`（4/60 = 6.7% → `systemic=True`，警告「重拉全市场」，库中 4 只被改错的股票恢复为 BaoStock 值） |
| volume 差 99 股视为一致，差 1,000 股且超过 0.1% 视为不一致 | ✅ | `test_sample_check_volume_and_amount_tolerances`（+99 一致、+1000 不一致、amount +1% 不一致） |
| `reconcile` 补齐缺失行、修正不一致行；不是每月第一个周六时不执行跨源核对 | ✅ | `test_reconcile_fills_fixes_and_runs_crosscheck_only_first_saturday`（补齐 2 行、修正 1 行、`cross_check(50)` 调用 1 次、state 更新）、`test_reconcile_skips_crosscheck_on_other_saturdays`（第二个周六不调用、`last_crosscheck_month` 不变） |
| live：在真实库上运行 `reconcile()`，修正数为 0 或可以解释 | ⏳ | 需对 3,351 只 × 10 个交易日走一遍 BaoStock（约 10–20 分钟），在东京服务器执行；见 §4 |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py` | `_to_cents_frame`、`_ours_window`、`_row_diff_reason`、`_compare_day_rows`、`_sample_codes`、`_fetch_day_bars`、`_refetch_market_day`、`daily_sample_check`、`_is_first_saturday`、`reconcile`（以及 `_SAMPLE_MAX_MISMATCH=0.05`、`_VOLUME_TOL_ABS=100`、`_VOLUME_TOL_REL=0.001`、`_AMOUNT_TOL_REL=0.005`、`_CHECK_DETAIL_ROWS=20`） |
| `tests/test_reconcile.py` | 8 个 mock 测试：抽样 1、每日抽检 5（一致 / 覆盖 / 容差 / 未就绪回退 / 系统性问题）、周六对账 2 |
| `main.py`（T17） | `catchup` 调用 `daily_update(source="bs")` + `daily_sample_check`，抽检系统性问题时按摘要决定是否发更正推送；`reconcile` 推送对账周报 |

## 3. 实现要点

- **比较口径**（`_compare_day_rows`）：库中行与 BaoStock 行按 `(code, date)` 外连接；OHLC 与 preclose 必须完全相等（整数分），volume 容差 `max(100 股, 0.1%)`，amount 相对误差 ≤ 0.5%；库中缺失的行（right_only）与 BaoStock 没有的行（left_only）都算不一致并给出原因文字。
- **覆盖方式**：不一致时用 `normalize_bars(frame)` + `_merge_new_rows` 按主键 upsert，以 BaoStock 为准；`replaced` 返回写入行数。
- **抽样**：`_sample_codes` 用 `np.random.default_rng(today)` 从当日活跃代码里抽 `SAMPLE_CHECK_N` 只，再并入 `report.ex_events` 与 `report.resumed` 的代码，排序去重（同一天可复现）。
- **未就绪回退**：`daily_sample_check` 先查 `today`，返回 0 行时改为 `cal.prev_open(today)` 并记警告（日志 + 返回结果）。
- **对账**：`reconcile(days=10)` 用 `_active_codes(meta, start, end)` 拉取全部活跃代码在窗口内的日线；库中多出的行（BaoStock 没有）不删除、记警告（`ours_only`）；每月第一个周六（`_is_first_saturday`）附带 `cross_check(CROSS_CHECK_N)` 并写 `last_crosscheck_month`。

## 4. 尚未解决 / 注意事项

1. **live 对账未执行**：`reconcile()` 需要对全市场 3,351 只各发一次 10 天区间的 BaoStock 请求（约 10–20 分钟），本机链路不稳定（T05 实测单只 2.2 秒），留待东京服务器执行（`docs/TEST-PLAN.md` T08-4）。
2. `reconcile` 不删除库中多出的行（只记警告 `库中有 N 行 BaoStock 没有（未删除，请人工核对）`），符合「不擅自删数据」的原则。
3. `daily_sample_check` 的系统性问题判定只看抽样比较的不一致比例（> 5%），不含其他指标；重拉全市场后由 `main.catchup` 的摘要比较决定是否发更正推送。
