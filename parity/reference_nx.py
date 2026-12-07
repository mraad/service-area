"""NetworkX reference for service areas on the StreetMap Premium network. Runs on spark1 (CPU only).

usage: python parity/reference_nx.py [--points work/SMP/start_points.parquet] [--out work/SMP/ref_nx]
                                     [--km 27] [--workers 10] [--only ID,ID,...]

For each start point (street OBJECTID, position frac from the From node) it solves a directed Dijkstra
(float64 minutes, travel away from the point, cutoff 10 min) and writes the reached interval of every
street for the breaks 1, 5 and 10 min, in the column layout of cuda/engine.py Graph.reached:
[0, a1] reached from the From node (cost c0 there), [b0, 1] from the To node (cost c1), [s0, s1] on the
start street. a1 = -1, b0 = 2, s0 > s1 mean "none".

Rules:
- Travel From->To costs FT_Minutes and is allowed when F_AUTOMOBILES = N; To->From costs TF_Minutes and is
  allowed when T_AUTOMOBILES = N. Nodes are the node ids of the table, never coordinates.
- The graph for a start point is every street in a square window of half-width --km around it, across
  cell, county and state borders (parity/smp.py). 27 km: the fastest street is 150 km/h, so nothing
  farther than 25 km can be reached in 10 minutes. `far_km` in the summary is the farthest reached street.
- A start at frac 0 or 1 stands on the From or To node: that node costs 0 in every case.
- Start points that are close together share one graph (one window around the group).
"""
import json
import math
import multiprocessing as mp
import os
import sys
import time

import networkx as nx
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import smp  # noqa: E402

BREAKS = [1.0, 5.0, 10.0]
COLS = ["OBJECTID", "FromNodeID", "ToNodeID", "FT_Minutes", "TF_Minutes", "F_AUTOMOBILES", "T_AUTOMOBILES",
        "ORDER1_ABBR", "xmin", "ymin", "xmax", "ymax"]
SOURCE = -1  # virtual start node; node ids of the table are positive

a = sys.argv[1:]
points_path = a[a.index("--points") + 1] if "--points" in a else os.path.join(ROOT, "work", "SMP", "start_points.parquet")
out_dir = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "ref_nx")
KM = float(a[a.index("--km") + 1]) if "--km" in a else 27.0
workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 10
only = {int(v) for v in a[a.index("--only") + 1].split(",")} if "--only" in a else None


def group(job):
    """One graph for a group of start points; returns the summary row of each point."""
    key, pts = job
    t0 = time.perf_counter()
    t = smp.around(pts, KM, COLS)
    fwd = pc.equal(t["F_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False)   # From -> To allowed
    back = pc.equal(t["T_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False)  # To -> From allowed
    oid, na, nb = (t[c].to_numpy() for c in ("OBJECTID", "FromNodeID", "ToNodeID"))
    ft, tf = t["FT_Minutes"].to_numpy(), t["TF_Minutes"].to_numpy()
    state = t["ORDER1_ABBR"].to_numpy(zero_copy_only=False)
    box = np.column_stack([t[c].to_numpy() for c in ("xmin", "ymin", "xmax", "ymax")])
    # arcs; where two streets join the same pair of nodes in the same direction the cheaper one gives the node cost
    u = np.concatenate([na[fwd], nb[back]])
    v = np.concatenate([nb[fwd], na[back]])
    w = np.concatenate([ft[fwd], tf[back]])
    order = np.lexsort((w, v, u))
    u, v, w = u[order], v[order], w[order]
    first = np.r_[True, (u[1:] != u[:-1]) | (v[1:] != v[:-1])]
    G = nx.DiGraph()
    G.add_weighted_edges_from(zip(u[first].tolist(), v[first].tolist(), w[first].tolist()))
    nodes, inv = np.unique(np.concatenate([na, nb]), return_inverse=True)
    ia, ib = inv[:len(na)], inv[len(na):]
    row_of = {int(o): i for i, o in enumerate(oid)}
    build_s = time.perf_counter() - t0

    summary, parts = [], []
    for p in pts:
        r = row_of[p["OBJECTID"]]
        f = p["frac"]
        t1 = time.perf_counter()
        # A start exactly at an end of its street stands on that node: the node costs 0 also when travel
        # towards it along the street is not allowed (frac 0 on a street that is one-way From->To).
        if fwd[r] or f == 1.0:
            G.add_edge(SOURCE, int(nb[r]), weight=(1.0 - f) * ft[r] if fwd[r] else 0.0)
        if back[r] or f == 0.0:
            G.add_edge(SOURCE, int(na[r]), weight=f * tf[r] if back[r] else 0.0)
        dist = nx.single_source_dijkstra_path_length(G, SOURCE, cutoff=max(BREAKS), weight="weight") if SOURCE in G else {}
        if SOURCE in G:
            G.remove_node(SOURCE)
        solve_s = time.perf_counter() - t1
        dist.pop(SOURCE, None)
        D = np.full(len(nodes), np.inf)
        if dist:
            D[np.searchsorted(nodes, np.fromiter(dist.keys(), np.int64, len(dist)))] = np.fromiter(dist.values(), np.float64, len(dist))
        da, db = D[ia], D[ib]
        own = np.zeros(len(oid), bool)
        own[r] = True
        info = {"id": p["id"], "kind": p["kind"], "graph_streets": int(len(oid)), "nodes_reached": len(dist), "solve_s": solve_s}
        for B in BREAKS:
            with np.errstate(invalid="ignore"):
                a1 = np.where(fwd & (da < B), np.clip((B - da) / ft, 0.0, 1.0), -1.0)
                b0 = np.where(back & (db < B), np.clip(1.0 - (B - db) / tf, 0.0, 1.0), 2.0)
            s0 = np.where(own, np.clip(f - B / tf, 0.0, 1.0) if back[r] else f, 2.0)
            s1 = np.where(own, np.clip(f + B / ft, 0.0, 1.0) if fwd[r] else f, -1.0)
            keep = (a1 >= 0) | (b0 <= 1) | (s0 <= s1)
            n = int(keep.sum())
            parts.append(pa.table({"id": np.full(n, p["id"], np.int32), "brk": np.full(n, B), "OBJECTID": oid[keep],
                                   "a1": a1[keep], "b0": b0[keep], "c0": da[keep], "c1": db[keep], "s0": s0[keep], "s1": s1[keep]}))
            info[f"streets_{B:g}"] = n
            if B == max(BREAKS):
                bx = box[keep]
                dx = np.maximum(np.abs(bx[:, 0] - p["lon"]), np.abs(bx[:, 2] - p["lon"])) * 111.320 * math.cos(math.radians(p["lat"]))
                dy = np.maximum(np.abs(bx[:, 1] - p["lat"]), np.abs(bx[:, 3] - p["lat"])) * smp.KM_PER_DEG_LAT
                info["far_km"] = float(np.hypot(dx, dy).max())
                info["states_reached"] = " ".join(sorted(set(state[keep].tolist())))
        summary.append(info)
    pq.write_table(pa.concat_tables(parts), os.path.join(out_dir, f"group_{key}.parquet"), compression="zstd")
    for s in summary:
        s["build_s_shared"] = build_s
    return summary


def main():
    pts = pq.read_table(points_path).to_pylist()
    if only:
        pts = [p for p in pts if p["id"] in only]
    os.makedirs(out_dir, exist_ok=True)
    for old in os.listdir(out_dir):  # files of an earlier run must not mix with this one
        if old == "summary.json" or (old.startswith("group_") and old.endswith(".parquet")):
            os.remove(os.path.join(out_dir, old))
    jobs = smp.groups(pts)
    t0 = time.perf_counter()
    with mp.get_context("spawn").Pool(workers) as pool:
        rows = [r for part in pool.imap_unordered(group, sorted(jobs.items()), chunksize=1) for r in part]
    rows.sort(key=lambda r: r["id"])
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump({"km": KM, "breaks": BREAKS, "groups": len(jobs), "wall_s": time.perf_counter() - t0, "points": rows}, f)
    solve = np.array([r["solve_s"] for r in rows])
    print(json.dumps({"points": len(rows), "groups": len(jobs), "wall_s": round(time.perf_counter() - t0, 1), "km": KM,
                      "solve_s_p50_p95_max": [round(float(v), 3) for v in (np.median(solve), np.percentile(solve, 95), solve.max())],
                      "far_km_max": round(max(r["far_km"] for r in rows), 2),
                      "streets_10_p50_max": [int(np.median([r["streets_10"] for r in rows])), max(r["streets_10"] for r in rows)]}))


if __name__ == "__main__":
    main()
