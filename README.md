# A 股主板 VCP 收盘选股 + 条件单参数推送系统

每个 A 股交易日收盘后自动运行：增量更新日线库 → 市场风险闸门 → VCP 形态扫描 → 生成次日条件单参数 → 微信推送。
设计书见 [`docs/DESIGN-SPEC.md`](docs/DESIGN-SPEC.md)，分步任务与验收见 [`docs/TASKS.md`](docs/TASKS.md)。

> 系统**不会自动下单**，也不跟踪真实账户。推送给出的触发价、限价、止损价与参考股数仅供参考，最终仓位由使用者决定。

## 1. 目录结构

```
config.py            参数、路径、.env 读取与参数校验（§8 / §9）
data_manager.py      交易日历、BaoStock 会话、Parquet 存储、复权面板、冷启动、每日更新、抽检、对账、次日除权查询
vcp_engine.py        纯计算：A 股规则、指标、预筛、ZigZag/VCP、条件单、闸门、回测、审计、稳健性检验
notifier.py          WxPusher 推送与报告格式化
main.py              CLI 调度：init / daily / catchup / reconcile / backtest / notify-test
deploy/              crontab.txt（以及可选的 systemd 单元）
tests/               pytest（联网用例标记 @pytest.mark.live，默认跳过）
data/  logs/  reports/  运行期生成（gitignored）
docs/  reports/      设计书、任务清单与各任务的交付说明
```

## 2. 环境与安装

- Python **3.12**（建议 `uv venv --python 3.12 .venv`）；依赖锁定在 `requirements.txt`（pandas / numpy / pyarrow / baostock / akshare / requests / pytest）。
- 项目根目录 `.env`（权限 600）放推送配置，**不要提交到 git**。默认用企业微信群机器人（免费、无配额）：

```dotenv
PUSH_CHANNEL=wecom
WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxxxx-xxxx-xxxx
```

（也可以只写 `WECOM_KEY=xxxxxxxx-xxxx-xxxx`。）备选通道：Bark（iPhone APNs，`PUSH_CHANNEL=bark` + `BARK_KEY=https://api.day.app/<key>/`）、
WxPusher（微信，`PUSH_CHANNEL=wxpusher` + `WXPUSHER_APP_TOKEN` / `WXPUSHER_UIDS`，需要微信用户先扫该应用的关注二维码订阅，否则返回 `1001 未订阅`）。

发一条测试消息：`python tools/test_push.py`（`--no-send` 只检查配置）。

安装：

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt      # Windows: .venv\Scripts\python
.venv/bin/python -c "import config; config.validate()"   # 参数自检
.venv/bin/python -m pytest -m "not live"                 # 离线测试
```

## 3. 冷启动（首次建库）

```bash
.venv/bin/python main.py init --limit 20     # 先少量股票试跑（约 2 分钟）
.venv/bin/python main.py init                # 全量（约 3,400 只，数小时；支持断点续传）
```

- 断点续传：反复执行 `init` 只会处理 `state.json` 里尚未完成的代码；批次文件在 `data/coldstart/`。
- 结束后自动运行跨源核对（`cross_check`）与复权校验（`verify_adjustment`），结果写入 `state.json` 与日志。
- `state.cold_start.done` 为 false 时 `daily` / `catchup` 会直接退出并告警（防止用不完整的库出信号）。

## 4. 日常运维

| 时间（北京） | 命令 | 作用 |
| --- | --- | --- |
| 交易日 16:30 | `python main.py daily` | 更新当天数据 → 扫描 → 推送 |
| 交易日 18:15 | `python main.py catchup` | 未更新则用 BaoStock 补跑；未推送则重扫推送；每日抽检（系统性问题时发更正推送） |
| 周六 10:00 | `python main.py reconcile` | 全量对账（修正 / 补齐）；每月第一个周六附带跨源核对并推送周报 |

- 服务器时区为 `Asia/Tokyo`，`deploy/crontab.txt` 里写的是东京时间（比北京时间早 1 小时）；代码内日期一律按 `Asia/Shanghai` 计算。
- `python main.py daily --dry-run` 只打印报告不推送；`--force` 忽略 15:30 之前的时间限制并强制更新。
- `python main.py notify-test` 发送测试消息（检查 token 与推送链路）。
- 日志：`logs/app.log`（5MB × 3 轮转）、`logs/cron.log`（cron 重定向）、`logs/unsent/`（推送失败时的兜底文件）。
- 文件锁 `data/.lock`：同一时间只允许一个任务运行，第二个进程立即退出。
- 数据更新失败时**只发告警、不推送候选股**（硬规则），退出码 1。
- 推送按验证状态过滤（STRATEGIES §6.2）：只有「通过 / 观察」的策略会给候选股（观察不给参考股数）；
  「未通过 / 未验证」的策略不推送，只在报告里列一行状态（`python main.py strategy-list` 查看）。
  当前 8 个策略全部未通过，所以每日推送是「空仓观望 · 没有可推送的策略」+ 各策略状态 + 持仓提醒；
  某个策略重新通过 `strategy-validate` 后会自动恢复推送。

### 持仓提醒（T19）

`data/holdings.csv` 由使用者手动维护（没有这个文件就什么也不做）：

```csv
code,shares,entry_price,entry_date,stop,take_profit,strategy
600519,100,1500.00,20261218,1440.00,1650.00,vcp
```

- 必填：`code, shares, entry_price, entry_date, stop`；可选：`take_profit`（留空按策略的止盈比例）、`strategy`（默认 `vcp`，决定均线 / 时间止损等离场规格）。
- 每日推送的「持仓」区给出：当前止损价（含保本上移）、是否收盘跌破 MA20 / MA10、时间止损到期日与剩余交易日、
  次日开盘卖出的原因、**次日是否除权**，以及「按规则应已离场但可能还没卖」的提示。离场判断与回测的 `simulate_exit`
  用的是同一套规则函数（`_step_position` / `_update_position`），价格按实际（不复权）价比较。
- `python main.py holdings` 可以单独打印同一段提醒；`data_manager.write_holdings_template()` 可写一份模板文件。
- 带时间止损的策略（S2 / S3 / S6）启用前必须有这条提醒（STRATEGIES §7）。

部署到服务器：

```bash
rsync -a --exclude .venv --exclude .env --exclude data --exclude logs --exclude reports ./ ubuntu@<server>:/opt/vcp/
ssh ubuntu@<server> "cd /opt/vcp && .venv/bin/python -m pytest -m 'not live'"
ssh ubuntu@<server> "cd /opt/vcp && crontab deploy/crontab.txt"
```

## 5. 回测

```bash
python main.py backtest --start 20220101 --end 20251231 --robust --push
```

- 区间为 `[start, end)`；运行前按面板规模估算内存，超过 `MAX_BT_MEM_MB = 800` 时拒绝运行。
- 报告写入 `reports/bt_<时间>/`：`summary.json`、`trades.csv`、`equity.csv`、`signals.csv`、`shadow.csv`、`regime.csv`、`audit.json`、`robustness.md`。
- 每次回测都会运行 `audit_trades` 逐笔审计（独立实现的朴素循环），任何一条不通过都判定为失败（`AuditError`）。
- `--no-regime` 关闭市场风险闸门；`--robust` 运行 §4.12 的 9 组稳健性检验（成本与滑点、止损下限、1 手风险上限、参数敏感性、样本内外、Bootstrap、随机入场对照、基准、闸门对比）。

### 稳健性检验结论（`robustness.md`，T14-3；2026-12-26 按新规则重跑）

真实库全区间（20211103–20261225，1,250 个交易日，本金 20,000 元）跑 `ve.robustness` 的结论
（原始结果见 `reports/robustness_live.md` 与 `reports/T14_live.json`，187 秒）：

- 基线：50 笔交易，胜率 28.0%，期望 R −0.23，最大回撤 23.6%，总费用占盈亏比例 17.8%。
- 成本与滑点：实际费率 ×2、滑点 0.5% 时期望 R −0.31（对成本敏感）。
- Bootstrap（50 笔，重抽 2,000 次）：期望 R 的 90% 置信区间 [−0.46, +0.03]，胜率 [18.0%, 38.0%]。
- 参数敏感性：`ATR_RATIO_MAX↓`、`ATR_RATIO_MAX↑`、`VOL_RATIO_MAX↓`、`RS_MIN_PCT↓`、`RS_MIN_PCT↑`、`ATR_STOP_MULT↓` 会改变期望 R 的符号或使其变化超过 50%（标记「可能过拟合」）。
- 随机入场对照（20 个种子）：随机入场平均期望 R −0.09，VCP 信号期望 R 位于随机结果的第 5 百分位。
- 基准：主板等权指数收益 35.7%、最大回撤 29.1%；策略收益 −17.6%、最大回撤 23.6%。
- 闸门对比：闸门开 期望 R −0.23 / 最大回撤 23.6%；闸门关 期望 R −0.18 / 最大回撤 27.1%（闸门把最大回撤从 27.1% 降到 23.6%，代价是期望 R 下降）。
- 止损下限 3% / 4% / 5%：期望 R −0.23 / −0.23 / −0.25；1 手风险上限 2.5% / 3%：跳过数相同（149），期望 R 相同。

**重要说明**：按测试规则（`docs/TEST-PLAN.md` §1.1「禁止为了让测试通过而修改策略参数」），
**没有根据以上结论修改任何参数**；`config.py` 保持默认值（`REGIME_ENABLED=True`、`MIN_STOP_PCT=0.04`、
`ONE_LOT_RISK_CAP=0.025`）。本样本只有 50 笔已成交交易，统计上属于小样本，结论仅供参考，不构成投资建议。
（2026-12-26 起影子交易有同时持仓名额上限，闸门比之前略松：同样的全区间回测由 33 笔 / −0.36 / 17.5% 变成
50 笔 / −0.23 / 23.6%，见 `docs/DESIGN-SPEC.md` §4.9。）

### 各策略的回测结果

10 个策略（S1 VCP + S2–S7 替代策略 + S8/S9/S10 研究新增）在真实库上的全区间回测结果见
[`docs/STRATEGY-BACKTEST.md`](docs/STRATEGY-BACKTEST.md)：每个策略一份「闸门开 / 关」对照
（信号数、成交、胜率、期望 R、Profit Factor、最大回撤、费用、闸门天数）、2026-12-26 复核时修掉的 6 处缺陷，
一轮 §6.3 调参（只调 `key_params`、只看样本内：`panic_rebound` 版本 2/3 让样本内从 −0.21 变成 +0.12，
但样本外 −0.24 → 仍 ❌），以及两次"换数据"的新设计研究（S8 超跌反弹；S9 行业动量 / S10 低换手趋势 用 T21 的行业与换手率数据，
见 [`docs/STRATEGY-RESEARCH.md`](docs/STRATEGY-RESEARCH.md)：样本内变体期望全负 → 仍 ❌）。
结论：已验证的 9 个策略仍 ✅0 / 🟡0 / ❌9（S10 的 §6.2 验证待补，样本内已判负），`ACTIVE_STRATEGIES` 保持 `("vcp",)`，推送按 §6.2 只给「通过/观察」（目前没有）。

```bash
python main.py backtest --start 20211103 --end 20261227 --strategy <名称>|all   # 加 --no-regime 为关闸对照
python main.py strategy-list                                                   # 各策略的验证状态与是否启用
```

## 6. 关键参数（`config.py`，详见 DESIGN_SPEC §9）

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `CAPITAL` | 20000 | 使用者可每天手动更新（参考股数用它计算） |
| `RISK_PCT` | 0.015 | 单笔风险预算（上限 0.025） |
| `ONE_LOT_RISK_CAP` | 0.025 | 1 手兜底上限（实际使用时乘以闸门系数） |
| `MIN_STOP_PCT / MAX_STOP_PCT` | 0.04 / 0.08 | 止损幅度区间 |
| `MAX_POSITIONS` | 3 | 回测最大同时持仓 |
| `LIVE_LOAD_BARS / RETENTION_BARS` | 400 / 1250 | 实盘加载长度 / 库中保留长度 |
| `COMMISSION / MIN_COMMISSION` | 0.00018 / 5.0 | 佣金万 1.8、最低 5 元（不免五） |
| `SHADOW_CAPITAL` | 20000 | 闸门影子交易的固定本金（不随 `CAPITAL` 变化） |
| `REGIME_ENABLED` | True | 关闭后闸门固定「正常」 |

## 7. 故障处理

| 现象 | 原因与处理 |
| --- | --- |
| 收到「⚠ VCP 系统异常」告警 | 告警里有阶段（update / scan / push）、异常类型与 traceback 最后 15 行。18:15 的 `catchup` 会自动补跑；若当天数据源不可用，先排查网络再手动执行 `catchup` |
| `daily` 日志显示「非交易日，退出」/「早于 15:30」 | 正常行为（防误触发）；确需补跑用 `catchup` 或 `daily --force` |
| 冷启动未完成告警 | 执行 `main.py init` 续传；批次文件仍在 `data/coldstart/` 时会直接补做合并 |
| 推送失败 | 重试 3 次后写入 `logs/unsent/<时间>.md`，网络恢复后 `catchup` 会重新推送 |
| BaoStock 连接断开 / 超时 / 非 0 错误码 | `bs_query` 自动重新登录并按 1s/2s/4s 退避重试，仍失败才抛异常；不要同时跑两个 BaoStock 任务 |
| 东财（网页）快照不可用 | 本机 IP 被限流时 `fetch_snapshot_em` 会失败，`daily` 告警，等 18:15 的 `catchup`（`source="bs"`）用 BaoStock 补跑 |
| 磁盘 / 内存 | `data/` 只保留 1,250 个交易日（单文件 ≤ 100MB，超过时自动改用 DELTA 编码）；回测前会估算内存并拒绝超过 800MB 的区间 |
| 次日除权 | 候选股会查询 `query_dividend_data`：命中除权日则换算触发价 / 限价 / 止损并标注「⚠ 明日除权除息，参数已换算」；查询失败时标注「⚠ 未能确认明日是否除权，请在 App 中核对」 |

## 8. 已知偏差（回测报告自动附带）

1. 同一天多个信号触发时，回测按 score 顺序成交，实盘是先触发先成交。
2. 日线无法模拟盘中的价格路径（R8 已把影响降到最低）。
3. 分红税没有计入，影响很小。
4. 各券商条件单在开盘时的触发方式不同。
5. 假设全部成交，不模拟部分成交（成交额下限 5,000 万，单笔订单金额很小）。
6. 开盘卖出按开盘价成交，不计滑点。
7. 闸门阈值是事先设定的，可用于检验的大幅下跌样本只有几次。
8. 回测区间最后一天不入场（无法满足 T+1）。

## 9. 测试

```bash
.venv/bin/python -m pytest -m "not live" -q     # 离线测试（不联网）
.venv/bin/python -m pytest -m live -q           # 联网测试（数据源、推送、除权查询）
```

- 每个任务（T01–T18）都有对应的测试文件；交付说明与实测数字见 `reports/T*_delivery.md`。
- 测试不修改生产数据：写数据的用例都在临时目录（`tmp_path`）里进行。
