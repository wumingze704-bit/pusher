"""短线轮动长历史回测（2010 年至今）：读取 ``tools/build_long_history.py`` 生成的研究数据集。

只做数据加载与调用，不改 ``rotation.py`` / ``rotation_bt.py`` 的任何逻辑：
策略、费用、撮合、审计、基准、随机对照全部走与 ``main.py rotation-backtest`` 相同的函数。

用法::

    python tools/rotation_long_backtest.py [--root DIR] [--start 20100104] [--end 20261228]
                                          [--seeds 10] [--repo-data]

``--repo-data`` 用仓库现有 ``data/``（1250 根）做一次小样本校验（应与 main.py 的结果一致）。
报告写到 ``reports/rotation_bt_long_<时间>/``（summary.md / summary.json / trades.csv / equity.csv）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import data_manager as dm  # noqa: E402
import main  # noqa: E402
import rotation  # noqa: E402
import rotation_bt  # noqa: E402
from build_long_history import long_root, use_long_paths  # noqa: E402

logger = logging.getLogger("rotation_long_backtest")

PERIODS: tuple[tuple[str, int, int], ...] = (
    ("2010–2013", 20100101, 20131231),
    ("2014–2017", 20140101, 20171231),
    ("2018–2021", 20180101, 20211231),
    ("2022–2024", 20220101, 20241231),
    ("2025–2026", 20250101, 20261231),
)


def _pct(value: float) -> str:
    """百分比（NaN 显示为 “-”）。"""
    return "-" if value is None or not np.isfinite(value) else f"{value * 100:+.1f}%"


def period_table(eq, periods=PERIODS) -> list[dict]:
    """分段统计：区间年化、区间收益、区间最大回撤、交易日数。"""
    rows = []
    items = [(name, a, b) for name, a, b in periods]
    items.append(("2022-10-28 起（原样本内起点）", 20221028, 99999999))
    for name, a, b in items:
        seg = eq[(eq.index >= int(a)) & (eq.index <= int(b))]
        if len(seg) < 2:
            continue
        rows.append(
            {
                "period": name,
                "start": int(seg.index[0]),
                "end": int(seg.index[-1]),
                "days": int(len(seg)),
                "total_return": float(seg.iloc[-1] / seg.iloc[0] - 1.0),
                "annual": rotation_bt.annualized(seg),
                "max_drawdown": rotation_bt.max_drawdown(seg),
            }
        )
    return rows


def _period_md(rows: list[dict]) -> list[str]:
    """分段统计的 Markdown 行。"""
    out = ["", "## 分段表现（按权益曲线切片，起点权益为基准）", "",
           "| 区间 | 起止 | 交易日 | 区间收益 | 年化 | 最大回撤 |", "| --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        out.append(
            f"| {row['period']} | {row['start']}–{row['end']} | {row['days']} | "
            f"{_pct(row['total_return'])} | {_pct(row['annual'])} | {_pct(row['max_drawdown'])} |"
        )
    return out


def main_cli(argv: list[str] | None = None) -> int:
    """加载研究数据 → 回测 → 审计 → 基准 → 随机对照 → 写报告。"""
    parser = argparse.ArgumentParser(description="短线轮动长历史回测（2010 年至今）")
    parser.add_argument("--root", default=None, help="研究数据目录（默认 <仓库同级>/pusher_long_data）")
    parser.add_argument("--start", type=int, default=20100104, help="回测起始日期（含）")
    parser.add_argument("--end", type=int, default=20261228, help="回测结束日期（含）")
    parser.add_argument("--seeds", type=int, default=10, help="随机对照种子数（0 = 不跑）")
    parser.add_argument("--repo-data", action="store_true", help="用仓库现有 data/ 校验脚本（1250 根）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    started = time.time()

    if args.repo_data:
        print("使用仓库 data/（校验模式）", flush=True)
    else:
        root = use_long_paths(Path(args.root) if args.root else long_root())
        print(f"研究数据目录：{root}", flush=True)

    panel = dm.load_panel(n_bars=None if not args.repo_data else int(config.STRATEGY.RETENTION_BARS))
    dm.trim_memory()
    print(
        f"面板：{panel.dates.size} 个交易日 × {panel.codes.size} 只"
        f"（{int(panel.dates[0])}–{int(panel.dates[-1])}）",
        flush=True,
    )

    industry = dm.industry_ids(panel.codes)
    feat = rotation.compute_features(panel)
    res = rotation_bt.backtest(panel, start=args.start, end=args.end, industry=industry, feat=feat)
    audit = rotation_bt.audit(res, panel)
    bench = rotation_bt.benchmark(panel, feat, res.start, res.end)
    stats = rotation_bt.summary(res, bench=bench)
    randoms = [
        rotation_bt.annualized(
            rotation_bt.backtest(panel, start=args.start, end=args.end, industry=industry, feat=feat, seed=seed).equity
        )
        for seed in range(int(args.seeds))
    ]
    periods = period_table(res.equity)
    md = main._rotation_summary_md(stats, audit, randoms)
    md += "\n".join(_period_md(periods))
    md += (
        "\n\n## 口径说明\n\n"
        f"- 回测区间 {stats['start']}–{stats['end']}，面板 {int(panel.dates[0])}–{int(panel.dates[-1])}"
        f"（{panel.dates.size} 个交易日 × {panel.codes.size} 只主板股票，含已退市）。\n"
        "- 上方「样本内 / 样本外」沿用代码默认分界 `OOS_START=20241205`，所以 2010–2024-12 都算「样本内」；\n"
        "  策略实际是在 2022-10 至 2026-12 的数据区间上研究的，2010–2022-10 是更早的独立区间（见分段表）。\n"
        "- 行业分类沿用当前快照（`data/industry.parquet`），2010–2015 年的行业集中度限制存在轻微前瞻偏差。\n"
        "- `extras`（换手率 / 估值）不参与轮动；股票池 = 主板（000/001/002/003/600/601/603/605）。\n"
    )

    out_dir = Path(config.ROOT) / "reports" / f"rotation_bt_long_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir.mkdir(parents=True, exist_ok=True)
    rotation_bt.trades_frame(res, main.load_names()).to_csv(out_dir / "trades.csv", index=False, encoding="utf-8-sig")
    res.equity.rename("equity").to_frame().join(bench.rename("bench")).to_csv(out_dir / "equity.csv", encoding="utf-8")
    (out_dir / "summary.json").write_text(
        json.dumps(
            {
                **stats,
                "random_annual": randoms,
                "audit": audit,
                "periods": periods,
                "panel": {
                    "dates": int(panel.dates.size),
                    "codes": int(panel.codes.size),
                    "first": int(panel.dates[0]),
                    "last": int(panel.dates[-1]),
                },
                "data_root": "repo" if args.repo_data else str(config.PATHS.data_dir),
                "seconds": round(time.time() - started, 1),
            },
            ensure_ascii=False,
            indent=2,
            default=main._json_default,
        ),
        encoding="utf-8",
    )
    (out_dir / "summary.md").write_text(md + "\n", encoding="utf-8")
    print(md, flush=True)
    print(f"\n报告目录：{out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
