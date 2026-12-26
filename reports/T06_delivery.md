# T06 每日快照获取与校验 —— 交付说明

- 完成日期：2026-12-24
- 状态：**通过**（`tests/test_snapshot.py` 12 passed + 1 live 默认跳过）
- 依据：DESIGN_SPEC §2.3、§3.5 第 2 步；TASKS T06

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| 盘后真实快照存为 `tests/fixtures/snapshot_em.parquet`，测试列映射、单位转换、主板筛选、停牌剔除 | ✅（数据来源见 D-T06-1） | `test_normalize_snapshot_fixture_columns_units_and_filters`：5,583 行原始快照 → 主板有成交 3,184 只；逐只对照原始表：成交量 ×100、价格/成交额列映射、`is_st` 按名称（137 只）、无 300/688/8xx/920/900/200、无成交量 0 或最新价 0 的行；`test_normalize_snapshot_em_synthetic_filters_and_st_flag` 补测 ST/「退」/停牌/零价/非主板 |
| 注入"与上一日完全相同" → 旧数据错误 | ✅ | `test_validate_snapshot_rejects_stale_data`（60% 的 (close, volume) 与 `last_rows` 相同 → `DataIntegrityError: 快照疑似旧数据`） |
| 行数只有 50% → 抛错 | ✅ | `test_validate_snapshot_rejects_insufficient_rows`（100 只历史 → 快照 50 只 → `行数不足`） |
| 1 只股票 low > high → 该行被剔除并产生警告 | ✅ | `test_validate_snapshot_drops_bad_row_with_warning`（99 行、索引重置、警告含代码与原因）；另有 `test_validate_snapshot_rejects_too_many_bad_rows`（2% → 超过 1% 报错）、`test_validate_snapshot_limit_check_skips_st_and_new_stocks`（非 ST 非新股涨 12% 剔除，ST 与新股保留） |
| live：东京服务器实际调用成功，记录耗时和行数 | ⏳ 未实测 | `test_live_fetch_snapshot_em` 已写好（`@pytest.mark.live`，默认跳过）；本机 IP 被东财 push2 临时限流（`Push2RateLimitError`），见 D-T06-1；待 T18 在东京服务器执行 |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `data_manager.py`（T06 部分） | `normalize_snapshot_em(raw, today)`、`fetch_snapshot_em(today)`、`validate_snapshot(snap, last_rows)`；内部 `_is_st_name / _fetch_em_raw / _recent_avg_stock_count / _check_snapshot_rows / _check_snapshot_stale / _new_stock_mask / _irrational_reason / _drop_irrational_rows`；常量 `EM_COLUMN_MAP`、`SNAPSHOT_COLUMNS` |
| `tests/fixtures/snapshot_em.parquet` | 全市场盘后快照（5,583 行 × 13 列，列布局与 `stock_zh_a_spot_em` 一致，成交量单位「手」） |
| `tests/test_snapshot.py` | 12 个测试 + 1 个 live：适配层 2、重试 2、`validate_snapshot` 8 |
| `docs/TASKS.md` | T06 状态与验收勾选 |

## 3. 实现要点

- **适配层** `normalize_snapshot_em`：按东财列名取值（代码/名称/今开/最高/最低/最新价/昨收/成交量/成交额），`pd.to_numeric(errors="coerce")` 吞掉 `"-"` 等缺失；只保留主板（复用 `is_main_board`）且有成交（`成交量 × 100 > 0` 且 `最新价 > 0`）的行；`is_st` = 名称包含 `ST` 或 `退`；输出 `code, date, name, open, high, low, close, preclose, volume, amount, is_st`（`name` 仅供展示，`normalize_bars` 会忽略）。
- **获取** `fetch_snapshot_em`：调用 `akshare.stock_zh_a_spot_em()`，异常或空结果按 `config.RETRIES` 重试（退避 2s / 4s / 8s），仍失败抛 `DataSourceError`；成功后记录耗时与行数，并拒绝“没有可用主板股票”的结果。
- **校验** `validate_snapshot`（§3.5 第 2 步）：
  1. 缺列 / 空表 → `DataIntegrityError`；
  2. 2a 行数 ≥ 0.9 × 最近 5 个交易日（今天之前）平均成交股票数（`read_daily(columns=["date"]).unique(return_counts)`），无历史时降级为警告；
  3. 2b 与 `last_rows` 按 code 内连接，`close`（转分）与 `volume`（转股）同时相等的比例 ≥ 50% → 旧数据；
  4. 2c 合理性：价格缺失/非正/`low > min(open,close)`/`max(open,close) > high`，以及非 ST、非新股的 `|close/preclose − 1| > 10.5%`；**就地**剔除并记录原因（前 5 个代码），剔除 > 1% 报错。
- `validate_snapshot` 的“今天”取自快照的 `date` 列（缺省回退 `_today()`），因此纯函数式测试可以直接注入日期。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T06-1 | fixture 的行情数据来自**同时段的新浪全市场快照**（`stock_zh_a_spot_sina`，同一交易日 15:30 盘后），按东财 `stock_zh_a_spot_em` 的列布局重建：代码去掉 `sh/sz/bj` 前缀、成交量由股换算为手（÷100 向下取整）、振幅 = (最高−最低)/昨收；**不是**东财接口的原始字节 | 本机 IP 调用东财 push2（`82.push2.eastmoney.com/api/qt/clist/get`）持续返回 `Push2RateLimitError`（重试 3 次、间隔 20 秒，多次尝试均失败），无法在本机录制。fixture 的结构、列名、单位与东财一致，足以覆盖列映射/单位转换/主板筛选/停牌剔除；东财真实接口的验证由 live 测试在东京服务器完成（T18） |
| D-T06-2 | 快照输出额外保留 `name` 列 | `is_st` 已由名称算出，但推送与排错时需要名称；`normalize_bars` 只取 SCHEMA 列，多余列自动忽略 |
| D-T06-3 | `validate_snapshot` 会**就地**剔除不合理的行并 `reset_index`，返回值为警告列表 | §8 的签名只有警告列表返回值；T07 后续写入的就是清洗后的 `snap`。同时警告里写明原因与代码样例 |
| D-T06-4 | 2a 的“最近 5 日平均成交股票数”由 `validate_snapshot` 自己读 `daily.parquet` 计算（`last_rows` 只有每只股票最后一行，不含每日成交只数）；没有历史文件时降级为警告 | §8 的签名只给 `last_rows`；在冷启动前或临时库上不应因缺少历史而抛错 |
| D-T06-5 | “新股”用 `meta.parquet` 的 `ipo_date`（上市不足 10 个自然日视为新股）；没有 `meta` 时不视为新股 | §3.5 2c 写“非 ST、非新股”；上市前 5 日没有涨跌幅限制，用 `meta` 判断最稳妥 |
| D-T06-6 | 3.5 2c 的 `low > min(open,close) ≤ max(open,close) > high` 之外还要求 `open/high/low/close/preclose` 全部有限且为正 | “价格缺失/非正”同样是不合理行（东财对停牌股会给 `"-"`），一并剔除更安全 |
| D-T06-7 | 重试退避 2s / 4s / 8s，共 `config.RETRIES + 1 = 4` 次尝试 | §2.3 只说“重试 3 次”，未给间隔；与 BaoStock 的 1s/2s/4s 同风格，测试中用 no-op 替换 `_sleep` |

## 5. 尚未解决 / 注意事项

1. **live 未实测**：本机 IP 被东财 push2 限流，`test_live_fetch_snapshot_em` 未在本机通过；需在东京服务器（T18）运行 `pytest -m live tests/test_snapshot.py` 并记录耗时与行数，若东财列名有变化，只需更新 `EM_COLUMN_MAP`。
2. `stock_zh_a_spot_em` 的列名与分页方式随 akshare 版本变化（本项目锁定 1.20.94）；升级 akshare 前先跑 live 测试（§10.3）。
3. 新浪快照 `成交量` 最小单位为股，换算为手时向下取整，因此 fixture 中极少数奇数手会被截断（不影响适配层测试：断言的是 `snap.volume == raw.成交量(手) × 100`）。
4. 2b 旧数据判定按 `(close, volume)` 精确相等；若全市场当天恰好与前一日完全相同（极端情况），会误报，需要人工确认后 `--force` 或等 18:15 的 BaoStock 补跑。
