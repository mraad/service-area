"""Batch CUDA service-area lines on the StreetMap Premium network (directed, node ids). Lines only.

usage: python cuda/batch_smp.py [--points work/SMP/start_points.parquet] [--out work/SMP/cuda] [--km 27]

For each group of nearby start points (parity/smp.py groups) it builds one graph from every street
within --km of the group, across cell, county and state borders, and writes the reached interval of
every street for 1, 5 and 10 min, in the column layout of parity/reference_nx.py (the reference).
Travel From->To costs FT_Minutes and is allowed when F_AUTOMOBILES = N; To->From costs TF_Minutes and
is allowed when T_AUTOMOBILES = N.
"""
import json
import os
import sys
import time

import cupy as cp
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "parity"))
import smp  # noqa: E402
from engine import Graph  # noqa: E402

BREAKS = [1.0, 5.0, 10.0]
COLS = ["OBJECTID", "FromNodeID", "ToNodeID", "FT_Minutes", "TF_Minutes", "F_AUTOMOBILES", "T_AUTOMOBILES"]
GPU_BYTES = 4e9  # working memory for one chunk of start points


def main():
    a = sys.argv[1:]
    points = a[a.index("--points") + 1] if "--points" in a else os.path.join(ROOT, "work", "SMP", "start_points.parquet")
    out = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "cuda")
    km = float(a[a.index("--km") + 1]) if "--km" in a else 27.0
    os.makedirs(out, exist_ok=True)
    for old in os.listdir(out):  # files of an earlier run must not mix with this one
        if old == "summary.json" or (old.startswith("group_") and old.endswith(".parquet")):
            os.remove(os.path.join(out, old))
    jobs = smp.groups(pq.read_table(points).to_pylist())
    Graph.from_arrays([0], np.array([0]), np.array([1]), [1.0], [1.0]).sssp([0], [0.5], 1.0)  # compile the kernel
    t = {"build_s": 0.0, "sssp_s": 0.0, "reached_s": 0.0, "write_s": 0.0}
    n_points = rows = 0
    wall = time.perf_counter()
    for key, pts in sorted(jobs.items()):
        t0 = time.perf_counter()
        s = smp.around(pts, km, COLS)
        wf = np.where(pc.equal(s["F_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False), s["FT_Minutes"].to_numpy(), np.inf)
        wb = np.where(pc.equal(s["T_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False), s["TF_Minutes"].to_numpy(), np.inf)
        g = Graph.from_arrays(s["OBJECTID"].to_numpy(), s["FromNodeID"].to_numpy(), s["ToNodeID"].to_numpy(), wf, wb)
        g.dev()
        cp.cuda.Device().synchronize()
        t["build_s"] += time.perf_counter() - t0
        ids = np.array([p["id"] for p in pts], np.int32)
        edge = np.array([g.eid_to_idx[p["OBJECTID"]] for p in pts])
        frac = np.array([p["frac"] for p in pts], np.float64)
        chunk = max(1, int(GPU_BYTES / (20 * g.N + 40 * len(g.wf))))  # sssp: 20 bytes per node; reached: ~40 per street
        parts = []
        for i in range(0, len(pts), chunk):
            sl = slice(i, i + chunk)
            t1 = time.perf_counter()
            dist = g.sssp(edge[sl], frac[sl], max(BREAKS))
            cp.cuda.Device().synchronize()
            t2 = time.perf_counter()
            r = g.reached(dist, edge[sl], frac[sl], BREAKS)
            del dist
            t3 = time.perf_counter()
            parts.append(pa.table({"id": ids[sl][r["fac"]], "brk": r["brk"], "OBJECTID": g.eid[r["edge"]],
                                   "a1": r["a1"], "b0": r["b0"], "c0": r["c0"], "c1": r["c1"], "s0": r["s0"], "s1": r["s1"]}))
            t["sssp_s"] += t2 - t1
            t["reached_s"] += t3 - t2
        t4 = time.perf_counter()
        table = pa.concat_tables(parts)
        pq.write_table(table, os.path.join(out, f"group_{key}.parquet"), compression="zstd")
        t["write_s"] += time.perf_counter() - t4
        n_points += len(pts)
        rows += table.num_rows
        del g
        cp.get_default_memory_pool().free_all_blocks()
    summary = {"points": n_points, "groups": len(jobs), "rows": rows, "km": km, "breaks": BREAKS, **t,
               "wall_s": time.perf_counter() - wall, "gpu": cp.cuda.runtime.getDeviceProperties(0)["name"].decode()}
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
