# T03 Parquet 存储层 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_storage.py` 14 passed + 1 perf）
- 依据：DESIGN_SPEC §3.2、§3.8；TASKS T03

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 写入后读取 dtype 与 SCHEMA 完全一致 | ✅ | `test_write_read_schema_dtypes_exact`（`got.schema.equals(SCHEMA)`，逐列类型断言：code/date/价格 int32、volume/amount int64、is_st int8） |
| 10.005 元 → 1001 分（不受浮点误差影响） | ✅ | `test_write_read_schema_dtypes_exact`、`test_normalize_bars_half_up_rounding`（10.005→1001、9.994→999、0.125→13、8.235→824） |
| upsert 去重、新数据优先、重复写入行数不变 | ✅ | `test_upsert_dedupes_and_prefers_new`（含空表边界） |
| 写入中途抛异常：原文件不受影响、`.bak` 存在 | ✅ | `test_write_daily_failure_keeps_old_file_and_backup`（模拟第 3 次写入抛错：原文件仍是 v2、`.bak`=v1、tmp 被清理） |
| 3,400 × 1,250 随机游走合成数据的文件大小与 DELTA 对比 | ✅ | `test_perf_write_market_and_compare_delta`（`reports/T03_write_bench.json`） |

## 2. 基准结果（本机 Windows，Python 3.12.10，pyarrow 26.0.0）

合成数据：3,400 只 × 1,250 天 = **4,250,000 行**，价格 10 元附近的随机游走（分），zstd level 9、row_group 262,144。

| 指标 | 普通编码（字典） | 启用 DELTA（5 个价格列 `DELTA_BINARY_PACKED`，关闭字典） |
| --- | --- | --- |
| 文件大小 | **74.04 MB** | **63.48 MB**（−14.3%） |
| 写入耗时 | 4.91 s | 5.15 s |
| 读回 3 列（code/date/close） | 0.05 s | 同左 |

两者都低于 `MAX_FILE_MB = 100MB`；`write_daily` 在 tmp 超过上限时自动重写为 DELTA 编码（`test_write_daily_auto_delta_when_over_limit` 用 `dataclasses.replace(STRATEGY, MAX_FILE_MB=1e-6)` 触发，并用 Parquet metadata 的 encodings 断言 `DELTA_BINARY_PACKED` 生效）。真实数据在 T05 验收。

## 3. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T03 部分） | `SCHEMA`、`write_daily(table, *, delta=None)`、`read_daily(columns, date_from, date_to)`、`upsert(base, new)`、`prune(table, min_date)`、`last_rows()`、`normalize_bars(df)`、`read_gbase() / write_gbase(df)`；内部 `_write_atomic`、`_as_daily`、`_to_cents`、`_round_half_up`、`_last_per_code`、`_sort_daily` |
| `tests/test_storage.py` | 14 个单元测试 + 1 个 perf 测试（默认跳过） |
| `pytest.ini` / `tests/conftest.py` | 新增 `perf` 标记，默认 `-m "not live and not perf"`；`pytest -m perf` 单独跑基准 |
| `docs/TASKS.md` | T03 状态与验收勾选 |

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T03-1 | `write_daily` 增加关键字参数 `delta: bool \| None = None`：`None` 为默认自动判断（tmp 超过 `MAX_FILE_MB` 时重写为 DELTA），`True/False` 可强制开关 | §3.2 只说“超过 100MB 时启用”；强制开关用于基准对比与编码测试，保持 `write_daily(table)` 的契约不变 |
| D-T03-2 | `normalize_bars` 对缺失列或非数值/NaN 的价格、成交量、成交额抛 `DataIntegrityError`；`volume`、`amount` 用四舍五入（半入，不用 `np.rint` 的银行家舍入） | §3.2 规定 amount 四舍五入取整；把脏数据挡在转换入口，避免写出坏行 |
| D-T03-3 | `normalize_bars` 以 `is_st` 列可选（缺省全 0），并返回按 `(code, date)` 升序的表 | §3.2 要求主键升序；冷启动/快照适配层不一定带 `is_st` |
| D-T03-4 | `read_daily` 在文件不存在时抛 `DataSourceError`；`upsert` 对非 SCHEMA 列名抛 `ValueError` | 与 `DataSourceError/DataIntegrityError` 体系一致，上层（T04/T07）可直接捕获 |
| D-T03-5 | `upsert` / `last_rows` / `prune` 用 numpy `lexsort` + `Table.take` 实现，不用 `group_by().aggregate()` 或 pandas `pivot` | 只依赖 pyarrow 列操作，4.25M 行合并可接受；也与 §3.5“不转 pandas”的要求一致 |
| D-T03-6 | `calendar.parquet` / `meta.parquet` / `g_base.parquet` 走同一个 `_write_atomic`（zstd level 9，不保留 `.bak`） | 只有 `daily.parquet` 需要 `.bak`（§3.2）；其余文件“整体覆盖” |
| D-T03-7 | `pytest.ini` 的默认过滤改为 `-m "not live and not perf"`，并在 `conftest.py` 注册 `perf` | 全市场规模基准约 12 秒 / 数百 MB 内存，不应在每次默认测试中运行 |

## 5. 尚未解决 / 注意事项

1. 真实 1,250 天数据的文件大小取决于真实价格分布，预计 60–85MB（§3.8）；如接近 100MB，`write_daily` 会自动改用 DELTA，仍超限时由 T07 按 §3.8 把保留长度降到 1,000 天。
2. `read_daily` 的日期过滤使用 pyarrow dataset 过滤器，`date_from/date_to` 不要求出现在 `columns` 中（`test_read_daily_columns_and_date_range` 已覆盖）。
3. `normalize_bars` 的 10.005 处理采用 `floor(x×100 + 0.5 + 1e-6 分)` 的小容差；该容差只影响“恰好落在半分边界 ±1e-8 元内”的值，实测覆盖 10.005 / 9.994 / 8.235 / 0.125。
4. 基准数据生成使用固定种子 `20240708`；JSON 结果写入 `reports/T03_write_bench.json`（`reports/` 被 gitignore，不入库）。
