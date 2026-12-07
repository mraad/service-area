"""Put the StreetMap Premium street table into 1-degree grid files (work/SMP/grid). Runs on spark1.

usage: python prep/12_grid_smp.py [--raw work/SMP/raw] [--out work/SMP/grid] [--workers 10]

A street is written to every cell that its bounding box touches, so one cell file holds every street
that can matter inside the cell. `home` is true in one of those cells only (the cell of the south-west
corner of the bounding box), so `home` rows of all cells are the table with no repeats.
The grid is a storage layout. It is not a partition for solving: parity/smp.py reads every cell that a
search window touches, across cell, county and state borders.
Writes cell_<lon>_<lat>.parquet (floor of the degrees) and manifest.json.
"""
import json
import multiprocessing as mp
import os
import shutil
import sys
import time

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
a = sys.argv[1:]
raw = a[a.index("--raw") + 1] if "--raw" in a else os.path.join(ROOT, "work", "SMP", "raw")
out = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "grid")
workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 10
tmp = out + ".parts"


def split(name):
    """One raw file -> one part file per cell it touches. Returns {cell: rows}."""
    t = pq.read_table(os.path.join(raw, name))
    b = shapely.bounds(shapely.from_wkb(t["Shape"].to_numpy(zero_copy_only=False)))
    for k, col in enumerate(("xmin", "ymin", "xmax", "ymax")):
        t = t.append_column(col, pa.array(b[:, k]))
    c = np.floor(b).astype(np.int64)  # cell index of each corner
    nx, ny = c[:, 2] - c[:, 0] + 1, c[:, 3] - c[:, 1] + 1
    rows = np.repeat(np.arange(t.num_rows), nx * ny)  # one row per (street, cell)
    k = np.arange(len(rows)) - np.repeat(np.cumsum(nx * ny) - nx * ny, nx * ny)
    cx, cy = c[rows, 0] + k % nx[rows], c[rows, 1] + k // nx[rows]
    home = (cx == c[rows, 0]) & (cy == c[rows, 1])
    counts = {}
    order = np.lexsort((cy, cx))
    cut = np.flatnonzero((np.diff(cx[order]) != 0) | (np.diff(cy[order]) != 0)) + 1
    for g in np.split(order, cut):
        cell = f"{cx[g[0]]}_{cy[g[0]]}"
        part = t.take(pa.array(rows[g])).append_column("home", pa.array(home[g]))
        os.makedirs(os.path.join(tmp, cell), exist_ok=True)
        pq.write_table(part, os.path.join(tmp, cell, name), compression="zstd")
        counts[cell] = len(g)
    return counts


def merge(cell):
    t = pq.read_table(os.path.join(tmp, cell))
    pq.write_table(t, os.path.join(out, f"cell_{cell}.parquet"), compression="zstd")
    return cell, t.num_rows, int(pa.compute.sum(t["home"]).as_py())


if __name__ == "__main__":
    import pyarrow.compute  # noqa: F401
    t0 = time.perf_counter()
    for d in (tmp, out):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(out)
    names = sorted(n for n in os.listdir(raw) if n.endswith(".parquet"))
    with mp.get_context("spawn").Pool(workers) as pool:
        pool.map(split, names, chunksize=1)
        cells = pool.map(merge, sorted(os.listdir(tmp)), chunksize=8)
    shutil.rmtree(tmp)
    source = json.load(open(os.path.join(raw, "manifest.json")))["rows"]
    manifest = {"source_rows": source, "cells": len(cells), "rows": sum(c[1] for c in cells),
                "home_rows": sum(c[2] for c in cells), "largest_cell": max(cells, key=lambda c: c[1])[:2],
                "seconds": round(time.perf_counter() - t0, 1), "cell_rows": {c[0]: c[1] for c in cells}}
    assert manifest["home_rows"] == source, f"home rows {manifest['home_rows']}, source rows {source}"
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f)
    print(json.dumps({k: v for k, v in manifest.items() if k != "cell_rows"}))
