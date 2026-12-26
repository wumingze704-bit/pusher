"""微基准：不同读取方式的内存峰值（T04-1 优化决策用）。"""
from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import config  # noqa: E402


def rss() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


path = config.PATHS.daily_file
mode = sys.argv[1]
out: dict = {"mode": mode, "start": rss()}
if mode == "read4":
    table = pq.read_table(path, columns=["code", "date", "close", "preclose"])
    out["after_read"] = rss()
    codes = table.column("code").to_numpy(zero_copy_only=False)
    out["after_first_col"] = rss()
    del table
    pa.default_memory_pool().release_unused()
    out["after_release"] = rss()
    out["n"] = int(codes.size)
elif mode == "iter4":
    pf = pq.ParquetFile(path)
    total = 0
    for batch in pf.iter_batches(batch_size=262144, columns=["code", "date", "close", "preclose"]):
        codes = batch.column(0).to_numpy(zero_copy_only=False)
        total += codes.size
        del batch, codes
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "read4_nopre":
    table = pq.read_table(path, columns=["code", "date", "close", "preclose"], pre_buffer=False)
    out["after_read"] = rss()
    out["n"] = int(table.num_rows)
elif mode == "iter4_64k":
    pf = pq.ParquetFile(path)
    total = 0
    for batch in pf.iter_batches(batch_size=65536, columns=["code", "date", "close", "preclose"]):
        total += batch.num_rows
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "iter_all_nopre":
    pf = pq.ParquetFile(path)
    total = 0
    cols = ["code", "date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for batch in pf.iter_batches(batch_size=131072, columns=cols, pre_buffer=False):
        total += batch.num_rows
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "iter_all_rel":
    pf = pq.ParquetFile(path)
    total = 0
    cols = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for i, batch in enumerate(pf.iter_batches(batch_size=65536, columns=cols, use_threads=False)):
        total += batch.num_rows
        if i % 8 == 7:
            pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "iter4_8k_rel":
    pf = pq.ParquetFile(path)
    total = 0
    for batch in pf.iter_batches(batch_size=8192, columns=["code", "date", "close", "preclose"], use_threads=False):
        total += batch.num_rows
        pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "iter_all_16k_rel":
    pf = pq.ParquetFile(path)
    total = 0
    cols = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for batch in pf.iter_batches(batch_size=16384, columns=cols, use_threads=False):
        total += batch.num_rows
        del batch
        pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "iter_all_nopre":
    pf = pq.ParquetFile(path)
    total = 0
    cols = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for batch in pf.iter_batches(batch_size=16384, columns=cols, use_threads=False, pre_buffer=False):
        total += batch.num_rows
        del batch
        pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "rg_all":
    import gc

    pf = pq.ParquetFile(path)
    total = 0
    cols = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for i in range(pf.num_row_groups):
        table = pf.read_row_group(i, columns=cols)
        total += table.num_rows
        del table
        gc.collect()
        pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "rg_batches":
    import gc

    pf = pq.ParquetFile(path)
    total = 0
    cols = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "is_st"]
    for i in range(pf.num_row_groups):
        for batch in pf.iter_batches(batch_size=16384, row_groups=[i], columns=cols, use_threads=False):
            total += batch.num_rows
            del batch
        gc.collect()
        pa.default_memory_pool().release_unused()
    out["after_iter"] = rss()
    out["n"] = total
elif mode == "date_only":
    table = pq.read_table(path, columns=["date"])
    dates = table.column("date").to_numpy(zero_copy_only=False)
    out["after_read"] = rss()
    out["n"] = int(dates.size)
out["rss"] = rss()
print("JSON_RESULT " + json.dumps(out))
