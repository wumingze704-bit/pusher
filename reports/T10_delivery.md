# T10 ZigZag 与 VCP 判定 —— 交付说明

- 完成日期：2026-12-24（T11 的前置任务，与 T11 同一轮实现）
- 状态：**通过**（`tests/test_vcp_pattern.py` 15 passed）
- 依据：DESIGN_SPEC §4.4；TASKS T10

## 1. 验收结果

| 验收项 | 结果 | 证据 |
| --- | --- | --- |
| ZigZag 锯齿序列：拐点位置/类型与手工一致、严格交替；截断时已确认拐点不变 | ✅ | `test_zigzag_sawtooth_pivots_alternate_and_match_manual`（+10%/−6% 交替，δ=5% → `[L0, H10, L20, H30, L40]`、价格 `[10.0, 11.0, 10.34, 11.374, 10.6916]`、`dir=1`、`tentative=('H', 50)`）；`test_zigzag_truncation_keeps_confirmed_pivots`（截断到 1/11/26/37/46/51 根，截断结果始终是完整结果的**前缀**；第 48 根时下标 40 的 L 已确认） |
| 正样本 25% → 12% → 5%：n=3、depths、pivot 正确 | ✅ | `test_detect_vcp_positive_three_contractions`（n=3、depths=[0.25, 0.12, 0.05]、pivot=19.05、last_low=18.0975、base_len=110、δ=0.06、pivots_idx=[40,55,70,85,100,115]） |
| 最后一次收缩只有 3%（< δ）也能识别 | ✅ | `test_last_contraction_below_delta_is_recognized`（δ=6% 下 3% 的末次收缩被识别，depths=[0.25, 0.12, 0.03]） |
| 负样本各至少 1 个并断言原因：不递减 / 第一次 45% / 最后一次 12% / 已突破枢轴 / 低点下移 5% / 只有 1 次 / NaN | ✅ | `test_detect_vcp_negative_cases_report_reason`（6 组参数化，逐条断言原因文字：`收缩未递减`、`第一次回撤 45.0% 超出范围`、`最后一次回撤 12.0% 超出范围`、`已突破枢轴`、`低点下移`、`收缩次数不足（1 次）`）；`test_detect_vcp_rejects_nan_and_short_window`（`窗口内有 NaN`、`窗口不足 150 根`、超过窗口时只看最后 150 根） |
| ×3.7 尺度不变；float32 与 float64 输入结果相同 | ✅ | `test_scale_invariance_and_float_dtype`（pivot/last_low ×3.7、depths/δ/pivots_idx 相同；同一组 float32 值分别以 float32/float64 传入，pivot、last_low、depths 逐位相等） |
| 单次调用 < 0.2ms（150 根） | ✅ | `test_detect_vcp_single_call_under_0_2ms`（本机 200 次平均 **0.114 ms**，其中 `zigzag` 0.052 ms） |

## 2. 交付物

| 文件 | 内容 |
| --- | --- |
| `vcp_engine.py`（T10 部分） | `VcpPattern`、`zigzag`、`detect_vcp_detail`、`detect_vcp`；内部 `_vcp_window / _vcp_delta / _vcp_contractions / _vcp_metrics / _vcp_evaluate / _vcp_build` |
| `tests/test_vcp_pattern.py` | 15 个测试：ZigZag 3、正样本 4、负样本 7（含参数化 6 组）、窗口/NaN 1、尺度与精度 1、耗时 1 |
| `docs/TASKS.md` | T10 状态与验收勾选 |

## 3. 实现要点

- `zigzag(h, l, δ)` 逐字实现 §4.4 的伪代码（dir=0 起步 → dir=+1 找波峰 → dir=−1 找波谷），同一根 K 线先延伸后判断反转；`pivots` 是 `(kind, idx, price)` 列表，`tentative` 是 `('H'|'L', idx)`（与 §4.4 一致的两元组）。
- `detect_vcp_detail` 的步骤：窗口（最后 150 根）+ NaN 检查 → `δ = clip(ZZ_ATR_MULT × ATR50/C, ZZ_MIN, ZZ_MAX)` → P1（下标在 `[n−BASE_MAX, n−BASE_MIN]` 内价格最高的已确认 H；之后任意 H > P1 → 拒绝） → 收缩配对 → §4.4 第 5 步 a–h 判定。
- **末次收缩的两种解释**（关键实现细节）：先用“已确认的成对收缩”判定；不通过时再把末尾未完成的一段（最后的高点 → 之后的最低价，要求高点后至少 `LAST_CONTRACTION_MIN_BARS` 根 K 线）补作最后一次收缩重新判定。这样既能识别幅度小于 δ 的末次收缩（最后的高点还没被 δ 确认），也不会把收缩结束后向枢轴回升途中的小幅回落误当成新的收缩（真实面板里很常见）。
- 判定顺序（影响拒绝原因文字）：NaN/窗口 → P1 → 创新高 → 收缩次数 → 第一次回撤 → 逐级递减 → 低点抬高 → 最后一次回撤 → 枢轴 ≥ 0.85×P1 → 突破/距枢轴 → 量能。全部是比值，与价格尺度无关。

## 4. 偏离设计的地方

| 编号 | 偏离 | 理由 |
| --- | --- | --- |
| D-T10-1 | 新增公开辅助函数 `detect_vcp_detail(...) -> (VcpPattern | None, reason: str)`，`detect_vcp` 只是它的包装 | §8 的 `detect_vcp` 只返回 `VcpPattern | None`，但 `scan` 的 `rejects`（空仓日推送）与 T10 验收都要求“断言拒绝原因” |
| D-T10-2 | 末次收缩的补齐规则扩展为：最后一个已确认拐点是 H（下降段）**或** `tentative` 是未确认的 H（上升段末）时都用“最后的高点 → 之后最低价”作为末次收缩；并且只在前一种“成对收缩”判定失败时才启用 | 按 §4.4 字面规则（只对已确认 H 补齐）无法识别 3% < δ 的末次收缩（确认一个 H 本身就要求跌幅 ≥ δ ≥ 4%）；而每根 window 都补一段会把正常形态末尾向枢轴回升途中的小回落算成新收缩 |
| D-T10-3 | 检查顺序把“低点抬高”放在“最后一次回撤范围”之前 | 默认参数下（δ ≥ 4%、DLAST_MAX = 8%），低点下移 5% 与末次回撤 ≤ 8% 不可能同时成立（`低点下移幅度 ≤ 1 − 0.95/1.04 ≈ 8.65%`），只有先查低点才能报出“低点下移”这一原因 |
| D-T10-4 | `VcpPattern.base_len = n − P1 下标`（含 P1 当天），范围 20–120 | §4.4 只给“基底长度 20–120 根”；该口径下 P1 下标区间 `[n−120, n−20]` 恰好对应 base_len ∈ [20, 120]，与推送模板“基底 68 天”一致 |
| D-T10-5 | 窗口内出现 NaN 时返回原因 `窗口内有 NaN`；`atr50_pct` 非法时返回 `ATR 无效` | §4.4 第 5 步 i；“ATR 无效”是 NaN 检查的延伸（ATR 无法算出 δ） |
| D-T10-6 | `pivots_idx` 记录收缩拐点（H、L 交替）在窗口中的下标；`tentative` 保持 §4.4 的 `(kind, idx)` 两元组 | §8 未规定 `pivots_idx` 具体含义；两元组与设计伪代码一致 |

## 5. 尚未解决 / 注意事项

1. 耗时是本机（Windows，Python 3.12.10）的中位数级别测量，服务器上应该更快；如果后续调整判定逻辑，需要重跑 `test_detect_vcp_single_call_under_0_2ms`。
2. 逐级递减与“最后一次 ≤ 第一次的 50%”只对相邻/首尾做比值判断，没有对 `LAST_VS_FIRST_MAX` 做单独的参数化敏感性测试（T14 会按参数微调）。
3. 负样本的构造依赖 `make_path` 的分段线性路径（无影线）；带上下影线的行情行为（zigzag 用 high/low）在 T11 的 `scan` 合成面板测试中覆盖（`_vcp_panel` 带 0.5% 影线）。
