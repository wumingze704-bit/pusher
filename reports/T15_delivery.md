# T15 微信推送 `notifier.py` —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_notifier.py` 19 passed + 1 live；live 真实发送成功）
- 依据：DESIGN_SPEC §5、§8（notifier 签名）；TASKS T15

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| mock `requests.post`：code=1000 → True | ✅ | `test_send_markdown_success_payload`（校验 URL、`timeout=10.0`、appToken、uids 拆分、contentType=3、verifyPayType=0、summary） |
| 超时重试 3 次 → False，并写入 `logs/unsent/` | ✅ | `test_send_markdown_retries_then_unsent`（共 4 次尝试，`logs/unsent/<时间>.md` 落地，ERROR 日志） |
| 非 1000 错误码 / HTTP 非 200 / 非 JSON / 缺配置 → False | ✅ | `test_send_markdown_non_1000_code_fails`、`test_send_markdown_http_error_or_bad_json`、`test_send_markdown_missing_config_returns_false` |
| `send_alert` 在网络异常和格式化异常时都不向外抛出 | ✅ | `test_send_alert_never_raises`（post 抛错 + `format_alert` 被替换成抛错函数） |
| golden 文件测试六种情况 | ✅ | `tests/fixtures/golden/{daily_normal,daily_half,daily_pause,daily_empty,correction,alert}.md`，`test_golden_daily_reports / test_golden_correction / test_golden_alert` |
| 止损亏损（含费）、往返费用（金额 + 占仓位比例）、0 股时 1 手止损亏损（含费）的金额和比例 | ✅ | golden + `test_daily_report_contains_required_lines`（“参考 0 股（1 手止损亏损约 535 元，占本金 2.68%，含费） · 往返费用约 13 元（0.25%）”） |
| 简表最多 20 行；超过 30,000 字符截断简表 | ✅ | `test_compact_list_limited_to_20_rows`（30 → 20 行）、`test_content_over_30000_chars_truncates_compact_list`（`（简表已截断）`，末尾操作纪律保留） |
| 末尾操作纪律包含“成交当天收盘低于止损价时，次日开盘直接卖出” | ✅ | 全部 daily golden 文件末行；`test_daily_report_contains_required_lines` |
| 日志和告警内容中不出现完整 token | ✅ | `test_send_markdown_retries_then_unsent`（日志只有 `AT_t***`）、`test_format_alert_redacts_token_and_truncates_traceback`（异常消息里的 token 被替换为掩码） |
| live：真实发送到手机 | ✅（等价验证） | `test_live_send_markdown` 实测：`POST /api/send/message` 返回成功，耗时 0.45 秒，日志显示 `token=AT_h***`；`python main.py notify-test` 待 T17 完成后复验 |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `notifier.py` | `send_markdown / send_daily / send_correction / send_report / send_alert / format_daily / format_correction / format_alert`；内部 `_post_once / _save_unsent / _load_push_config / _short_summary / _truncate_content / _redact / _token_hint` 与报告拼装辅助函数 |
| `tests/test_notifier.py` | 19 个单元测试 + 1 个 live 测试；定义 §8 的测试替身 `FakePattern / FakePlan / FakeCandidate / FakeRegime / FakeScan`（`UpdateReport` 直接用 `data_manager.UpdateReport`） |
| `tests/fixtures/golden/*.md` | 6 个 golden 文件（`UPDATE_GOLDEN=1 pytest tests/test_notifier.py` 可重生成） |
| `docs/TASKS.md` | T15 状态与验收勾选 |

## 3. 报告模板与 §5 的对应

```
## VCP 收盘扫描 2025-07-08（适用于 07-09）

闸门：正常（宽度 46%） · 数据源 东财快照 · 更新 3,312 只 · 今日除权 12 只
漏斗：合格 2,960 → 趋势 210 → 预筛 34 → VCP 3 → 条件单 3

### ① 600519 贵州茅台 · RS 92 · 评分 0.81 · 优先

- 条件：股价 ≥ **12.35** 时，以 **12.47** 限价买入
- 止损 **11.80**（-5.4%） · 次日涨停 13.59
- 参考 400 股（按 1.5% 风险，含费） · 止损亏损约 281 元 · 往返费用约 13 元（0.25%）
- 1 手 1,247 元 · 1 手止损亏损约 77 元（0.39%，含费）
- 收缩 3 次：24.1% → 11.3% → 5.2% · 基底 68 天
- ATR10/50 = 0.62 · 量比 5/50 = 0.55 · MA200 20日 +2.1% · MA50 10日 +3.4%
- 距枢轴 -2.3%

### 其他候选（简表）

- 603288 海天味业 · 触发 85.20 · 止损 79.10

> 条件单当日有效；开盘跳空高于限价不追；成交后立即设置止损条件单；成交当天收盘低于止损价时，次日开盘直接卖出。
```

- 减半：标题 `## ⚠ 减半 VCP 收盘扫描 …`，第三行 `生效规则：…`（来自 `regime.reasons`）；参考股数为 0 时显示 `参考 0 股（1 手止损亏损约 X 元，占本金 Y%，含费）`。
- 暂停：标题 `## ⛔ 暂停开仓 VCP 收盘扫描 …`，卡片保留，股数行显示 `暂停开仓，仅观察 · 1 手止损亏损约 X 元（占本金 Y%，含费）`。
- 空仓：`## 空仓观望 · YYYY-MM-DD`，含闸门/漏斗/更新统计与“未通过 VCP 判定的前 3 名”（超出的拒绝项不列）。
- 更正：`## 更正 · YYYY-MM-DD` + `原因：…` + 更正后的完整报告。
- 告警：`## ⚠ VCP 系统异常` + 阶段/异常类型与消息/时间 + traceback 最后 15 行 + “今日未生成信号，请勿依据旧数据下单”。

## 4. 与 T11 / T13 的字段契约（notifier 用鸭子类型读取）

| 对象 | 用到的属性 / 键 |
| --- | --- |
| `UpdateReport` | `date`、`source`（`em` → 东财快照，`bs` → BaoStock 补跑）、`n_stocks`、`ex_events`（只取长度） |
| `ScanResult` | `date`、`next_date`、`regime`、`funnel`、`candidates`、`compact_list`、`rejects` |
| `funnel` | 键 `eligible / trend / prefilter / vcp / order`（缺失按 0） |
| `RegimeState` | `mult`（1 / 0.5 / 0 决定正常/减半/暂停）、`reasons: list[str]`、`metrics["breadth"]`（小数） |
| `Candidate` | `code`、`name`、`score`、`rs_pct`、`pattern`、`plan`、`metrics` |
| `VcpPattern` | `depths`（小数列表）、`n_contractions`、`base_len` |
| `OrderPlan` | `trigger`、`buy_limit`、`stop`、`stop_pct`（小数）、`ref_shares`、`ref_loss`、`est_roundtrip_fee`、`fee_pct`（小数）、`one_lot_cost`、`one_lot_risk`、`one_lot_risk_pct`（小数）、`limit_up_next`、`notes` |
| `Candidate.metrics` | `atr_ratio`、`vol_ratio`、`ma200_slope`、`ma50_slope`、`pivot_dist`（斜率与距离为小数） |
| `compact_list` 元素 | 对象（带 `code/name/plan.trigger/plan.stop`）或 `(code, name, trigger, stop)` 或字典 |
| `rejects` 元素 | 对象（`code/name/reason`）或 `(code, name, reason)` 或字典 |

缺失或为 NaN 的字段会被自动省略（不报错），因此 T11/T13 可以逐步补齐字段。

## 5. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T15-1 | 推送专用常量放在 `notifier.py`：`NOTIFY_TIMEOUT=10.0`、`RETRY_DELAYS=(2.0, 5.0, 10.0)`、`MAX_CONTENT_CHARS=30000`、`MAX_SUMMARY_CHARS=20` | §5 的 10 秒/2s-5s-10s/30,000 字符与 §9 的 `HTTP_TIMEOUT=(5, 20)`（行情接口）不是同一套；未改动 T01 的 `config.py` |
| D-T15-2 | “失败重试 3 次”实现为 **首次 + 3 次重试 = 4 次尝试**（重试前分别等待 2s、5s、10s） | 严格对应 §5 的“重试 3 次（间隔 2s、5s、10s）”；验收文字“超时 3 次”按“3 次重试都超时”理解，测试断言 4 次调用 |
| D-T15-3 | 新增公开函数 `format_correction(rep, res, reason)`（TASKS 只列 `send_correction`） | 与 `format_daily` / `send_daily` 对称，便于 golden 测试复用 |
| D-T15-4 | 告警与更正的 golden 通过测试里替换 `notifier._now`、以及用“无 traceback”的异常保证逐字确定性；真实路径（有 traceback）由 `test_format_alert_redacts_token_and_truncates_traceback` 单独断言 ≤15 行 | golden 文件不能包含本机路径与行号 |
| D-T15-5 | 配置缺失（token/uids）时也会写入 `logs/unsent/` 并返回 False | 不丢报告：运维补好 `.env` 后可从文件重发 |
| D-T15-6 | `send_report(title, md)`：`md` 不以 `#` 开头时自动补 `## title`；summary 用 title（截断到 20 字） | §8 未细化；对账周报/回测摘要由 T17 调用 |

## 6. 尚未解决 / 注意事项

1. `python main.py notify-test` 属于 T17；T15 用 `test_live_send_markdown` 验证了同一条发送链路（`send_markdown`）。
2. `logs/unsent/` 的文件名精确到秒，同一秒内多次失败会追加 6 位随机后缀（`_save_unsent`）。
3. 测试里 `setattr(nf.config, "get_secret", ...)` 依赖 `config.get_secret` 在调用时读取；真实发送测试用 `config.load_env_file(config.ENV_FILE)` 取密钥，不把 token 写进任何测试代码。
4. 卡片里 `RS` 取整显示、评分两位小数、金额四舍五入到元；如果 A 股出现 100 元以上高价股，`1 手` 金额会大于本金，此时 `EXCLUDE_UNAFFORDABLE` 会先在 T11 拒绝。
