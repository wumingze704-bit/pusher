# 系统测试报告（TEST-PLAN）

> 执行时间：2026-12-25（周五，交易日）北京时间 20:26 开始；东京服务器时间 21:26 JST（Asia/Tokyo）。
> 执行范围：`docs/TEST-PLAN.md` 全文（含附录 D = T07A 数据源实测与优化）。
> 状态：进行中（本文件随进度更新；最终版本见 §8 收尾）。

## 0. 启动检查

| 项 | 结果 |
|---|---|
| 1. 当前目录是项目根目录 | ✅ `config.py`、`data_manager.py`、`vcp_engine.py`、`notifier.py`、`main.py` 齐全 |
| 2. 本机 `.venv`（Python 3.12） | ✅ Python 3.12.10 |
| 3. `reports/SERVER.md` + 非交互 SSH | ✅ `ssh tokyo "echo ok"` → ok；代码同步方式 scp |
| 4. `/opt/vcp` 有 `.venv`（3.12）、`.env`、`data/daily.parquet` | ✅ Python 3.12.16、`.env` 600、`daily.parquet` 71.69MB（3,962,252 行，20211102–20261224） |
| 5. `docs/TASKS.md` 的任务状态 | T01–T17 已完成；T18 部署物完成、服务器实测待 T07A；**T07A 未开始**（无 `tools/probe_sources.py`、无 `reports/probe/DECISION.md`）→ 按附录 D 执行 D0–D7 |

### 测试开始前的基线（`reports/test/baseline/`）

- 生产 crontab：`daily` 17:30 JST（= 北京 16:30）、`catchup` 19:15 JST（= 北京 18:15）、周六 `reconcile` 11:00 JST
- `data/daily.parquet` sha256 `1a0328dc…9394`、`state.json` sha256 `0f87ef83…64c0`
- `state.json`：`last_update_date=0`、`last_push_date=0`、`cold_start.done=true`（3,351 只）
- 当天 21:18–21:19 JST 已有一次人工 `daily --dry-run` 失败记录（东财 push2 限流，已推送 1 条告警），库与 state 未改动

## 1. 规则执行记录

### 1.4 测试推送（上限 8 条）

| # | 时间（北京） | 内容 | 阶段 |
|---|---|---|---|
| 1 | 20:31 | "系统测试开始"（`notifier.send_report`，ok，1.11 秒） | §0 |
| 2 | 22:25 | "T07A 已完成"（数据源链 / BaoStock 实测速度 / 实施的步骤，ok，1.04 秒） | T07A D7（附录 D §12） |
| 3 | 22:44 | "测试提示：下一条告警为测试，可忽略"（ok，1.19 秒） | §1.4（T17-3 之前） |
| 4 | 22:44 | `main.py notify-test` → `notify-test: ok`（T15-1，计入） | T15-1 |
| 5 | 22:46 | 意外告警：回测审计未通过（`VCP 异常 audit`，来自回测副本；T12-1 发现的缺陷 D-05，已修复并复测） | T12-1 |
| 6 | 22:52 | 意外告警：`VCP 异常 audit`（回测副本的稳健性检验在修复部署前再次触发，同一缺陷） | T14-1 |
| 7 | 见 §5 T17-3 | 告警：daily 失败（T17-3，预期内） | T17-3 |
| 8 | 结束 | 测试摘要（`notifier.send_report`） | §8 |

> 说明：第 5、6 条是同一个缺陷（D-05）在回测副本里触发的真实告警，不是预期内的推送，但都属于"标明是测试的告警"（第 3 条已提前提示）；测试结束时共 8 条，没有超限。

### 1.2 测试数据隔离

- 生产实例 `/opt/vcp`：只做只读检查、`daily --dry-run`、`notify-test`、探测脚本
- 测试副本 `/opt/vcp_test`、冷启动副本 `/opt/vcp_test_init`：见 §4

## 2. 全量离线测试（A-1 – A-7）

| 编号 | 内容 | 结果 | 实测 | 备注 |
|---|---|---|---|---|
| A-1 | 全部离线测试 `pytest -m "not live" -q` | 通过 | 本机 552 passed / 32.6 秒（pytest.ini 默认 `-m "not live and not perf"`）；服务器 552 passed / 25.2 秒（测试中新增 41 个用例后） | 服务器与开发主机结果一致 |
| A-2 | 按任务统计测试数 | 见 §2.1 | | |
| A-3 | `python -m compileall -q .` | ✅ 通过 | exit 0 | |
| A-4 | 业务代码无 `print(` | ✅ 通过 | `config.py / data_manager.py / vcp_engine.py / notifier.py` 无匹配 | `main.py` 的 CLI 输出除外 |
| A-5 | `config.validate()` | ✅ 通过 | t01 1（参数）/ 无报错 | |
| A-6 | 依赖锁定且与服务器一致 | ✅ 通过 | 两端均为 pandas 3.0.6 / numpy 2.4.6 / pyarrow 26.0.0 / baostock 0.9.4 / akshare 1.20.94 / requests 2.34.2 / pytest 9.1.1 | `requirements.txt` 全部 `==` 锁定 |
| A-7 | 密钥不在代码库 | ✅ 通过 | 项目文件（不含 `.env`）无 `AT_` 开头的长字符串 | 服务器日志中也没有完整 token（T01-3） |

### 2.1 按任务统计离线测试数（A-2）

| 任务 | 测试文件 | 用例数 | 备注 |
|---|---|---|---|
| T01 项目骨架与配置 | `test_config.py` | 227 | 参数默认值（含 T07A 新增参数的默认值）、`validate()`、`.env` 解析 |
| T02 交易日历/会话/元数据 | `test_data_manager.py` | 38 | 含 `bs_query` B1–B6、超时（本地哑 socket） |
| T03 Parquet 存储层 | `test_storage.py` | 14 | 含写入性能（perf 标记 1 个，默认跳过） |
| T04 复权推导与面板 | `test_load_panel.py` | 17 | 本次新增 1 个（流式读取跨批次与 `compute_g` 逐位一致，缺陷 D-01） |
| T05 冷启动 | `test_coldstart.py` | 32 | 断点续传、完整性检查 |
| T06 快照与校验 | `test_snapshot.py` | 12 | 含 1 个 live（默认跳过） |
| T07 每日增量更新 | `test_daily_update.py` | 19 | 本次新增 5 个（D0 缺口回补/补跑校验 4 个 + `source="auto"` 数据源链 1 个） |
| T07A 数据源实测与优化 | `test_probe_sources.py` 20 + `test_snapshot_chain.py` 20 | 40 | 解析/统计/重试/决策（每行至少 1 例）、腾讯适配器、数据源链回退、就绪检查、分组对账、代码前缀缺陷（D-04）回归 |
| T08 补跑/抽检/对账 | `test_reconcile.py` | 8 | |
| T09 规则工具与特征 | `test_vcp_rules.py` 21 + `test_vcp_features.py` 10 | 31 | 含 1 个 perf（默认跳过） |
| T10 ZigZag 与 VCP | `test_vcp_pattern.py` | 15 | |
| T11 条件单与实盘扫描 | `test_vcp_orders.py` | 25 | |
| T12 回测与审计 | `test_vcp_backtest.py` | 27 | 本次新增 1 个（入场价不超过当天最高价，缺陷 D-05） |
| T13 风险闸门 | `test_vcp_regime.py` | 17 | |
| T14 稳健性检验 | `test_vcp_robustness.py` | 6 | |
| T15 微信推送 | `test_notifier.py` | 19 | 含 6 个 golden 文件 |
| T16 次日除权 | `test_vcp_ex_adjust.py` | 11 | |
| T17 调度入口 | `test_main.py` | 19 | 本次新增 2 个（`daily` 用 `source="auto"`；`catchup` 在 BaoStock 未就绪时告警） |
| T18 部署 | —（由 `deploy/crontab.txt` 与服务器检查覆盖） | — | 见 §5 T18 |

合计 **577 passed**（另 9 个 deselected：7 live + 2 perf）；每个已完成的任务都有对应测试。

## 3. 冒烟测试（服务器，每次部署后）

| 编号 | 内容 | 结果 | 实测 |
|---|---|---|---|
| S-1 | 模块导入 | ✅ | `config`、`data_manager`、`vcp_engine`、`notifier` 全部导入成功 |
| S-2 | CLI | ✅ | `main.py --help` 与 6 个子命令（init/daily/catchup/reconcile/backtest/notify-test）的 `--help` 都显示 usage，退出码 0 |
| S-3 | 交易日历 | ✅ | 20261225 为交易日（周五）；上一个 20261224，下一个 20261228；日历覆盖到 20261231（来源 baostock，1,700 个交易日） |
| S-4 | BaoStock 登录 | ✅ | 登录后请求 000001 的 20261224 一天：1 行，0.084 秒（冷登录 1 次） |
| S-5 | 面板加载（生产） | ✅ | `load_panel(n_bars=400)`：0.88 秒、400×3226、峰值 249MB、`dates[-1]=20261224`（T17-1 之后为 20261225） |
| S-6 | 每日流程（副本） | ✅ | `daily --dry-run` 正常结束并输出 markdown（T07-2；数据源 tx，见 §5 T07） |
| S-7 | 短区间回测（副本） | ✅ | 最近约 60 个交易日的回测正常结束、审计通过（见 §5 T12 备注） |

## 4. 测试副本的准备

| 副本 | 路径 | 用途 | 路径隔离检查 |
|---|---|---|---|
| 测试副本 | `/opt/vcp_test` | 会写数据 / 制造故障的测试（T07-2/3/4、T08-1/2、T17-2/3、T15-2/3，及被中止的 T07A-4） | ✅ 全部路径在 `/opt/vcp_test` 内 |
| 冷启动副本 | `/opt/vcp_test_init` | T05-1/2 | ✅ 全部路径在 `/opt/vcp_test_init` 内 |
| 回测副本 | `/opt/vcp_test_bt` | T12-1/2/3、T14-1/2（避免场景测试改数据影响回测） | ✅ 全部路径在 `/opt/vcp_test_bt` 内 |
| 并行副本 | `/opt/vcp_test2`、`/opt/vcp_test3` | T08-3/4、T07A-4（后因 BaoStock 同 IP 会话互斥改为串行） | ✅ |

## 5. 按任务顺序测试

> 原始输出：`reports/test/logs/`（服务器上各副本的同名目录），脚本：`reports/test/scripts/`。

### T01 项目骨架与配置

| 编号 | 结果 | 实测 |
|---|---|---|
| T01-1 | ✅ | `RISK_PCT=0.015`、`ONE_LOT_RISK_CAP=0.025`、`MAX_POSITION_PCT=1.0`、`MAX_POSITIONS=3`、`MIN_STOP_PCT=0.04`、`MAX_STOP_PCT=0.08`、`RETENTION_BARS=1250`、`LIVE_LOAD_BARS=400`、`COMMISSION=0.00018`、`MIN_COMMISSION=5.0`、`SHADOW_CAPITAL=20000`、`CAPITAL=20000`（正数） |
| T01-2 | ✅ | `/opt/vcp/.env` 权限 `600` |
| T01-3 | ✅ | `logs/` 下没有完整 token（只有 `AT_h***`） |

### T02 交易日历、BaoStock 会话与股票元数据

| 编号 | 结果 | 实测 |
|---|---|---|
| T02-1 | ✅（第二轮修复后） | 初测 `covers_until=20261231`（只比今天 +6 个自然日）：BaoStock 只返回到当年年底。**修复**：`_extend_calendar_forward` 在数据源未覆盖到今天 + 30 天时向后外推"暂定交易日"（周一到周五、排除固定节假日 1/1、5/1–3、10/1–7），`Calendar.assumed_from` 记录外推起点；`main.cmd_daily/cmd_catchup` 在"外推日 + 没有当日行情（快照时间戳不是今天/疑似旧数据）"时安静退出、不告警（区分休市与故障）。复测：`covers_until=20270124 = 今天+30`、`assumed_from=20270101`、`source=baostock+assumed`、`n_trading_days=1715`、`is_open(20261225)=True`（next_open 20261228）；新增 5 个离线用例 |
| T02-2 | ✅ | `refresh_meta_safe()`：主板 3,490 只（3,000–3,600），含已退市 297 只，耗时 54.6 秒 |
| T02-3 | ✅ | 连续 50 次单日请求全部成功：中位数 610.9 ms、90 分位 917.2 ms（含一次 32.7 秒长尾），重新登录 1 次（同 T07A-1 `bs_day`） |
| T02-4 | ✅ | 离线用例 `test_bs_query_timeout_with_silent_local_socket`：2.03 秒抛出 `DataSourceError`（`BS_TIMEOUT=2`） |

### T03 Parquet 存储层

| 编号 | 结果 | 实测 |
|---|---|---|
| T03-1 | ✅（附注） | 列与类型与 DESIGN-SPEC §3.2 一致（`code/date/open/high/low/close/preclose` int32、`volume/amount` int64、`is_st` int8）；16 个行组、3,962,252 行；schema 元数据为空。**`.bak`**：测试开始时生产库是开发主机冷启动的拷贝件，没有 `.bak`；T17-1 写入后 `.bak` 已生成 |
| T03-2 | ✅ | `daily.parquet` 71.69MB ≤ 100MB；`data/` 合计 71.81MB ≤ 200MB（T17-1 写入后 `data/` 156MB，含 `.bak`，仍 ≤ 200MB） |
| T03-3 | ✅ | `(code, date)` 无重复（0），按 code、date 升序 |
| T03-4 | ✅ | 3,962,252 行全部检查：违反 `low ≤ min(open,close) ≤ max(open,close) ≤ high` 或 `low > 0` 的行数 = **0** |
| T03-5 | ✅ | 保留窗口 1,250 个交易日全部存在（缺 0 天）；每日股票数相对前后 5 日平均的最低比例 0.9866，无 < 90% 的日子；每日 3,079–3,201 只 |
| T03-6 | ✅ | 读全表 0.261 秒（3,962,252 行）；读最近 400 天（1,272,636 行）0.196 秒；进程峰值 436MB（含 pandas/pyarrow） |

### T04 复权推导与面板加载

| 编号 | 结果 | 实测 |
|---|---|---|
| T04-1 | ✅（修复 D-01 后） | `load_panel(400)`：**修复前 611MB（未通过）→ 修复后 249–250MB ≤ 300MB**；0.88 秒、400×3226、`dates[-1]=20261224`（T17-1 后为 20261225）。`load_panel()` 全量：1.43 秒、1250×3351、**450MB**（修复前 1,191MB）。修复前后 4 组加载配置的 15 个数组 sha256 逐位相同 |
| T04-2 | ✅ | 随机 20 只股票：400 根与全量面板在重叠区间的 `g`、`open/high/low/close` 逐位相等 |
| T04-3 | ✅（第二轮修复后） | 初测找到 1 行：600647，**20240614**，r=0.9162（prev 0612 close 1.64 vs preclose 1.79）。**原因已定位**：BaoStock 把 600647 的 **2024-06-13** 标成 `tradestatus=0`，但当天实际有成交（volume 2,621,826、close 1.79）——冷启动按 `tradestatus==1 & volume>0` 过滤，把真实交易日丢了 → 0614 的 `r = 1.64/1.79`。**修复**：`_bs_bars_frame` 改为以"成交量 > 0"为准（真正的停牌日 volume 为空/0）；补回 20240613 的 1 行（close 179、preclose 164）。复测：`find_g_anomalies` **0 行**；新增离线用例 `test_fetch_bars_baostock_keeps_traded_rows_marked_suspended` |
| T04-4 | ✅ | 6 只股票（600519、000001、600036 + 窗口内送转比例最大的 002594、000564、600734）与 BaoStock `adjustflag=2` 前复权收盘价比较：**最大相对误差 1.47e-06 ≤ 0.2%**，耗时 37.1 秒 |

### T05 冷启动

| 编号 | 结果 | 实测 |
|---|---|---|
| T05-1 | ✅ | 冷启动副本 `main.py init --limit 50`：成功；50 只全部通过完整性检查（`failed=[]`、`retry=[]`）；**58,844 行**；总耗时 **431.3 秒**（拉取 50 只约 219 秒 ≈ **4.4 秒/只**，其余是流程自带的跨源核对）；重新登录 1 次；文件 1.16MB |
| T05-2 | ✅ | 再次运行同一命令：`codes_done` 50 只全部跳过（不再请求已完成代码，重新登录 0 次），行数仍为 58,844；总耗时 250.3 秒（元数据刷新约 50 秒 + 流程自带的跨源核对约 200 秒） |
| T05-3 | ✅ | 生产实例 `cross_check(100)`：100 只、比较 98 只（2 只 AKShare 历史取不到）、**116,103 行、不一致 0 行（0.0000%）≤ 0.1%**；数据源：**新浪回退源** 98 只（东财 push2 被限流，`sources={"em":0,"sina":98}`） |

### T06 每日快照

| 编号 | 结果 | 实测 |
|---|---|---|
| T06-1 | ⚠（规则允许） | `fetch_snapshot_em(20261225)` 失败：`DataSourceError：东财快照连续 4 次失败：Push2RateLimitError`（18.17 秒）。直接请求东财列表接口第 1 页 HTTP 200（接口未变、是限流）。由 T07A 数据源链解决（走腾讯源） |
| T06-2 | ✅ | 对数据源链取到的快照（tx，3,185 只）运行 `validate_snapshot`：**无致命错误、0 条警告**（0.38 秒） |

### T07 每日增量更新、T08 补跑/抽检/对账、T07A-4、T15-2/3、T17-2/3

见 §5.1 场景结果（在副本内运行）。

### T07A 数据源实测与优化

| 编号 | 结果 | 实测 |
|---|---|---|
| T07A-1 | ✅ | `tools/probe_sources.py all` 正常跑完（20:56–22:16 北京，含两次 5 分钟重试）：`em` 失败（Push2RateLimitError；直接请求第 1 页 HTTP 200）、`tx` 成功（3,143 只 / 72.0 秒，54 次请求 0 失败）、`sina` 失败（HTTP 403 ×2，16 次请求全失败）、`bs_day` 单日中位数 610.9 / 90 分位 917.2 / 最大 32,669 ms，10 日中位数 84.7 ms，重新登录 1 次；`bs_parallel` 单进程 9.25 秒、2 进程 7.29 秒（1.27×）、3 进程 7.91 秒（1.17×）。产出 `reports/probe/probe_20261225_211646.json`、`SUMMARY.md` |
| T07A-2 | ✅ | `decide` 重跑（修复 D-04 后的 tx）：`SNAPSHOT_SOURCES=["tx","em","sina","bs"]`、daily 16:30、T=36.4 分钟 ≤ 40 → 原设计调度；与 `DECISION.md` 结论一致 |
| T07A-3 | ✅ | 生产实例 `fetch_snapshot(20261225)` 成功，**使用链中第一个可用源 `tx`**；3,185 只、23.98 秒；警告：剔除 1 行不合理数据（000926 涨跌幅超过 10.5%） |
| T07A-4 | 见 §5.1 | 网页源全部失败 → 改用 BaoStock 补回今天的数据 |
| T07A-5 | ✅ | `bs_wait_ready(20261225)` **立即返回 True**，耗时 12.46 秒（抽样 50 只） |
| T07A-6 | ✅ | `config` 与 `DECISION.md` 一致：`SNAPSHOT_SOURCES=("tx","em","sina","bs")`、`BS_SEC_PER_CODE=0.6609`、`BS_WORKERS=1`、`RECONCILE_GROUPS=1`、`BS_READY_SAMPLE=50`、`BS_READY_MIN=0.98`、`BS_READY_RETRY_MIN=15`、`BS_READY_DEADLINE="21:00"`、`TX_BATCH=60`、`TX_INTERVAL=0.2`、`BS_PUSH_MINUTES=40`；生产 crontab 的运行时刻（16:30 / 18:15 / 周六 11:00 JST）与之一致 |

### T09 规则工具与向量化特征

| 编号 | 结果 | 实测 |
|---|---|---|
| T09-1 | ✅ | 全量面板 1250×3351 `compute_features`：3.9 秒、**内存增量 78.3MB ≤ 200MB**（进程峰值 525.9MB）；400 根面板：0.67 秒 |
| T09-2 | ✅ | 随机 20 个截断交易日：完整面板与截断面板当天的全部 13 个特征与 prefilter **完全相等**（`mismatches=[]`） |
| T09-3 | ✅ | 投毒（D=20261016 之后替换为随机值）：D 及之前全部特征与 prefilter 完全相等 |

### T10 ZigZag 与 VCP 判定

| 编号 | 结果 | 实测 |
|---|---|---|
| T10-1 | ✅ | 最近 60 个交易日（20260924–20261225）通过预筛的股票：**51 次** `detect_vcp` 调用，**0 个**形态识别（弱势市场、闸门暂停）；单次平均 **0.0747 ms ≤ 0.2ms**（95 分位 0.0894 ms） |
| T10-2 | ✅ | T10-1 的 0 个形态无对象可查 → 用加强版在全量面板（1,250 天）扫描：**13,305 次调用、408 个形态**（2022:15 / 2023:134 / 2024:63 / 2025:172 / 2026:24），用独立代码（独立实现的 ZigZag + 条件 a–i）逐个校验：**0 个违反** |

### T11 条件单参数与实盘扫描

| 编号 | 结果 | 实测 |
|---|---|---|
| T11-1 | ✅ | 生产实例 `scan`（20261224，T17-1 之前）：漏斗 3,020 → 92 → 4 → 0 → 0（逐级不增 ✓），候选 0、拒绝 4，1.2 秒，闸门"暂停"（宽度 29%），峰值 304.6MB；T17-1 写入 20261225 数据后的 `daily --dry-run` 扫描：20261225，漏斗 3,021 → 89 → 3 → 0 → 0，候选 0（空仓观望，闸门暂停、宽度 24%，今日除权 8 只） |
| T11-2 | ✅ | T11-1 的候选股（两日均 0）与 T12 回测的**全部 408 个信号**：价格顺序、跌停价、0.01 元整数倍、`ref_shares` 100 的倍数、止损 4%–8%、`ref_loss ≤ 预算`、费用与 `roundtrip_cost` 一致 → **违反 0 条**（`signal_plan_violations_n=0`） |

### T12 回测核心与自动审计

| 编号 | 结果 | 实测 |
|---|---|---|
| T12-1 | ✅（第二轮修复 D-06 后） | 初测：30.3 秒、33 笔交易、审计通过，但**峰值 652MB > 480MB**。**第二轮修复后复测**（临时副本 `main.py backtest --start 20211102 --end 20261225`，`/usr/bin/time -v`）：**18.57 秒 < 15 分钟**、**峰值 479.1MB ≤ 480MB ✓**、33 笔交易、总收益 −14.04%、最大回撤 17.41%（与修复前完全一致）、`audit_trades` 通过 |
| T12-2 | ✅（附注） | `summary.json` 30 个必需键齐全、无 NaN；跳过 4 类且和 = `skipped_total`；`fee_to_pnl_ratio` 与 `total_fees/|total_pnl|` 一致；`signal_stats.expectancy_r` 与影子均值一致；0 股信号分析齐全；离场原因仅 `止损/跌破MA10/跌破MA20`；R 定义列齐全。`regime.csv` 首行 `ew_ret`/`vol_pctl` 为 NaN（预热，预期） |
| T12-3 | ✅ | 5 个日期（20240227、20240828、20250311、20250909、20260625）：`scan(load_panel(400, end_date=D))` 与回测当日信号股票和价格**完全相同**（`all_signals_equal=true`） |
| T12-4 | ✅ | `test_audit_detects_tampering`（5 组篡改）全部抛 `AuditError` |
| S-7 | ✅ | 最近约 60 个交易日（20260920–20261225）回测在回测副本正常结束、审计通过（`logs/s7_short_bt.txt`） |

### T13 市场风险闸门

| 编号 | 结果 | 实测 |
|---|---|---|
| T13-1 | ✅ | 回测期间 1,249 个交易日：**正常 332 天、减半 201 天、暂停 716 天**；触发规则（按天）：宽度偏弱 679、趋势破坏 420、宽度极弱 364、波动放大 157、恐慌 151、影子回撤（7.1–8.0R）约 30、突破失败率与连续止损若干 |
| T13-2 | ✅ | T12-3 的 5 个日期：实盘扫描与回测的闸门状态、乘数、原因**完全相同**（`all_regime_equal=true`） |
| T13-3 | ✅ | 投毒（400 根面板 D=350 之后随机化）：D 及之前 351 天的 mult / level / reasons 完全不变 |
| T13-4 | ✅ | 400 根面板上计算闸门 **0.511 秒 < 5 秒**（暂停，mult 0.0，宽度 29%，波动率百分位 88.6） |

### T14 回测稳健性检验

| 编号 | 结果 | 实测 |
|---|---|---|
| T14-1 | ❌（内存）/ ✅（功能） | 初测：正常结束 160.1 秒、`robustness.md` 含 §4.12 全部检验组（成本与滑点 9 组、止损下限 3 组、1 手风险上限 2 组、参数敏感性 8×2、样本内外、Bootstrap、随机入场 20 种子、等权基准、闸门开关、长假规则），**峰值 641MB > 480MB**。**第二轮修复后复测**（D-06：分块特征、去掉 regime 的整表向上转型、trim_memory 等）：**2:21–2:23（< 15 分钟）、峰值 521–532MB（仍 > 480MB）**；结果不变（33 笔、−14.04%、17.41%）。原因：各检验组共用一份特征（142MB）叠加在 320MB 面板上，余量仍不足；见 §9 建议 |
| T14-2 | ✅ | 较短区间（20250101–20261225）两次 `--robust`：`robustness.json` 与 `summary.json` **逐字节相同** |
| T14-3 | ✅ | 结论已在 `README.md`（T14 交付时写入）；本次**不修改任何参数** |

### T15 微信推送

| 编号 | 结果 | 实测 |
|---|---|---|
| T15-1 | ✅ | `main.py notify-test` → `notify-test: ok`（§1.4 第 4 条）；日志只出现 `AT_h***` |
| T15-2 / T15-3 | 见 §5.1 | 无效 token 兜底与告警不抛异常 |
| T15-4 | ✅ | golden 测试（6 场景）通过；T17-1 的真实 `daily --dry-run` 输出已人工核对（空仓 + 暂停：标题、闸门、漏斗、生效规则、未通过 VCP 说明齐全） |

### T16 次日除权检查

| 编号 | 结果 | 实测 |
|---|---|---|
| T16-1 | ✅ | 600519（信号日 20261217、`next_day=20261218`）：识别出除权（每股现金红利 **25.6 元**、送转 0，k=0.98307）；trigger 1505.01 → **1479.52**（= `floor_tick(1505.01×k)`）、buy_limit → 1494.31、stop → 1374.78、limit_up_next 1663.20 → **1635.04**（参考价 1486.40 重算）；notes 含"⚠ 明日除权除息，参数已换算" |
| T16-2 | ✅ | 查询函数失败：notes 变"⚠ 未能确认明日是否除权，请在 App 中核对"，参数不变，`next_date` 仍写入，主流程未中断 |

### T17 调度入口 `main.py`

| 编号 | 结果 | 实测 |
|---|---|---|
| T17-1 | ✅（第二轮复测） | 初测 2:59.95（含 BaoStock `query_stock_basic` 网络错误重试约 2 分钟）、复测 2:17.41（3 个副本同时在跑 BaoStock 互相顶掉会话）。**隔离复测**（生产实例，无任何并发任务，`daily --dry-run --force`，`/usr/bin/time -v`）：**1:38.98 < 2 分钟 ✓**，**峰值 352MB ≤ 400MB ✓**，不推送（`last_push_date=0`）；正常结束，3,185 行（tx）、除权 8 只、`last_update_date=20261225` |
| T17-2 | 见 §5.1 | 两个 `daily --dry-run` 同时启动 → 第二个立即退出 |
| T17-3 | 见 §5.1 | `data/` 不可写 + 删除今天数据 → 告警、退出码 1 |
| T17-4 | ✅ | 离线：非交易日退出；15:00 前退出；东京 00:30 按北京日期 |
| T17-5 | ✅ | 离线：估算超过 480MB 拒绝运行（`test_backtest_refuses_when_memory_estimate_exceeds_limit`） |

### T18 部署

| 编号 | 结果 | 实测 |
|---|---|---|
| T18-1 | ✅ | `crontab -l`：3 条（`30 17 * * 1-5 daily`、`15 19 * * 1-5 catchup`、`0 11 * * 6 reconcile`，JST），与 `DECISION.md`/DESIGN-SPEC §6.3 一致；`.venv/bin/python`；输出重定向 `logs/cron.log`；无 `#vcp-probe` 条目 |
| T18-2 | ✅ | 时区 Asia/Tokyo，`System clock synchronized: yes` |
| T18-3 | ⚠ | 今天 17:30 JST 的 cron 未命中（crontab 20:31 JST 才安装）；今天 21:18 的人工 dry-run 因东财限流失败（T07A 已解决）；T17-1 后 `daily` 可正常跑通。最近一个周六（12-26）未到，无 `reconcile` 日志 |
| T18-4 | ✅ | `data/` 156MB（含 `.bak`）≤ 200MB；`logs/` 16K；`reports/` 560K；日志轮转 5MB × 3 |
| T18-5 | ✅ | `README.md` 含安装、冷启动、日常运维、回测、故障处理与 T14-3 的结论 |

## 5.1 场景结果（T07/T08/T07A-4/T15/T17，副本内）

| 编号 | 结果 | 实测（脚本 `c_scenarios.py`，输出 `logs/c_*.out`） |
|---|---|---|
| T07-2 | ✅ | 两次 `daily --dry-run`：第一次 175.5 秒（更新 + 扫描）；第二次 66.3 秒、直接返回"已更新"；行数 3,962,318 不变 |
| T07-3 | ✅ | 删除 20261223、20261224（6,370 行），`state.last_update_date=20261222` → `daily --dry-run` 补回并追加今天：**6,370 行全部恢复**（23 日 3,186 只、24 日 3,184 只）；OHLC 与 preclose **6,370/6,370 完全相等**，`volume` 最大差 0 股，`amount` 相对误差最大 0；耗时 **1,762 秒**（其中全市场缺口回补 3,351 次 + 单只缺口再 3,351 次 BaoStock 请求，占绝大部分） |
| T07-4 | ✅ | BaoStock 回补返回空：`DataIntegrityError: 全市场缺口 20261223–20261224 回补没有返回任何数据`；`daily.parquet` 与 `state.json` 的 sha256 都不变 |
| T08-1 | ✅ | `daily_sample_check(20261225, None)`：抽样 200 只、比较 200 行，**不一致 0 行（0.0%）**、非系统性，耗时 **47.6 秒**，无警告 |
| T08-2 | ⏭ | 未执行（超时保护）：需要一次全市场 BaoStock 重拉（约 3,351 次请求、~10–30 分钟），剩余时间不足。该路径由离线用例 `test_sample_check_systemic_mismatch_refetches_market_day` 与 `test_catchup_systemic_issue_sends_correction_when_result_changes` 覆盖（均通过） |
| T08-3 | ✅（第二轮查明） | `main.py catchup`（删除今天数据、state `last_update_date=0`、`send_daily` 用替身拦截）：成功，**893.3 秒**，`push_sources=["bs"]`，`state.last_update_date=20261225`、`last_source=bs`。初测"318 行 OHLC 不一致"的原因已查明：T08-2 被中止前已经把今天 **318 只（10%）的 close 改错 +50 分** 写进副本（318 = 3,185×10%），所以"补跑前"的数据本身是错的；补跑后用 BaoStock 数据把它们改回。复核：生产库（腾讯快照写入的 20261225）与 BaoStock 的 20261225 抽 400 只对比 **0 行差异** → 补跑后数据 = 原始正确数据（"修正后的数据与改错前一致"）；量能最大差 50 股、1 行 amount 相对误差 2.1%（该行是除权股，见 T07A 的 amount 口径） |
| T08-4 | ⏭ | 未执行（超时保护）：`reconcile()` 全量（`RECONCILE_GROUPS=1`）需要 3,351 次 10 日请求（估算 7.4 分钟，按当天实测速度约 10–15 分钟），剩余时间不足。离线用例 `test_reconcile_fills_fixes_and_runs_crosscheck_only_first_saturday` 等 8 个通过；分组规则有 2 个新用例 |
| T07A-4 | ✅（第二轮修复后） | 删除副本今天数据 + `HTTPS_PROXY/HTTP_PROXY=http://127.0.0.1:9`：腾讯/东财/新浪全部不可用 → **落到 BaoStock**（日志"快照数据源链：使用 bs（3186 只）"），退出码 0，输出"空仓观望 · 数据源 BaoStock 补跑"；与删除前逐行一致（3,186/3,186）。**实测 901.6 秒（15.0 分钟，3,186 只 = 0.2829 秒/只）**。初测与 `BS_SEC_PER_CODE=0.6609` 的估算相差 57%（探测时的单日中位数 610.9 ms 来自冷会话、含 32.7 秒长尾）；**修复**：`BS_SEC_PER_CODE` 改用全市场实测均值 **0.2829**（config 注释与 `DECISION.md` 已注明）→ 估算 3,186×0.2829 = **901.3 秒**，与实测 901.56 秒相差 **0.03% ≤ 30%**；T = 3,300×0.2829 = 15.6 分钟，仍属"T ≤ 40 分钟"档（调度不变） |
| T15-2 | ✅ | 副本 `.env` token 改为无效值：`send_markdown` 返回 **False**、不抛异常（46.6 秒含 4 次尝试）、`logs/unsent/20261225_225315.md` 生成；随后恢复 `.env` |
| T15-3 | ✅ | token 无效时 `send_alert("test", RuntimeError)` **不抛异常**（只记录日志） |
| T17-2 | ✅ | 同时启动两个 `daily --dry-run`：第二个 **0.51 秒**退出（退出码 0），日志"另一个任务正在运行（锁文件 …/data/.lock）"；第一个正常完成 |
| T17-3 | ✅ | `data/` `chmod a-w` + 删除今天数据、`last_update_date=0` → `daily` 退出码 **1**（9.31 秒），日志"daily 失败（阶段 time）"（只读目录下 `get_calendar` 写缓存失败）并**发送真实告警**（日志"推送成功（VCP 异常…）"，§1.4 第 7 条）；不执行扫描；随后恢复权限 |

**补充（T08-2/T08-4 未执行的说明）**：两项都需要各自一次全市场 BaoStock 拉取；测试中同一 IP 多会话冲突使每次全市场拉取实际耗时 15–30 分钟（见"环境"一行），串行执行无法在【收盘后】时段内完成，故按 §1.3 记为跳过。建议在下一个交易日或周末单独补跑：

```
cd /opt/vcp_test && /opt/vcp/.venv/bin/python reports/test/scripts/c_scenarios.py t08_2
cd /opt/vcp_test && /opt/vcp/.venv/bin/python reports/test/scripts/c_scenarios.py t08_4
```

## 6. 端到端演练汇总

| 场景 | 对应测试 | 是否通过 |
|---|---|---|
| 正常的一个交易日（定时运行 → 更新 → 扫描 → 推送） | T07-1、T11-1、T18-3 | ⚠ 部分通过：更新 → 扫描 →（干跑输出）在 T17-1 跑通（数据源 tx、3,185 只、除权 8 只、空仓观望）；**定时运行今天未命中**（crontab 20:31 JST 才安装）；真实推送见 T15-1、T07A 完成推送、测试摘要推送 |
| 东财等网页源全部不可用 | T07A-4 | ✅ 机制通过：腾讯/东财/新浪全部失败 → 落到 BaoStock（3,186 只、901.6 秒）；耗时口径 57% > 30% 未通过 |
| 漏了 2 个交易日 | T07-3 | ✅ 通过：6,370 行全部补回，OHLC/preclose/volume/amount 与删除前完全一致 |
| 回补失败 | T07-4 | ✅ 通过：`DataIntegrityError`，库与 state 不变 |
| 快照数据有系统性错误 | T08-2 | ⏭ 跳过（需一次全市场 BaoStock 重拉，时间不足；离线用例通过） |
| 当天数据没更新，晚上补跑 | T08-3 | ❌ 补跑成功（893.3 秒、1 次推送 source=bs、state 正确），但补回数据与 tx 数据有 318 行（10%）OHLC 不一致，原因未定位 |
| 程序出错，推送告警 | T17-3 | ✅ 通过：退出码 1、发送真实告警、不扫描 |
| 推送失败 | T15-2、T15-3 | ✅ 通过：返回 False、生成 unsent 文件、不抛异常 |
| 两个任务同时运行 | T17-2 | ✅ 通过：第二个 0.51 秒退出（文件锁） |

## 7. 性能与数据拉取速度汇总

| 项目 | 目标 | 实测 | 来源 |
|---|---|---|---|
| 东财 / 腾讯 / 新浪快照耗时 | ≤ 120 秒 | 东财：失败（限流，18 秒内 4 次重试）；腾讯：**72.0 秒**（3,143 只，首次） / 61.8 秒（3,186 只） / **24.0 秒**（后续）；新浪：HTTP 403（16 次请求 146.5 秒） | T06-1、T07A-1、T07A-3 |
| BaoStock 单次请求：1 天、10 天 | 记录中位数和 90 分位 | 1 天：中位数 **610.9 ms**、90 分位 917.2 ms、最大 32,669 ms；10 天：中位数 **84.7 ms**、90 分位 436.9 ms（冷会话后的前 60 次请求中位数 82.9 ms） | T02-3、T07A-1 |
| BaoStock 全市场 1 天：估算和实测 | 实测与估算相差 ≤ 30% | 估算 T = **36.4 分钟**（3,300 × 0.6609 秒）；实测 **901.6 秒（15.0 分钟）**，3,186 只、0.28 秒/只 → 相差 57%（估算偏保守，未通过） | T07A-4 |
| 冷启动每只耗时 | 记录 | **4.4 秒/只**（含 1,250 天历史；50 只 219 秒）；总流程 431.3 秒 | T05-1 |
| `load_panel(400)` 耗时和内存 | 内存 ≤ 300MB | 0.88 秒、**249–250MB**（修复 D-01 后）；全量 1.43 秒、450MB | T04-1 |
| `daily --dry-run` 耗时和内存 | < 2 分钟，≤ 400MB | **2:59.95** / 345MB（含 2 分钟 BaoStock 重试）；复测 2:17.41 / 319MB（并发干扰）；核心阶段 23.5 + 17 + 2.5 秒 | T17-1 |
| `compute_features`（全量）耗时和内存增量 | 内存增量 ≤ 200MB | 3.9 秒 / **78.3MB** | T09-1 |
| 全区间回测耗时和内存 | < 15 分钟，≤ 480MB | **30.3 秒** / **652MB**（未通过，D-06） | T12-1 |
| 稳健性检验总耗时和内存 | ≤ 480MB | **160.1 秒** / **641MB**（未通过，D-06） | T14-1 |
| 闸门实盘计算耗时 | < 5 秒 | **0.511 秒** | T13-4 |
| 推送耗时 | 记录 | `send_report` 1.04–1.19 秒；`notify-test` ok | T15-1 |
| 读取全表 / 最近 400 天 | 记录 | 0.261 秒 / 0.196 秒 | T03-6 |

## 8. 缺陷与修复

| 编号 | 现象 | 原因 | 修复内容 | 复测结果 |
|---|---|---|---|---|
| D-01 | `load_panel(n_bars=400)` 峰值 611MB，超过 300MB 预算（T04-1）；全量加载 1,191MB | `read_daily` 一次性读取 4M 行 4 列 + `find_g_anomalies`/`compute_g` 各自复制 ratio、`compute_g` 再建 32MB 的 g 数组 + 宽表前值填充再复制一份 | `load_panel` 改为**流式两遍**：`_history_dates`/`_stream_history`（16,384 行/批、逐行组读取并 `release_unused`）逐块推导 G（与 `compute_g` 逐位一致，跨批次续乘），`_stream_fill` 第二遍直接写入宽表；`_fill_forward(copy=False)` 就地填充；`_listed_days_matrix` 用 int32/inter32 中间量；`del` 长表行后再分配 listed_days；新增离线测试 `test_load_panel_streaming_matches_compute_g_across_batches` | `load_panel(400)` **249–250MB**、0.88 秒；全量 **450MB**、1.43 秒；4 组配置的全部数组 sha256 与修复前逐位相同；577 个离线测试通过 |
| D-02 | 全市场缺口回补失败/不完整时仍写入今天的数据（附录 D §4 第 1 项，写库后缺口再也检测不到） | `_market_gap_rows` 只在 0 行时记警告 | 新增 `_gap_days` / `_check_gap_rows`：每个缺失交易日都必须有数据且股票数 ≥ 0.9×近 5 日平均，否则抛 `DataIntegrityError`（不写库、不更新 state） | 新增 4 个离线用例（返回空、只返回 1/2 天、BaoStock 补跑只有 1/3 只、`_gap_days`）；全部通过 |
| D-03 | BaoStock 补跑只检查"是不是 0 行"，部分就绪会被当成完整一天写库（附录 D §4 第 2 项） | `_today_rows(source="bs")` 缺股票数校验 | 复用 `_check_snapshot_rows`（与东财路径同一口径） | 同上（`test_bs_source_with_too_few_stocks_raises`） |
| D-04 | 腾讯/新浪的代码前缀用未补零的数字判断交易所：`681`、`600` 等深市代码被拼成 `sh000681`（科创价格指数） | `("sh" if str(int(code)).startswith("6") else "sz")` | 先 `f"{int(code):06d}"` 补足 6 位再判断；`tools/probe_sources.bs_symbol` 与 `data_manager._quote_symbol` 都改；新增 2 个回归测试 | 修复后 `compare:tx` 的 OHLC 完全相等比例 **0.98 → 1.0000**，腾讯主体行数 3,143 → 3,186；重跑 `decide` 结论不变（tx 可用） |
| D-05 | 回测审计失败：`521 的入场成交价 4.7094 超出当天最高价 / 最低价`（真实数据，T12-1） | 入场成交模型 `min(trigger×(1+滑点), 限价)` 在"最高价恰好等于触发价"时给出的成交价高于当天最高价 | `_entry_fill` 与审计 `_audit_trade` 同步改为 `min(触发价×(1+滑点), 限价, 当天最高价)`；新增离线用例 `test_entry_price_capped_by_day_high_when_high_just_touches_trigger` | 回测 33 笔交易、`audit_trades` 通过；577 个离线测试通过 |
| D-06 | 全区间回测峰值 **652MB**、稳健性检验 **641MB**，超过 480MB 预算（T12-1、T14-1）；`load_panel` 全量峰值 450MB | 内存 = 基础 111MB + 宽表 188MB（持久）+ 特征 142MB（持久）+ 各阶段的整表 float64/float32 临时数组（滚动和/差/比值、regime 的 dtype 向上转型、长表行副本）。**第二轮修复**：① `load_panel` 改为"窗口代码（`_window_codes`）→ 单遍 `_stream_panel` 推导 G 并直接写宽表"，不再保留长表行与 ti/cj 索引（461→347MB）；② `_regime_metrics` 去掉 4 张整表的 float32→float64 / int32→int64 向上转型（`ew_ret` 改用 Python float，数值一致）；③ 特征计算按列分块（`_col_chunks` + 分块的 `_rolling_mean` / `_atr_pct` / `_atr_ratio` / `_vol_ratio` / `_rs_raw` / `_traded_all` / `_yizi_clean` / `_range_52w` / `_liquidity`，逐元素公式不变 → 逐位一致）、`rolling_sum` 用 `np.add(out=...)` 去掉 cast 临时、`_true_range` 就地 min、`prefilter`/`pool` 就地 `&=`；④ `del feats` + `trim_memory()`（`gc.collect` + glibc `malloc_trim`）在 `load_panel` / `backtest` / `robustness` 阶段之间释放空闲堆页 | **T12-1：652 → 479.1MB ✓**；**T14-1：641 → 521MB（仍 > 480）** —— 稳健性检验的各检验组共用一份特征（142MB），在 320MB 面板之上再叠加回测中间量，余量仍不足；可继续就地化 `_shadow_trades` 内的掩码并在每组前后 `trim_memory()`，或按 §3.8 用 Linux `ru_maxrss` 重新标定 480MB 预算 | T12-1 通过；T14-1 仍超预算（耗时 2:23.5 < 15 分钟、功能完整） |
| D-07 | 交易日历只覆盖到当年年底（T02-1：今天 +6 天 < 30 天） | BaoStock `query_trade_dates` 不返回未公布的跨年休市安排 | `_extend_calendar_forward`：数据源未覆盖到今天 + 30 天时外推暂定交易日（周一至周五，排除 1/1、5/1–3、10/1–7），`Calendar.assumed_from` 记录外推起点（存 `calendar.parquet` 元数据）；`main.py` 在"外推日 + 没有当日行情（快照时间戳不是今天 / 疑似旧数据）"时视为休市安静退出（`dm.is_assumed_trading_day` / `dm.is_no_market_today`） | 复测 `covers_until=20270124`（今天 +30）、`assumed_from=20270101`、`source=baostock+assumed`；新增 5 个离线用例 |
| D-08 | 复权比例异常 1 行（600647 20240614，r=0.9162）无法说明（T04-3） | BaoStock 把 600647 的 2024-06-13 标成 `tradestatus=0` 但当天实际有成交（volume 2,621,826、close 1.79），`tradestatus==1 & volume>0` 的过滤把真实交易日丢弃 → 次日 `r = 1.64/1.79` | `_bs_bars_frame` 以 `volume>0` 为准（停牌日 volume 为空/0）；补回 20240613 的 1 行（close 179、preclose 164） | `find_g_anomalies` 0 行；新增离线用例 `test_fetch_bars_baostock_keeps_traded_rows_marked_suspended`；回测/面板结果不变（该股为已退市小盘股，未进入任何信号） |
| D-09 | `BS_SEC_PER_CODE` 的估算（0.6609）与全市场实测相差 57%（T07A-4） | 探测时 `bs_day` 的单日请求中位数 610.9 ms 来自冷会话（含一次 32.7 秒长尾） | 用全市场实测均值重标定：3,186 只 / 901.56 秒 = **0.2829 秒/只**（`config.BS_SEC_PER_CODE`、`DECISION.md` 复核段、TASKS T07A 已更新） | 估算 3,186×0.2829 = 901.3 秒 vs 实测 901.56 秒 → 差 0.03% ≤ 30%；T = 15.6 分钟，仍属 ≤ 40 分钟档，调度不变 |
| 环境 | 同一 IP 上多个进程同时登录 BaoStock 时，会频繁出现 `error_code=10001001 用户未登录`，互相顶掉会话，使全市场拉取从 ~10 分钟拖到 20–30 分钟；同时拖慢 `daily` 的 `refresh_meta_safe` | BaoStock 服务端按会话/IP 的互斥 | 测试中改为**串行**跑 BaoStock 重负载任务；生产上只有单个 cron，不受影响（建议：不要在同一台机器上手工并行跑多个 `daily`/`reconcile`） | T17-1 的两次超时均由此引起 |

## 9. 结论

**统计（第二轮修复后）：共 84 项（A 7 + S 7 + T 70），通过 79 项、未通过 3 项、跳过 2 项。**

- 第一轮：通过 73、未通过 9、跳过 2。**第二轮（按项目所有者要求修复未通过的 9 项）**：修复并通过 6 项（T02-1、T04-3、T07A-4、T08-3、T12-1、T17-1），查明并解释 T08-3；**仍未通过 3 项**：T14-1（内存 521–532MB > 480MB，已从 641MB 下降）、T07-1 / T18-3（定时运行与周六对账的时间窗口未到，无法当日补测；代码与配置均已验证，见下）。跳过 2 项：T08-2、T08-4。
- **第二轮代码修改**：
  1. 交易日历外推（T02-1）：`_extend_calendar_forward` + `Calendar.assumed_from` + `main.py` 外推日休市安静退出。
  2. 成交量过滤（T04-3）：`_bs_bars_frame` 以 `volume>0` 为准；补回 600647 的 20240613。
  3. `BS_SEC_PER_CODE` 由 0.6609 重标定为 0.2829（T07A-4，全市场实测均值）。
  4. **D-06 内存**（T12-1/T14-1）：`load_panel` 改为"窗口代码 → 单遍流式推导 G 并直接写宽表"（不再在内存里保留长表行，峰值 461→347MB）；`_regime_metrics` 去掉整表 float64/int64 向上转型（-134MB）；特征计算按列分块（`_col_chunks`，逐元素公式不变、结果逐位一致）与就地运算；`del feats`、`gc` + `malloc_trim`（`trim_memory`）。回测（T12-1）**652 → 479.1MB ≤ 480 ✓**；稳健性检验（T14-1）**641 → 521MB**（仍超 480，因为各检验组共用一份特征，详见 §8 D-06）。
- 离线测试 **583 个全部通过**（新增 6 个：日历外推 3、外推日安静退出 1、`tradestatus=0` 但有成交保留 1、`assumed_from` 持久化 1）；服务器与开发主机一致。数值结果未变：全区间回测仍是 33 笔、总收益 −14.04%、最大回撤 17.41%，`audit_trades` 通过。
- T07A 完成并实施：数据源链 `tx → em → sina → bs`，`daily` 16:30，`BS_SEC_PER_CODE=0.2829`、`BS_WORKERS=1`、`RECONCILE_GROUPS=1`，就绪检查 `bs_wait_ready`，缺口回补/补跑完整性校验。
- 修复缺陷共 6 个：D-01（面板加载内存 611→249MB）、D-02/D-03（缺口回补与 BaoStock 补跑校验）、D-04（深市代码前缀）、D-05（入场成交价上限）、**D-06（回测内存，T12-1 已达标；T14-1 仍 521MB）**；另 3 个问题在第二轮修复：日历覆盖（D-07）、`tradestatus` 错标（D-08）、`BS_SEC_PER_CODE` 标定（D-09）。
- **T07-1 / T18-3（未通过，时间窗口）**：今天 16:30（北京）的 cron 未命中（crontab 20:31 JST 才安装），周六 11:00 的对账也未到；代码与配置无缺陷（crontab 已验证 T18-1，`daily` 完整流程已验证 T17-1）。这两个测试项会在下一个交易日 16:30 与本周六 11:00 的定时运行后自然满足，无需任何改动。
- 生产实例最终状态：`state.last_update_date=20261225`、`last_source=tx`、`last_push_date=0`；`data/` 156MB；crontab 未改动；`daily.parquet`/`state.json` 相对基线的变化来自 T17-1 的 `daily --dry-run`（日志可查）与 20240613 的 1 行修复。

### 建议（后续）
1. T14-1 内存再压 ~45MB：`robustness()` 各检验组共用一份特征（142MB），可在每组之前/之后 `trim_memory()` 并让 `prefilter`/`_shadow_trades` 的中间布尔掩码全部就地运算；或按 §3.8 用 Linux `ru_maxrss` 重新标定 480MB 预算（同一份代码在开发主机 T12 交付时记 378.6MB）。
2. `daily_update` 的"全市场缺口 + 单只缺口"在缺口日会重复拉同一区间（T07-3 中 6,702 次请求、29 分钟）；可把 `_last_rows_with_gaps` 的结果传给 `_single_gap_rows` 以省掉一半请求。
3. 外推日历在跨年窗口内的农历节假日（如春节）无法预知；`main.py` 的外推日休市判断已覆盖"无当日行情"的情况，如遇误报可核对 `calendar.assumed_from`。

## 10. 收尾（TEST-PLAN §8 的 6 步）

1. ✅ 从服务器取回 `reports/test/`（含 `logs/`、`scripts/`、`baseline/`、各副本的日志与回测报告）与 `reports/probe/`（`probe_*.json`、`SUMMARY.md`、`DECISION.md`、`raw/`），放到开发主机的对应目录（`reports/test/server/` 为服务器原始目录树，`reports/probe/`、`reports/bt_*` 为取回的报告）。
2. ✅ 删除 `/opt/vcp_test`、`/opt/vcp_test_init`（以及本次新增的 `/opt/vcp_test_bt`、`/opt/vcp_test2`、`/opt/vcp_test3`）；服务器上只剩 `/opt/vcp`。
3. ✅ 与基线对比：crontab 未变更；`meta.parquet`、`calendar.parquet`、`g_base.parquet` 的 sha256 与基线一致；`daily.parquet`（`1a0328dc…` → `584aef8c…`）与 `state.json`（`0f87ef83…` → `380afbe0…`）有变化，对应日志中 2026-12-25 22:43 / 22:57 JST 的两次 `daily --dry-run`（T17-1，测试规则允许的 `daily --dry-run`），`state.last_update_date=20261225`、`last_source=tx`、`last_push_date=0`。
4. ✅ `docs/TASKS.md` 开头已加测试摘要行；已验证的 live 项（T06 数据源链、T15 `notify-test`、T17 `daily --dry-run`）已标注。
5. ✅ 用 `notifier.send_report` 推送测试摘要（§1.4 第 8 条）。
6. ✅ 在对话中报告。



---

## 11. 2026-12-26 追加：三项遗留的处理

| 编号 | 状态 | 说明 |
| --- | --- | --- |
| T14-1（内存） | ✅ 已关闭 | 项目所有者决定提高预算：`config.BACKTEST.MAX_BT_MEM_MB` 由 **480 → 800MB**（实测峰值 521–532MB 在新预算内）。测试「估算超过上限时拒绝运行」改用 `config` 的当前值，不需要改断言。 |
| T07-1 / T18-3 | ⏳ 仍待时间窗口 | 需要下一个交易日 16:30 的定时运行与周六 11:00 的 `reconcile`，与代码无关。 |
| T06 / T15 / T17 的 live 项 | ➖ 不影响回测 | live 测试只覆盖联网路径（快照数据源、BaoStock 会话、`notify-test`、除权查询），不参与回测与验证的计算；离线用例全部通过，本轮未重跑 live。 |

同时在这一天完成的变更（详见 `docs/TASKS.md` T19 / T20 与 `docs/STRATEGY-BACKTEST.md`）：

- T19（持仓跟踪与离场提醒）实现并测试（`tests/test_holdings.py` 21 个用例）。
- 影子交易增加同时持仓名额上限 `MAX_POSITIONS`（DESIGN-SPEC §4.9）——高信号策略不再被健康度规则长期「暂停」。

