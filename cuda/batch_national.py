"""Lines of the national solver (cuda/national.py, Graph.reach_sparse) for the NetworkX reference check.

usage: python cuda/batch_national.py [--graph work/SMP/graph] [--points work/SMP/start_points.parquet]
                                     [--out work/SMP/cuda] [--make 300] [--seed 7]

--make N writes the start points first: N random streets of the national graph (the first 20 at position 0
or 1, on a node), and the centres of 30 cities snapped to the nearest street (dense streets; many are at a
state border, so a solve crosses it). A start point is (OBJECTID, frac): the street and the position along it
from the From node, 0 to 1; lon/lat are for the reference window only.
Then it solves every start point on the whole-country graph and writes the reached interval of every
street for 1, 5 and 10 min in the layout of parity/reference_nx.py, for parity/compare_ref.py.
"""
import json
import os
import sys
import time

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "parity"))
import smp  # noqa: E402
from national import National  # noqa: E402

BREAKS = [1.0, 5.0, 10.0]


def main():
    a = sys.argv[1:]
    graph = a[a.index("--graph") + 1] if "--graph" in a else os.path.join(ROOT, "work", "SMP", "graph")
    points = a[a.index("--points") + 1] if "--points" in a else os.path.join(ROOT, "work", "SMP", "start_points.parquet")
    out = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "cuda")
    nat = National(graph)
    g = nat.g
    if "--make" in a:
        n = int(a[a.index("--make") + 1])
        rng = np.random.default_rng(int(a[a.index("--seed") + 1]) if "--seed" in a else 7)
        edge, frac = rng.integers(0, len(g.wf), n), rng.random(n)
        frac[:20] = [0.0, 1.0] * 10
        rows = [("street", int(e), float(f)) for e, f in zip(edge, frac)] + [("city",) + nat.locate(x, y)[:2] for x, y in smp.CITIES]
        pts = []
        for i, (kind, e, f) in enumerate(rows):
            lon, lat = nat.to_ll.transform(*shapely.get_coordinates(shapely.line_interpolate_point(g.geom[e], f, normalized=True))[0])
            pts.append({"id": i, "kind": kind, "OBJECTID": int(g.eid[e]), "frac": f, "lon": lon, "lat": lat})
        pq.write_table(pa.Table.from_pylist(pts), points)
    pts = pq.read_table(points).to_pylist()
    order = np.argsort(g.eid, kind="stable")  # OBJECTID -> street index
    os.makedirs(out, exist_ok=True)
    for old in os.listdir(out):  # files of an earlier run must not mix with this one
        if old == "summary.json" or (old.startswith("group_") and old.endswith(".parquet")):
            os.remove(os.path.join(out, old))
    solve_s, rows = 0.0, 0
    for key, group in sorted(smp.groups(pts).items()):
        parts = []
        for p in group:
            e = int(order[np.searchsorted(g.eid, p["OBJECTID"], sorter=order)])
            assert g.eid[e] == p["OBJECTID"], f"street {p['OBJECTID']} is not in the national graph"
            t0 = time.perf_counter()
            r = g.reach_sparse(e, p["frac"], BREAKS)
            solve_s += time.perf_counter() - t0
            parts.append(pa.table({"id": np.full(len(r["edge"]), p["id"], np.int32), "brk": r["brk"], "OBJECTID": g.eid[r["edge"]],
                                   **{k: r[k] for k in ("a1", "b0", "c0", "c1", "s0", "s1")}}))
            rows += len(r["edge"])
        pq.write_table(pa.concat_tables(parts), os.path.join(out, f"group_{key}.parquet"), compression="zstd")
    summary = {"engine": "Graph.reach_sparse on the national graph", "streets": len(g.wf), "nodes": g.N,
               "points": len(pts), "rows": rows, "solve_s": solve_s, "solve_ms_per_point": 1000 * solve_s / len(pts)}
    json.dump(summary, open(os.path.join(out, "summary.json"), "w"))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
