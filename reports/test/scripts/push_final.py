"""§8.5：用 notifier.send_report 推送测试摘要（§1.4 第 8 条）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import notifier as nt  # noqa: E402

body = """## 系统测试摘要（2026-12-25）

- **通过 73 项、未通过 9 项、跳过 2 项**（共 84 项，详见 reports/test/TEST_REPORT.md）
- 修复缺陷 5 个：D-01 面板加载内存（611MB→249MB）、D-02/D-03 缺口回补与 BaoStock 补跑的完整性校验、D-04 深市代码前缀（000681 被当成 sh000681，腾讯对比 0.98→1.0000）、D-05 入场成交价超过当天最高价（回测审计失败）
- 未解决 1 个：D-06 全区间回测峰值 652MB（预算 480MB），稳健性检验 641MB
- 未通过项：T02-1 日历只覆盖到 20261231（数据源限制）；T04-3 一行 r=0.9162 无法说明；T07-1/T18-3 定时运行今日未命中（cron 收盘后安装）；T07A-4 回退机制通过但耗时与估算差 57%；T08-3 补跑成功但 318 行 OHLC 与 tx 数据不一致（未定位）；T12-1/T14-1 内存（D-06）；T17-1 耗时 2:59（BaoStock 网络重试约 2 分钟，核心阶段 <1 分钟）
- 跳过：T08-2（系统性错误重拉）、T08-4（reconcile 实时运行）——各需一次全市场 BaoStock 拉取，剩余时间不足；离线测试通过
- 关键性能：腾讯快照 24–72 秒 / 3,185 只；load_panel(400) 0.88 秒 / 249MB；全区间回测 30 秒；稳健性 160 秒；闸门 0.51 秒；冷启动 4.4 秒/只；BaoStock 全市场单日实测 15.0 分钟
- T07A 结论：数据源链 tx→em→sina→bs，daily 保持 16:30；生产库已更新到今天（tx，3,185 只）
"""
started = time.perf_counter()
ok = nt.send_report("系统测试摘要", body)
print("push_final ok=%s seconds=%.2f" % (ok, time.perf_counter() - started))
