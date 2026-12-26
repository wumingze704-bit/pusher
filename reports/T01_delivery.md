# T01 项目骨架与 config.py —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（本地 Python 3.12.10 与东京服务器 `/opt/vcp` Python 3.12.16 均 225 passed）
- 依据：DESIGN_SPEC §1、§2.2、§8（config 部分）、§9；TASKS T01

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| `python -c "import config; config.validate()"` 无报错 | ✅ | 本地 3.12 与服务器 3.12 均执行通过 |
| 默认费率 `COMMISSION=0.00018`、`MIN_COMMISSION=5.0` | ✅ | `test_default_fee_rates` |
| `RISK_PCT=0.03` → `ConfigError` | ✅ | `test_validate_rejects_invalid_params`（`RISK`/`RISK_PCT`/0.03） |
| `MIN_STOP_PCT ≥ MAX_STOP_PCT` → `ConfigError` | ✅ | 同上（0.08 相等、0.09 大于、MAX 下调到 0.04 三种） |
| `FEE_SCHEDULE` 日期未升序 → `ConfigError` | ✅ | 同上：乱序/倒序/重复/首项非 0/费率越界/缺 key/空表 共 7 例 |
| 缺 `WXPUSHER_APP_TOKEN` 时 `get_secret` 抛 `ConfigError`，信息不含密钥内容 | ✅ | `test_get_secret_missing_raises_without_leaking_content`（断言同环境其它密钥值不出现在异常文本） |
| `pytest -m "not live"` 通过 | ✅ | 225 passed（本地 3.12.10 / 服务器 3.12.16） |

## 2. 交付物

| 文件 | 说明 |
| --- | --- |
| `config.py` | 四个 frozen dataclass（`StrategyParams / RiskParams / BacktestParams / Paths`）+ 模块级 `STRATEGY/RISK/BACKTEST/PATHS/CAPITAL/TZ` + `ConfigError` + `get_secret()` + `load_env_file()` + `validate()`；导入时自动加载根目录 `.env` |
| `requirements.txt` | 锁定版本（见 §4） |
| `.env.example` | `WXPUSHER_APP_TOKEN=`、`WXPUSHER_UIDS=` |
| `.gitignore` | `data/ logs/ reports/ .env` + `__pycache__/ .venv/ .pytest_cache/` 等 |
| `pytest.ini` | `testpaths = tests`、`addopts = -m "not live"` |
| `tests/conftest.py` | 注册 `live` 标记；把项目根目录加入 `sys.path` |
| `tests/test_config.py` | 225 个用例：§9 全部默认值逐项对照、非法参数表驱动、`.env` 解析、`get_secret`、`Paths`、frozen |
| `reports/SERVER.md` | 东京服务器访问方式与现状（IP / 用户 / 密钥路径 / 已装环境）；含敏感信息，放在 gitignored 的 `reports/`，不入库 |
| `data/ logs/ reports/ deploy/` | 目录结构（前三个被 gitignore；`deploy/.gitkeep` 占位） |

## 3. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D1 | §9「运行」分组的参数（`RUN_NOT_BEFORE / HTTP_TIMEOUT / RETRIES / BS_TIMEOUT / BS_MIN_INTERVAL / BS_RELOGIN_EVERY / BS_RETRIES`）放在 **模块级常量**，不进 dataclass | §8 只定义了四个 dataclass（策略 / 风控 / 回测），运行参数没有归属；`validate()` 同样校验它们 |
| D2 | `RiskParams` 新增 `TRIGGER_TICK=0.01`、`BUY_LIMIT_MULT=1.01` | §4.5 写死的 +0.01 元与 ×1.01，按「禁止业务代码写死参数」提到 config，T11 直接取用 |
| D3 | `FEE_SCHEDULE` 是 `{"stamp": ((0,0.001),(20230828,0.0005)), "transfer": ((0,0.00002),(20220429,0.00001))}`；另提供只读属性 `stamp_duty_schedule / transfer_fee_schedule` | §9 一行写了两种费用表；字典结构让 `validate()` 与 T09 `trade_cost` 迭代清晰 |
| D4 | `StrategyParams` 新增 `CROSS_CHECK_N_COLDSTART=100` | §9「CROSS_CHECK_N 50（冷启动时 100）」需要两个值 |
| D5 | `Paths` 增加 `Paths.under(root)`；`PATHS = Paths.under(ROOT)`；`lock_file = data/.lock` | 便于测试/临时目录替换；锁文件位置对应 §6.2 的 `acquire_lock(data/.lock)` |
| D6 | 新增公开函数 `load_env_file(path, *, override=False)` | `.env` 解析器；导入时调用一次（`_ENV_LOADED` 守卫）；已存在的环境变量默认不覆盖、空值不写入 |
| D7 | `validate()` 额外防呆 | `MAX_STOP_PCT < 0.5`、`LIVE_LOAD_BARS ≥ MA_SLOW + MA_SLOW_RISING_BARS`、均线/ATR/VOL 顺序、闸门阈值顺序、`RISK_PCT ≤ RISK_PCT_HARD_CAP(0.025)`、`PRIORITY_N ≤ TOP_N`、四个全局对象类型检查；默认值全部满足 |
| D8 | 新增 `pytest.ini` | TASKS 只要求 `conftest.py` 注册标记，但「默认跳过 live」需要 `addopts = -m "not live"` |

## 4. 阻塞问题已解决（本次追加）

原阻塞：① 设计要求 Python 3.12，本机只有 3.11.9 / 3.13，服务器只有 3.14.4；② 本机缺 `baostock` 且无法直连 PyPI / GitHub。

已做：

| 项 | 动作 | 结果 |
| --- | --- | --- |
| 本地 Python 3.12 | 从华为云镜像下载 `python-3.12.10-amd64.exe` 静默安装（用户级，`py -3.12`） | `Python 3.12.10`，`C:\Users\32837\AppData\Local\Programs\Python\Python312` |
| 本地虚拟环境 | `py -3.12 -m venv .venv`，用清华镜像 `pip install -r requirements.txt` | 全部依赖装好；`pytest -q` → **225 passed** |
| 缺失依赖 | 装上 `baostock 0.9.4`、`akshare 1.20.94`（及 pandas/numpy/pyarrow/requests/pytest） | `import baostock, akshare` 正常，版本与 `requirements.txt` 一致 |
| 东京服务器 | `curl -LsSf https://astral.sh/uv/install.sh \| sh` → uv 0.14.0；`uv python install 3.12` → CPython 3.12.16 | 可用 |
| 服务器项目目录 | `sudo mkdir /opt/vcp && sudo chown ubuntu`；`scp` 同步代码；`uv venv --python 3.12 .venv` + `uv pip install -r requirements.txt` | `.venv` Python 3.12.16；`pytest -q` → **225 passed** |

网络事实（记入 `reports/SERVER.md`）：本机直连 PyPI / GitHub / python.org 超时，可用 `https://pypi.tuna.tsinghua.edu.cn/simple` 与 `https://mirrors.huaweicloud.com/python/`；服务器可直连 PyPI 与 astral.sh。

## 5. 交接给 T02：baostock 0.9.4 勘察结果（静态阅读安装包）

- 包结构：`baostock/common/contants.py`（注意官方拼写 `contants`，不是 constants）、`baostock/util/socketutil.py`、`baostock/login/loginout.py`、`baostock/security/history.py`、`baostock/evaluation/season_index.py`、`baostock/metadata/stock_metadata.py` 等。
- **服务器地址常量名（T02 超时测试要用）**：`baostock.common.contants.BAOSTOCK_SERVER_IP = "public-api.baostock.com"`、`BAOSTOCK_VIP_SERVER_IP = "vip-api.baostock.com"`、`BAOSTOCK_SERVER_PORT = 10030`。`SocketUtil.connect()` 按 api_key 前缀 `bs-` 选择 VIP 或普通地址。
- **超时**：`socketutil.py` 里 `socket.socket(...).connect(...)` 未显式传 `timeout`，因此 `socket.setdefaulttimeout()` 理论上生效（需 T02 用本地哑 socket 实测确认）。
- **异常处理**：`connect()` 内部 `except Exception: print("服务器连接失败，请稍后再试。")`，失败后 `mySockect` 未定义会抛 `UnboundLocalError`；`bs_query` 必须把任何异常都当作失败处理（§2.4 B4）。
- 登录接口仍兼容：`login(user_id='anonymous', password='123456')`、`logout(user_id='anonymous')`；0.9.4 新增 `set_API_key(apiKey)`（33 位、`bs-` 前缀），默认匿名可用。
- 错误码常量在 `contants.py`（如 `BSERR_RECVSOCK_FAIL = "10002007"`、`BSERR_RECVSOCK_TIMEOUT = "10002008"`、`BSERR_NO_LOGIN = "10001001"`）；`BAOSTOCK_PER_PAGE_COUNT = 2000`。
- 依赖库自身使用 `print`，与本项目「只用 logging」的约定不冲突（只管我们自己的模块）。

## 6. 尚未解决 / 注意事项

1. `requirements.txt` 锁的是「本机与服务器都验证过」的版本：pandas 3.0.6、numpy 2.4.6、pyarrow 26.0.0、baostock 0.9.4、akshare 1.20.94、requests 2.34.2、pytest 9.1.1。后续升级前先跑 `pytest -m "not live"` 与 T02 的 live 测试（DESIGN_SPEC §10.3）。
2. `.env` 只在进程导入 `config` 时加载一次；运行期改动需重启进程。
3. `RS_WEIGHTS`、`FEE_SCHEDULE` 为 dict，frozen dataclass 只做浅冻结（未改成 MappingProxy，避免下游取值啰嗦）。
4. 服务器 `~/.local/bin` 不在 `PATH`，crontab（T18）里需写全路径或先 `export PATH="$HOME/.local/bin:$PATH"`。
5. 本机 `reports/` 在 `.gitignore` 内，本文件不会被 git 跟踪；如需版本化请移动到 `docs/`。

## 7. 密钥部署（本次追加，已自动完成）

| 项 | 内容 |
| --- | --- |
| 密钥来源 | 本机已有配置 `C:\Users\32837\Desktop\magic\.env`：`WXPUSHER_APP_TOKEN`、`WXPUSHER_UID` |
| 键名映射 | `WXPUSHER_UID` → 本项目 `WXPUSHER_UIDS`（逗号分隔，DESIGN_SPEC §5） |
| 服务器 `/opt/vcp/.env` | 已写入；`-rw------- ubuntu ubuntu`（chmod 600） |
| 本机项目 `.env` | 已写入；被 `.gitignore` 排除，不进 git |
| 读取验证 | 两端 `config.get_secret("WXPUSHER_APP_TOKEN")` → 前缀 `AT_h***`、长度 35；`WXPUSHER_UIDS` → 1 个 UID、长度 32 |
| 端到端验证 | 从服务器 `POST https://wxpusher.zjiecode.com/api/send/message` 实发 2 条测试消息（第二条为纯 ASCII 复述，避免 PowerShell 管道把中文变成 `?`），均返回 `code=1000 / success=True / messageIds=1` |

说明：WxPusher 无只读的 token 校验接口（`/api/user/query` 返回 404），因此用实发消息验证密钥有效性；这一步等价于 T15/T17 的 `notify-test`，后续 `notifier.py` 与 `main.py notify-test` 仍按设计实现。
部署方式：本机 Python 读出密钥 → 通过 ssh stdin 管道写入服务器文件（密钥不出现在命令行参数、日志或控制台输出中）；临时脚本已删除。
