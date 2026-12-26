# T18 部署与端到端联调 —— 交付说明

- 完成日期：2026-12-25
- 状态：**部署物已交付，服务器实测待执行**（本地与服务器离线测试均 530 passed；`init` 全量、`daily --dry-run`、`notify-test` 与多日观察尚未在东京服务器执行）
- 依据：DESIGN_SPEC §6.3、§2.2；TASKS T18

## 1. 交付物

| 文件 | 内容 |
| --- | --- |
| `deploy/crontab.txt` | 三条 cron（东京时间）：`30 17 * * 1-5` daily、`15 19 * * 1-5` catchup、`0 11 * * 6` reconcile；输出重定向到 `logs/cron.log`；文件头写明安装与备份命令 |
| `deploy/vcp-daily.service` | 可选 systemd 单元（`OnCalendar=Mon..Fri *-*-* 16:30:00 Asia/Shanghai`，`Persistent=true`） |
| `deploy/vcp-daily.timer` | 可选的 systemd timer（与 crontab 二选一） |
| `README.md` | 目录结构、安装（uv / venv + `.env`）、冷启动、日常运维（cron、dry-run、notify-test、日志、文件锁）、部署同步命令、回测（含 `--robust` 与报告文件）、**稳健性结论（§5，T14-3）**、关键参数、故障处理、已知偏差、测试 |

## 2. 已完成的验证（2026-12-25）

| 项 | 结果 |
| --- | --- |
| 代码同步到东京服务器 `/opt/vcp`（`config.py`、`data_manager.py`、`vcp_engine.py`、`notifier.py`、`main.py`、`README.md`、`tests/`、`deploy/`、`docs/`） | ✅ `scp` 成功（未覆盖服务器上的 `.env`，`.venv` 保留） |
| 服务器离线测试 | ✅ `.venv/bin/python -m pytest -m 'not live' -q` → **530 passed, 7 deselected**（38 秒，Linux 3.12.16） |
| 本地离线测试 | ✅ 530 passed（Windows 3.12.10，59 秒） |
| 真实库数据规模 | `data/daily.parquet` 3,962,252 行 / 71.69MB；`data/` 合计 75.8MB（≤ 200MB） |
| 真实库 `load_panel(400)` + `scan` | 1.7 秒 + 2.5 秒，RSS 385.5MB（≤ 400MB） |
| 真实库全区间回测 + 审计 | 14.7 秒 / RSS 378.6MB / 审计通过 |
| 真实库稳健性检验 | 190.6 秒 / RSS 388.4MB，结论已写入 `README.md`（T18 最后一条验收项 ✅） |

## 3. 尚未执行的验收（需要东京服务器 + 时间）

| 验收项 | 现状与下一步 |
| --- | --- |
| 东京服务器 `init` → `daily --dry-run` → `notify-test` 全部成功 | 服务器上 `/opt/vcp` 目前只有代码与 `.venv`，`data/` 为空（冷启动 T01–T05 是在本机做的）。下一步：`ssh tokyo "cd /opt/vcp && .venv/bin/python main.py init --limit 20"` 试跑，再 `main.py init` 全量（预计 3–4 小时，支持断点续传），然后 `main.py daily --dry-run` 与 `main.py notify-test` |
| 连续 5 个交易日自动运行、每天收到推送、catchup 抽检修正数为 0 或可解释 | 需要安装 crontab（`crontab deploy/crontab.txt`）并观察 5 个交易日 |
| 人为断网后 daily 告警、恢复网络后 catchup 补跑推送 | 按 `docs/TEST-PLAN.md` T17-3 / T08-3 在测试副本中执行 |
| 停掉 1 天任务 → 下一个交易日自动回补、周六 reconcile 修正数为 0 | 安装 crontab 后观察 |
| `data/` ≤ 200MB、日常内存峰值 ≤ 400MB | 本地已满足；服务器全量冷启动后需复核（`du -sh data`、`/usr/bin/time -v `） |

## 4. 部署步骤（在东京服务器上）

```bash
# 1. 同步代码（本机执行；不覆盖 .env / .venv / data）
rsync -a --exclude .venv --exclude .env --exclude data --exclude logs --exclude reports ./ ubuntu@<server>:/opt/vcp/

# 2. 依赖与自检（服务器执行）
cd /opt/vcp
.venv/bin/python -m pip install -r requirements.txt      # 首次或依赖变更时
.venv/bin/python -c "import config; config.validate()"
.venv/bin/python -m pytest -m "not live" -q

# 3. 冷启动（先试跑 20 只，再全量；可中断续传）
.venv/bin/python main.py init --limit 20
.venv/bin/python main.py init

# 4. 验证日常链路（只读 / 不推送）
.venv/bin/python main.py daily --dry-run
.venv/bin/python main.py notify-test          # 会向微信发送一条测试消息

# 5. 安装定时任务（先备份现有 crontab）
crontab -l > ~/crontab.bak
crontab deploy/crontab.txt
crontab -l
```

注意：
- 服务器时区是 `Asia/Tokyo`，`deploy/crontab.txt` 写的是东京时间（= 北京时间 + 1 小时）；代码内日期一律按 `config.TZ = "Asia/Shanghai"` 计算。
- `~/.local/bin` 不在 `PATH`：如需重建虚拟环境用 `~/.local/bin/uv`。
- 不要把本机的 `data/`、`logs/`、`reports/`、`.env` 同步到服务器。

## 5. 2026-12-25 补齐环境（为 `docs/TEST-PLAN.md` §0 启动检查做准备）

| 动作 | 结果 |
| --- | --- |
| 服务器时区 | 原为 `Asia/Shanghai` → `sudo timedatectl set-timezone Asia/Tokyo`，现 `Asia/Tokyo (+0900)`，NTP `active`、clock synchronized `yes`（T18-2 ✅） |
| `data/` | `daily.parquet`（75,172,119 字节，sha256 `1a0328dc…a9394` 与开发主机一致）、`meta.parquet`、`calendar.parquet`、`g_base.parquet`、`state.json`（`cold_start.done=true`、3,351 只）；`load_panel(400)` → (400, 3226)，最新 20261224 |
| 传输方式 | 本机 → 东京单流 scp 仅约 12KB/s，改用 8 段并行（约 70KB/s）后 `cat` 合并并校验 sha256；服务器直连 BaoStock 单只 1,250 根 5.63 秒（全量 init 约 5.2 小时）故未在服务器重跑 `init` |
| crontab | 已安装 `deploy/crontab.txt`（3 条：17:30 daily / 19:15 catchup / 周六 11:00 reconcile，东京时间）；`deploy/crontab.txt` 在 Windows 上是 CRLF 会被 cron 判 `bad minute`，已改为 LF 并重新同步 |
| 环境自检 | `config.validate()` ok；`WXPUSHER_APP_TOKEN`（len 35，前缀 `AT_h***`）与 `WXPUSHER_UIDS`（len 32）可读；依赖版本与 `requirements.txt` 完全一致（pandas 3.0.6 / numpy 2.4.6 / pyarrow 26.0.0 / baostock 0.9.4 / akshare 1.20.94 / requests 2.34.2 / pytest 9.1.1）；离线测试 530 passed |
| `daily --dry-run` 实测 | **在 update 阶段失败**：`fetch_snapshot_em` 连续 4 次 `Push2RateLimitError`（东财 push2 对东京 IP 同样限流）；退出码 1、87.75 秒、RSS 174.7MB；按设计发出 1 条真实告警推送；库与 `state.json` 未被修改。详见 `reports/SERVER.md` §6 |
| 推论 | `daily` / `catchup` / T06-1 / T07-1 / T17-1 都需要先做 `docs/TEST-PLAN.md` §5 **T07A（附录 D）** 的数据源链（腾讯 / 新浪快照 + BaoStock 兜底）；在 T07A 完成前 cron 的 daily 每个交易日会失败并告警（可先 `crontab -r`，完成后再装回） |

## 6. 尚未解决 / 注意事项

1. 服务器上还没有 `data/daily.parquet`（本机库是 T05 全量冷启动的成果）；服务器 `init` 需要数小时，本次会话未执行。
2. `crond`、`timedatectl`（NTP / 时区）等服务器侧检查见 `docs/TEST-PLAN.md` T18-1、T18-2。
3. 若后续按 `docs/DATA-PLAN.md`（T07A）调整数据源链与运行时刻，需要同步更新 `deploy/crontab.txt` 的时间与本说明。
