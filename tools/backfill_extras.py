"""回填 `data/extras.parquet`：换手率 `turn` 与估值 `peTTM` / `pbMRQ`（BaoStock 日线，不复权口径）。

用法（可断点续传：已写好的批次会跳过）：
    python tools/backfill_extras.py [--limit N] [--start 20211102] [--end 20261225]

产物：`data/extras/extras_XXXX.parquet`（每 200 只一个批次）→ 结束时合并成 `data/extras.parquet`
（列：code int32, date int32, turn float32, pe_ttm float32, pb_mrq float32），并删除批次目录。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import data_manager as dm  # noqa: E402

logger = logging.getLogger("backfill_extras")

FIELDS = "date,code,turn,peTTM,pbMRQ"
BATCH = 200
SCHEMA = pa.schema(
    [
        pa.field("code", pa.int32()),
        pa.field("date", pa.int32()),
        pa.field("turn", pa.float32()),
        pa.field("pe_ttm", pa.float32()),
        pa.field("pb_mrq", pa.float32()),
    ]
)


def parts_dir() -> Path:
    return Path(config.PATHS.data_dir) / "extras"


def extras_path() -> Path:
    return Path(config.PATHS.data_dir) / "extras.parquet"


def _to_float(value) -> float:
    text = str(value or "").strip()
    if not text:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        return float("nan")


def _fetch_code(code: int, start: int, end: int) -> list[tuple[int, int, float, float, float]]:
    """取一只股票的全区间 turn / 估值；失败抛异常（上层记日志并跳过）。"""
    raw = dm.bs_query(
        "query_history_k_data_plus", dm.to_bs_code(int(code)), FIELDS,
        f"{start // 10000}-{start // 100 % 100:02d}-{start % 100:02d}",
        f"{end // 10000}-{end // 100 % 100:02d}-{end % 100:02d}",
        frequency="d", adjustflag="3",
    )
    rows: list[tuple[int, int, float, float, float]] = []
    if raw is None or len(raw) == 0:
        return rows
    for item in raw.to_dict("records"):
        day = int(str(item["date"]).replace("-", "") or 0)
        if day < int(start) or day > int(end):
            continue
        rows.append((int(code), day, _to_float(item.get("turn")), _to_float(item.get("peTTM")),
                     _to_float(item.get("pbMRQ"))))
    return rows


def _done_codes(folder: Path) -> set[int]:
    done: set[int] = set()
    if not folder.exists():
        return done
    for path in sorted(folder.glob("extras_*.parquet")):
        try:
            done.update(int(c) for c in pq.read_table(path, columns=["code"]).column("code").to_pylist())
        except Exception:  # noqa: BLE001 - 损坏的批次文件忽略
            continue
    return done


def _write_part(folder: Path, index: int, rows: list[tuple]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    axis = [pa.array([r[col] for r in rows], type=SCHEMA.field(col).type) for col in range(5)]
    table = pa.table({name: axis[k] for k, name in enumerate(["code", "date", "turn", "pe_ttm", "pb_mrq"])})
    table = table.cast(SCHEMA)
    pq.write_table(table, folder / f"extras_{index:04d}.parquet", compression="zstd")


def _merge(folder: Path, out: Path) -> int:
    files = sorted(folder.glob("extras_*.parquet"))
    if not files:
        return 0
    tables = [pq.read_table(path) for path in files]
    merged = pa.concat_tables(tables).cast(SCHEMA)
    # 去重（以最后写入的为准）：按 (code, date) 排序后去重
    frame = merged.to_pandas().drop_duplicates(subset=["code", "date"], keep="last")
    frame = frame.sort_values(["code", "date"]).reset_index(drop=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pandas(frame, schema=SCHEMA, preserve_index=False), out, compression="zstd")
    return len(frame)


def main() -> int:
    parser = argparse.ArgumentParser(description="回填 turn / 估值")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--start", type=int, default=20211102)
    parser.add_argument("--end", type=int, default=20261225)
    parser.add_argument("--slice", default=None, help="只处理元数据切片 i:j（并行分片用）")
    parser.add_argument("--part-offset", type=int, default=0, help="批次文件编号起点（并行分片用）")
    parser.add_argument("--no-merge", action="store_true", help="只回填批次文件，不合并（并行分片用）")
    parser.add_argument("--merge-only", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    folder = parts_dir()
    out = extras_path()
    if args.merge_only:
        rows = _merge(folder, out)
        print(f"merged {rows} rows -> {out} ({out.stat().st_size / 1e6:.1f} MB)")
        return 0

    meta = dm._load_meta()
    codes = [int(c) for c in meta["code"].tolist()] if meta is not None else []
    codes = [c for c in codes if dm.is_main_board(c)]
    if args.slice:
        lo, hi = (int(x) for x in str(args.slice).split(":"))
        codes = codes[lo:hi]
    if args.limit:
        codes = codes[: int(args.limit)]
    done = _done_codes(folder)
    todo = [c for c in codes if c not in done]
    logger.info("codes=%d done=%d todo=%d", len(codes), len(done), len(todo))

    started = time.time()
    failed: list[int] = []
    with dm.bs_session():
        for start in range(0, len(todo), BATCH):
            chunk = todo[start : start + BATCH]
            rows: list[tuple] = []
            for code in chunk:
                try:
                    rows.extend(_fetch_code(code, int(args.start), int(args.end)))
                except Exception as exc:  # noqa: BLE001 - 单只失败记录后继续
                    failed.append(code)
                    logger.warning("code %06d 失败：%s", code, str(exc)[:120])
                time.sleep(0.02)
            _write_part(folder, int(args.part_offset) + start // BATCH, rows)
            logger.info("batch %d/%d 完成：+%d 行，累计 %.0fs", start // BATCH + 1,
                        (len(todo) + BATCH - 1) // BATCH, len(rows), time.time() - started)

    if args.no_merge:
        logger.info("分片完成（未合并）：失败 %d 只 %s", len(failed), failed[:20])
        return 0
    rows = _merge(folder, out)
    logger.info("merged %d 行 -> %s（%.1f MB），失败 %d 只：%s", rows, out, out.stat().st_size / 1e6,
                len(failed), failed[:20])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
