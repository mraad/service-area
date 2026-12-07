"""Checks on the exported StreetMap Premium street table (work/SMP/raw). Runs on spark1 (pyarrow, shapely, CuPy).

usage: python prep/11_check_smp.py [--raw work/SMP/raw] [--workers 10]

Answers, before any engine reads the table: do the node ids agree with the line end points, are the
travel times usable, how many streets are one-way or closed to cars, how fast is the fastest street
(this sets the search distance for a 10-minute area), and how connected is the network.
Writes results/smp_checks.json and prints it.
"""
import json
import multiprocessing as mp
import os
import sys
from collections import Counter

import numpy as np
import pyarrow.parquet as pq
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
a = sys.argv[1:]
raw = a[a.index("--raw") + 1] if "--raw" in a else os.path.join(ROOT, "work", "SMP", "raw")
workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 10
FLAGS = ["DirTravel", "FerryType", "Ramp", "Roundabout", "Paved", "PublicAccess", "RestrictCars", "F_AUTOMOBILES",
         "T_AUTOMOBILES", "F_THROUGH_TRAFFIC", "T_THROUGH_TRAFFIC", "LIMITED_ACCESS_ROAD", "ISOCountryCode", "FuncClass"]


def one(name):
    t = pq.read_table(os.path.join(raw, name))
    g = shapely.from_wkb(t["Shape"].to_numpy(zero_copy_only=False))
    parts = shapely.get_num_geometries(g)
    first = shapely.get_coordinates(shapely.get_point(shapely.get_geometry(g, 0), 0))
    last = shapely.get_coordinates(shapely.get_point(shapely.get_geometry(g, -1), -1))
    ft, tf, m = (t[c].to_numpy() for c in ("FT_Minutes", "TF_Minutes", "Meters"))
    with np.errstate(divide="ignore", invalid="ignore"):
        kph = m / 1000.0 / (np.minimum(ft, tf) / 60.0)  # the faster direction
    ok = np.isfinite(kph)
    oh = (t["ORDER1_ABBR"].to_numpy(zero_copy_only=False) == "OH")
    return {
        "rows": t.num_rows,
        "f": t["FromNodeID"].to_numpy(), "t": t["ToNodeID"].to_numpy(), "first": first, "last": last,
        "fz": t["F_ZLEV"].to_numpy(), "tz": t["T_ZLEV"].to_numpy(),
        "multi_part": int((parts != 1).sum()), "empty": int(shapely.is_empty(g).sum()),
        "bbox": [float(v) for v in shapely.total_bounds(g)],
        "minutes_null_or_nonpositive": int((~(ft > 0)).sum() + (~(tf > 0)).sum()),
        "ft_ne_tf": int((ft != tf).sum()),
        "meters_nonpositive": int((~(m > 0)).sum()),
        "kph_max": float(kph[ok].max()), "kph_hist": np.histogram(kph[ok], bins=[0, 10, 30, 50, 70, 90, 110, 130, 150, 1e9])[0],
        "over_130": [(int(o), float(k)) for o, k in zip(t["OBJECTID"].to_numpy()[ok & (kph > 130)][:5], kph[ok & (kph > 130)][:5])],
        "meters_total": float(m.sum()),
        "flags": {c: Counter(t[c].to_pylist()) for c in FLAGS},
        "link_ids": t["Link_ID"].to_numpy(),
        "ohio": int(oh.sum()),
        "franklin_oh": int((oh & (t["ORDER8_NAME"].to_numpy(zero_copy_only=False) == "Franklin County")).sum()),
        "states": Counter(t["ORDER1_ABBR"].to_pylist()),
    }


def main():
    names = sorted(n for n in os.listdir(raw) if n.endswith(".parquet"))
    with mp.get_context("spawn").Pool(workers) as pool:
        parts = pool.map(one, names, chunksize=1)
    out: dict = {"files": len(names), "rows": sum(p["rows"] for p in parts)}
    for key in ("multi_part", "empty", "minutes_null_or_nonpositive", "ft_ne_tf", "meters_nonpositive", "ohio", "franklin_oh"):
        out[key] = sum(p[key] for p in parts)
    b = np.array([p["bbox"] for p in parts])
    out["bbox"] = [float(b[:, 0].min()), float(b[:, 1].min()), float(b[:, 2].max()), float(b[:, 3].max())]
    out["km_total"] = round(sum(p["meters_total"] for p in parts) / 1000)
    out["kph_max"] = max(p["kph_max"] for p in parts)
    out["kph_hist_0_10_30_50_70_90_110_130_150_up"] = [int(v) for v in sum(p["kph_hist"] for p in parts)]
    out["over_130_examples"] = [e for p in parts for e in p["over_130"]][:8]
    out["flags"] = {c: dict(sum((p["flags"][c] for p in parts), Counter()).most_common(12)) for c in FLAGS}
    states = sum((p["states"] for p in parts), Counter())
    out["states"] = len(states)
    out["largest_states"] = dict(states.most_common(8))
    link = np.concatenate([p["link_ids"] for p in parts])
    out["link_id_duplicates"] = int(len(link) - len(np.unique(link)))

    # node ids against line end points
    node = np.concatenate([p["f"] for p in parts] + [p["t"] for p in parts])
    xy = np.concatenate([p["first"] for p in parts] + [p["last"] for p in parts])
    z = np.concatenate([p["fz"] for p in parts] + [p["tz"] for p in parts])
    f, t = np.concatenate([p["f"] for p in parts]), np.concatenate([p["t"] for p in parts])
    out["self_loops"] = int((f == t).sum())
    order = np.argsort(node, kind="stable")
    node_s, xy_s, z_s = node[order], xy[order], z[order]
    start = np.flatnonzero(np.r_[True, node_s[1:] != node_s[:-1]])
    out["nodes"] = int(len(start))
    spread = np.maximum(np.maximum.reduceat(xy_s[:, 0], start) - np.minimum.reduceat(xy_s[:, 0], start),
                        np.maximum.reduceat(xy_s[:, 1], start) - np.minimum.reduceat(xy_s[:, 1], start))
    out["nodes_with_more_than_one_end_point"] = int((spread > 0).sum())
    out["largest_end_point_spread_degrees"] = float(spread.max())
    out["nodes_with_more_than_one_z_level"] = int((np.maximum.reduceat(z_s, start) != np.minimum.reduceat(z_s, start)).sum())
    # the other direction: one end point shared by different node ids (streets that meet in the plane but not in the network)
    pt = np.unique(np.column_stack([xy_s[start], node_s[start].astype(np.float64)]), axis=0)
    same = np.all(pt[1:, :2] == pt[:-1, :2], axis=1)
    out["end_points_shared_by_different_nodes"] = int(same.sum())
    deg = np.diff(np.r_[start, len(node_s)])
    out["node_degree_1_2_3_4_5up"] = [int((deg == k).sum()) for k in (1, 2, 3, 4)] + [int((deg >= 5).sum())]

    # connected components (streets as undirected links), on the GPU: every node takes the lowest label of
    # its neighbours, then labels are followed to their own label, until nothing changes.
    # (cupyx connected_components needs pylibcugraph, which is not installed.)
    import cupy as cp
    import cupyx
    ids, inv = np.unique(np.concatenate([f, t]), return_inverse=True)
    u, v = cp.asarray(inv[:len(f)]), cp.asarray(inv[len(f):])
    n = len(ids)
    label = cp.arange(n, dtype=cp.int64)
    rounds = 0
    while True:
        before = label.copy()
        low = cp.minimum(label[u], label[v])
        cupyx.scatter_min(label, u, low)
        cupyx.scatter_min(label, v, low)
        label = label[label]
        rounds += 1
        if bool((label == before).all()):
            break
    assert bool((label[u] == label[v]).all()), "a street joins two labels"
    sizes = cp.asnumpy(cp.bincount(label))
    sizes = sizes[sizes > 0]
    out["components"] = int(len(sizes))
    out["component_rounds"] = rounds
    out["largest_component_share_of_nodes"] = float(sizes.max() / n)
    out["components_with_100_or_more_nodes"] = int((sizes >= 100).sum())

    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    with open(os.path.join(ROOT, "results", "smp_checks.json"), "w") as fh:
        json.dump(out, fh, indent=1)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
