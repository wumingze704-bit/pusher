"""研究用：把主板日线历史扩到 2009 年前后（供 2010 年起的短线轮动回测使用）。

不修改仓库里的 ``data/`` 与生产配置：把 ``config.PATHS`` 临时指向独立研究目录
（默认 ``<仓库同级>/pusher_long_data``），临时把 ``RETENTION_BARS`` 与
``data_manager._CALENDAR_HISTORY_DAYS`` 调大，复用 ``data_manager`` 现有的
冷启动批次（``_fetch_batch_frames``，含完整性检查与重试）、流式合并
（``_merge_batches``）与 ``g_base`` 写入（``_write_coldstart_gbase``），
用多个进程并行拉取 BaoStock 不复权日线（含已退市主板股，避免幸存者偏差）。

用法::

    python tools/build_long_history.py [--workers 3] [--limit N] [--resume]

产物（研究目录下）：

- ``data/calendar.parquet``：交易日历（回溯到 2008-12 前后，保证 2010-01 时
  ``listed_days`` 已满 250 个交易日）
- ``data/meta.parquet``：股票元数据（含已退市）
- ``data/daily.parquet``：日线（主键 (code, date) 升序，与生产同 schema）
- ``data/g_base.parquet``：复权锚点（每只股票库中第一根 K 线处 = 1）
- ``data/industry.parquet``：复用仓库现有的行业分类（当前快照）
- ``build_report.json``：代码数 / 行数 / 失败代码 / 耗时
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402

logger = logging.getLogger("build_long_history")

HISTORY_DAYS = 6700  # 日历回溯的自然日数（≈ 18.3 年 → 起点约 2008-08，保证 2010-01-04 前满 250 个交易日）
RETENTION_BARS = 5000  # 大于日历里的交易日数 → 冷启动窗口起点自动退回到日历首日
WORKER_INDEX_STRIDE = 1000  # 每个进程的批次编号区间（避免并行写同名批次文件）


def long_root() -> Path:
    """研究数据目录（仓库外）：``<仓库同级>/pusher_long_data``。"""
    return Path(str(Path(config.ROOT).resolve().parent / "pusher_long_data"))


def use_long_paths(root: Path | None = None) -> Path:
    """把 ``config.PATHS`` / ``STRATEGY.RETENTION_BARS`` / 日历回溯天数切到研究目录。"""
    base = Path(root) if root is not None else long_root()
    data_dir = base / "data"
    config.PATHS = dataclasses.replace(
        config.PATHS,
        root=base,
        data_dir=data_dir,
        daily_file=data_dir / "daily.parquet",
        meta_file=data_dir / "meta.parquet",
        gbase_file=data_dir / "g_base.parquet",
        calendar_file=data_dir / "calendar.parquet",
        state_file=data_dir / "state.json",
        lock_file=data_dir / ".lock",
        log_dir=base / "logs",
        report_dir=base / "reports",
        holdings_file=data_dir / "holdings.csv",
        extras_file=data_dir / "extras.parquet",
        industry_file=data_dir / "industry.parquet",
        rotation_book_file=data_dir / "rotation_book.json",
    )
    config.STRATEGY = dataclasses.replace(config.STRATEGY, RETENTION_BARS=RETENTION_BARS)
    dm._CALENDAR_HISTORY_DAYS = HISTORY_DAYS
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "coldstart").mkdir(parents=True, exist_ok=True)
    return base


def _batch_codes(path: Path) -> set[int]:
    """批次文件里已写入的代码集合（续传用）。"""
    import pyarrow.parquet as pq

    if not path.exists():
        return set()
    table = pq.read_table(path, columns=["code"])
    return {int(c) for c in table.column("code").to_numpy(zero_copy_only=False).tolist()}


def _done_codes() -> set[int]:
    """已写入批次文件的全部代码。"""
    done: set[int] = set()
    for path in dm._batch_files():
        done |= _batch_codes(path)
    return done


def _worker(job: tuple) -> dict:
    """子进程：拉取一段代码区间，按批写入研究目录的 coldstart 批次文件。"""
    worker_id, codes, start, end, root_text, base_index = job
    logging.basicConfig(
        level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    use_long_paths(Path(root_text))
    cal = dm._load_calendar()
    meta = dm._load_meta()
    if cal is None or meta is None:
        raise RuntimeError("研究目录缺少 calendar.parquet / meta.parquet，请先跑主进程准备日历与元数据")
    batch_size = max(int(config.BS_RELOGIN_EVERY), 1)
    index = int(base_index)
    done: list[int] = []
    failed: list[int] = []
    warnings: list[str] = []
    started = time.time()
    with dm.bs_session():
        for offset in range(0, len(codes), batch_size):
            batch = codes[offset : offset + batch_size]
            tables, ok, bad = dm._fetch_batch_frames(batch, start, end, meta, cal, warnings)
            done.extend(ok)
            failed.extend(bad)
            if tables:
                dm._write_batch(index, dm._concat_daily_tables(tables))  # 先写批次文件
                index += 1
            print(
                f"[worker {worker_id}] {len(done)}/{len(codes)} 只完成，失败 {len(failed)}，"
                f"已用 {time.time() - started:.0f}s",
                flush=True,
            )
    return {"worker": worker_id, "done": done, "failed": failed, "warnings": warnings}


def _split_ranges(todo: list[int], workers: int) -> list[list[int]]:
    """把代码按升序切成 ``workers`` 个连续区间（合并时保持 (code, date) 有序，速度最快）。"""
    n = max(int(workers), 1)
    size = (len(todo) + n - 1) // n
    return [todo[i : i + size] for i in range(0, len(todo), size)] or []


def main(argv: list[str] | None = None) -> int:
    """准备日历与元数据 → 并行拉取 → 失败重试 → 合并 → 写 g_base / 行业 / 报告。"""
    parser = argparse.ArgumentParser(description="构建 2009 年起的短线轮动研究数据集")
    parser.add_argument("--workers", type=int, default=3, help="并行进程数（1–3；BaoStock 同一账号并发会被互踢）")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 只（试跑）")
    parser.add_argument("--resume", action="store_true", help="保留已有批次，只拉还没完成的代码")
    parser.add_argument("--root", default=None, help="研究数据目录（默认 <仓库同级>/pusher_long_data）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = use_long_paths(Path(args.root) if args.root else None)
    started = time.time()
    print(f"研究数据目录：{root}", flush=True)

    cal = dm.get_calendar(refresh=True)
    meta = dm.refresh_meta_safe()
    start, end = dm._cold_start_window(cal)
    codes = dm._cold_start_codes(meta, start, end, args.limit)
    print(
        f"交易日历 {int(cal.dates[0])}–{int(cal.dates[-1])}（{cal.dates.size} 个交易日）；"
        f"冷启动窗口 {start}–{end}；主板代码 {len(codes)} 只（含已退市）",
        flush=True,
    )

    if args.resume:
        done_before = _done_codes()
    else:
        dm._reset_batch_dir()
        done_before = set()
    todo = [int(c) for c in codes if int(c) not in done_before]
    print(f"已完成 {len(done_before)} 只，本次待处理 {len(todo)} 只", flush=True)

    next_index = 0
    for path in dm._batch_files():
        try:
            next_index = max(next_index, int(path.stem.split("_")[-1]) + 1)
        except ValueError:
            continue

    failed_all: list[int] = []
    warnings_all: list[str] = []
    done_total = len(done_before)
    jobs: list[tuple] = []
    for wid, chunk in enumerate(_split_ranges(todo, args.workers)):
        jobs.append((wid, chunk, start, end, str(root), next_index + wid * WORKER_INDEX_STRIDE))

    if jobs:
        with ProcessPoolExecutor(max_workers=max(int(args.workers), 1)) as pool:
            for result in pool.map(_worker, jobs):
                done_total += len(result["done"])
                failed_all.extend(int(c) for c in result["failed"])
                warnings_all.extend(str(w) for w in result["warnings"])
                print(
                    f"[worker {result['worker']}] 结束：完成 {len(result['done'])}、失败 {len(result['failed'])}；"
                    f"累计完成 {done_total}/{len(codes)}，已用 {time.time() - started:.0f}s",
                    flush=True,
                )
        logger.info("并行拉取结束：失败 %d 只（将在主进程重试一轮）", len(failed_all))

    retry_failed: list[int] = []
    if failed_all:
        cal = dm._load_calendar()
        meta = dm._load_meta()
        tables, ok, bad = dm._fetch_batch_frames(sorted(set(failed_all)), start, end, meta, cal, warnings_all)
        retry_failed = [int(c) for c in bad]
        if tables:
            dm._write_batch(next_index + len(jobs) * WORKER_INDEX_STRIDE, dm._concat_daily_tables(tables))
        done_total += len(ok)
        logger.info("重试一轮：成功 %d 只，仍失败 %d 只", len(ok), len(retry_failed))

    files = dm._batch_files()
    if files:
        rows, size_mb = dm._merge_batches(files)
        dm._reset_batch_dir()
    else:
        rows, size_mb = dm._daily_stats()
    gbase_codes = dm._write_coldstart_gbase() if config.PATHS.daily_file.exists() else 0

    src_industry = Path(config.ROOT) / "data" / "industry.parquet"
    if src_industry.exists():
        shutil.copy2(src_industry, config.PATHS.industry_file)
        print(f"行业分类已复制：{config.PATHS.industry_file}（当前快照，非历史）", flush=True)

    warning_file = root / "build_warnings.txt"
    warning_file.write_text("\n".join(warnings_all) + ("\n" if warnings_all else ""), encoding="utf-8")
    report = {
        "root": str(root),
        "calendar_start": int(cal.dates[0]),
        "calendar_end": int(cal.dates[-1]),
        "window_start": int(start),
        "window_end": int(end),
        "codes_total": len(codes),
        "codes_done": int(done_total),
        "failed": [int(c) for c in sorted(set(retry_failed))],
        "warnings": len(warnings_all),
        "rows": int(rows),
        "file_mb": round(float(size_mb), 2),
        "gbase_codes": int(gbase_codes),
        "workers": int(args.workers),
        "seconds": round(time.time() - started, 1),
    }
    (root / "build_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

