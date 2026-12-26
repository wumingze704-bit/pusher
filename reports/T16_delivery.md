# T16 次日除权检查 —— 交付说明

- 完成日期：2026-12-25
- 状态：**通过**（`tests/test_vcp_ex_adjust.py` 11 passed + 1 live 实测通过）
- 依据：DESIGN_SPEC §4.6；TASKS T16

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 纯函数：每 10 股派 5 元的换算结果正确，重新校验涨停价与参考股数 | ✅ | `test_apply_ex_adjust_cash_dividend_10_pay_5`（close 12.30、红利 0.50 → k = 11.80/12.30；trigger 12.35 → **11.84**、buy_limit → **11.95**、stop → **11.41**、limit_up_next = 涨停价(11.80) = **12.98**、ref_shares = `position_size(11.95, 11.41, …)`） |
| 纯函数：10 转 10 的换算结果正确 | ✅ | `test_apply_ex_adjust_share_split_10_for_10`（k = 0.5：trigger **6.17**、buy_limit **6.23**、stop **5.95**、limit_up_next = 涨停价(6.15) = 6.77、ref_shares 大于原值） |
| 换算后仍满足价格约束（整数分比较）、止损 4%–8%、股数整手 | ✅ | `test_apply_ex_adjust_outputs_satisfy_constraints`（5 组 close / 红利 / 送转参数化：stop < trigger ≤ buy ≤ 涨停价(ref)、stop > 跌停价(ref)、stop_pct ∈ [4%, 8%]、1 手成本 = 100 × 限价） |
| 查询失败时候选股带「未能确认」提示，主流程不中断 | ✅ | `test_annotate_next_day_ex_query_failure_adds_unknown_note`（`_dividend_rows` 抛 `DataSourceError` → 每个候选股 plan.notes 追加「⚠ 未能确认明日是否除权，请在 App 中核对」，参数不变，next_date 仍写入） |
| 命中除权日 → 参数换算 + 「已换算」备注；未命中不变；无候选股只写 next_date | ✅ | `test_annotate_next_day_ex_adjusts_plan`（dividOperateDate = 2026-12-18 → trigger 11.84、stop 11.41、notes 含「⚠ 明日除权除息，参数已换算」，原对象未被修改）、`test_annotate_next_day_ex_no_event_and_no_candidates` |
| live：已知除权日的股票能够识别 | ✅ | `test_live_dividend_date_for_600519`（2026-12-25 实测：600519 的 `dividOperateDate = 2026-12-18`、`dividCashPsBeforeTax = 25.6`（每 10 股派 256 元）、`dividStocksPs = 0`） |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py` | `apply_ex_adjust`、`_plan_output`、`EX_NOTE_ADJUSTED = "⚠ 明日除权除息，参数已换算"`、`EX_NOTE_UNKNOWN = "⚠ 未能确认明日是否除权，请在 App 中核对"` |
| `data_manager.py` | `annotate_next_day_ex`、`_dividend_rows`（`query_dividend_data`，当年 + 上一年，走 `bs_query`）、`_ex_event_on`、`_close_cents_on`、`_note_plan`、`_EX_CASH_COLUMNS` / `_EX_STOCK_COLUMNS` |
| `tests/test_vcp_ex_adjust.py` | 11 个离线测试（换算 4、约束参数化 5 组、非法输入 1）+ 1 个 live |
| `main.py`（T17） | `run_scan` 在扫描后调用 `cal.next_open(today)` 与 `dm.annotate_next_day_ex`，失败只记日志并把 `next_date` 写回 |

## 3. 实现要点

- **换算公式**（§4.6）：`ref = (close_t − cash_ps) / (1 + share_ratio)`、`k = ref / close_t`；`trigger / buy_limit / stop` 各乘 k 后 `floor_tick`；`limit_up_next` 与涨停 / 跌停价按 `ref` 重算；若换算后 `trigger ≥ 涨停价(ref)` 则回退为 `floor_tick(涨停价 − 0.01)`；止损重新夹在 `MIN_STOP_PCT`–`MAX_STOP_PCT`；`_plan_output` 用 `position_size` 重算参考股数、往返费用、1 手风险，并在 `_cents` 整数域校验 `stop < trigger ≤ buy_limit ≤ up_next` 且 `stop > down`。
- **查询**：`_dividend_rows` 逐年在 `bs_session` 外由 `bs_query` 自动登录（`query_dividend_data(code, year, yearType="operate")`）；`_ex_event_on` 按 `dividOperateDate`（`YYYY-MM-DD`）匹配 `next_day`，现金红利取 `dividCashPsBeforeTax`（其次 `dividCashPsAfterTax` / 旧列名 `cashPS*`），每股送转 = `dividStocksPs + bonusSharesPS + dividReserveToStockPs`。
- **收盘价来源**：`_close_cents_on(code, res.date)` 从本地库 `read_daily` 读 t 日不复权收盘价（分）；读不到时不做换算并给「未能确认」提示。
- **范围**：只对完整卡片的候选股（前 `TOP_N = 10` 只）查询；`compact_list` 用换算后的 trigger / stop 重建；`next_date` 统一写入 `next_day`。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T16-1 | 送转比例取 `dividStocksPs`（每股送股）与 `dividReserveToStockPs`（每股转增）之和，另兼容旧列名 `bonusSharesPS` | 实测 baostock 0.9.4 的 `query_dividend_data` 列名为 `dividCashPsBeforeTax / dividStocksPs / dividReserveToStockPs`（§4.6 未列列名） |
| D-T16-2 | `trigger / buy_limit / stop` 全部向下取整（`floor_tick`） | §4.6「乘以 k 后取整到最小价位」未指明方向；向下取整保证不追高，且换算后仍满足 §4.5 的约束（由 `_plan_output` 复核） |
| D-T16-3 | 实际配股（涉及配股时不换算，只提示）未单独识别 | `query_dividend_data` 没有配股字段；若以后需要，可在 `_ex_event_on` 里按 `dividCashStock` 文本判定「配股」并只追加提示 |
| D-T16-4 | 查询只针对 t 日当年与上一年（`_EX_YEARS_BACK = 1`）；`next_day` 落在下一年时（12 月末）按 `next_day // 10000` 取年份 | §4.6「查当年和上一年」；以除权日所在年份为基准更稳妥 |
| D-T16-5 | 候选股超过 10 只时，只换算前 10 只（推送卡片），简表不换算 | §4.6「候选股最多 10 只」；简表只含代码 / 触发 / 止损，避免额外查询 |

## 5. 尚未解决 / 注意事项

1. live 只验证了「识别除权日与取到每股红利」；**没有**在真实库上跑一次完整的「候选股 → 除权换算 → 推送」链路（需要当天恰好有候选股且次日除权）。
2. `annotate_next_day_ex` 依赖本地库 t 日的收盘价（`_close_cents_on`）；若 t 日数据缺失，会给「未能确认」提示而不是换算。
3. 除权换算只调整条件单参数，不改变形态、评分、RS 等信号字段（§4.6 只要求调整参数）。
