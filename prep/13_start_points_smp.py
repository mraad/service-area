"""Start points for the StreetMap Premium reference solves. Runs on spark1.

usage: python prep/13_start_points_smp.py [--border 500] [--seed 7]

Two sets, saved to work/SMP/start_points.parquet and results/smp_start_points.csv:
- franklin: the 2,000 Franklin County crashes of the ArcGIS run (work/Franklin_s2000), snapped to the
  nearest street a car may use;
- border: random positions on streets that have a second state within 10 km (seeded), to test that a
  solve does not stop at a state border.
A start point is defined by (OBJECTID, frac): the street and the position along it from the From node,
0 to 1. lon/lat are for maps only.
A car may use a street when F_AUTOMOBILES or T_AUTOMOBILES is N (travel allowed From->To or To->From).
"""
import csv
import json
import math
import os
import sys

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import shapely
from pyproj import Transformer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "parity"))
import smp  # noqa: E402

a = sys.argv[1:]
n_border = int(a[a.index("--border") + 1]) if "--border" in a else 500
seed = int(a[a.index("--seed") + 1]) if "--seed" in a else 7
COLS = ["OBJECTID", "ORDER1_ABBR", "F_AUTOMOBILES", "T_AUTOMOBILES", "Shape"]


def usable(t):
    return t.filter(pc.or_(pc.equal(t["F_AUTOMOBILES"], "N"), pc.equal(t["T_AUTOMOBILES"], "N")))


def franklin():
    d = os.path.join(ROOT, "work", "Franklin_s2000")
    cids = [int(n) for n in pq.read_table(os.path.join(d, "esri_facilities.parquet"), columns=["Name"])["Name"].to_pylist()]
    t = pq.read_table(os.path.join(d, "crashes.parquet"), columns=["CID", "x", "y"])
    t = t.filter(pc.is_in(t["CID"], pa.array(cids)))
    lon, lat = Transformer.from_crs(3735, 4326, always_xy=True).transform(t["x"].to_numpy(), t["y"].to_numpy())
    lon0, lat0 = float(np.mean(lon)), float(np.mean(lat))
    km = 6 + max(np.ptp(lat) * smp.KM_PER_DEG_LAT, np.ptp(lon) * 111.320 * math.cos(math.radians(lat0))) / 2
    s = usable(smp.near(lon0, lat0, km, COLS))
    k = math.cos(math.radians(lat0))  # one scale for the county: distances in degrees of latitude
    geom = shapely.transform(shapely.from_wkb(s["Shape"].to_numpy(zero_copy_only=False)), lambda c: c * [k, 1.0])
    geom = shapely.get_geometry(geom, 0)  # every street is one line
    pts = shapely.points(lon * k, lat)
    idx = shapely.STRtree(geom).nearest(pts)
    frac = shapely.line_locate_point(geom[idx], pts, normalized=True)
    snap_m = shapely.distance(geom[idx], pts) * smp.KM_PER_DEG_LAT * 1000
    oid, state = s["OBJECTID"].to_numpy()[idx], s["ORDER1_ABBR"].to_numpy(zero_copy_only=False)[idx]
    return [{"kind": "franklin", "cid": int(c), "lon": float(x), "lat": float(y), "OBJECTID": int(o), "frac": float(f),
             "snap_m": float(m), "states": st} for c, x, y, o, f, m, st in zip(t["CID"].to_pylist(), lon, lat, oid, frac, snap_m, state)]


def border(n):
    rng = np.random.default_rng(seed)
    cell_rows = json.load(open(os.path.join(smp.GRID, "manifest.json")))["cell_rows"]
    multi = []  # cells that hold streets of two or more states
    for cell in sorted(cell_rows):
        st = pq.read_table(os.path.join(smp.GRID, f"cell_{cell}.parquet"), columns=["ORDER1_ABBR"])["ORDER1_ABBR"]
        if pc.count_distinct(st).as_py() > 1:
            multi.append(cell)
    out, tried = [], 0
    while len(out) < n:
        tried += 1
        cell = multi[rng.integers(len(multi))]
        t = pq.read_table(os.path.join(smp.GRID, f"cell_{cell}.parquet"), columns=COLS + ["home"])
        t = usable(t.filter(t["home"]))
        for row in rng.choice(t.num_rows, size=min(40, t.num_rows), replace=False):  # several tries per cell read
            r = t.slice(int(row), 1).to_pylist()[0]
            frac = float(rng.uniform(0.05, 0.95))
            p = shapely.line_interpolate_point(shapely.get_geometry(shapely.from_wkb(r["Shape"]), 0), frac, normalized=True)
            states = sorted(set(usable(smp.near(p.x, p.y, 10.0, COLS))["ORDER1_ABBR"].to_pylist()))
            if len(states) > 1 and len(out) < n:
                out.append({"kind": "border", "cid": None, "lon": p.x, "lat": p.y, "OBJECTID": r["OBJECTID"], "frac": frac,
                            "snap_m": 0.0, "states": " ".join(states)})
    print(f"border: {len(multi)} of {len(cell_rows)} cells hold two or more states; {tried} cell reads for {n} points")
    return out


rows = franklin() + border(n_border)
for i, r in enumerate(rows):
    r["id"] = i
table = pa.Table.from_pylist(rows)
pq.write_table(table, os.path.join(ROOT, "work", "SMP", "start_points.parquet"))
os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
with open(os.path.join(ROOT, "results", "smp_start_points.csv"), "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["id", "kind", "cid", "lon", "lat", "OBJECTID", "frac", "snap_m", "states"])
    w.writeheader()
    w.writerows(rows)
fr = [r for r in rows if r["kind"] == "franklin"]
bo = [r for r in rows if r["kind"] == "border"]
snap = np.array([r["snap_m"] for r in fr])
pairs = {}
for r in bo:
    pairs[r["states"]] = pairs.get(r["states"], 0) + 1
print(json.dumps({"franklin": len(fr), "franklin_snap_m_p50_p99_max": [round(float(v), 1) for v in (np.median(snap), np.percentile(snap, 99), snap.max())],
                  "franklin_distinct_streets": len({r["OBJECTID"] for r in fr}), "border": len(bo), "border_state_groups": len(pairs),
                  "border_three_or_more_states": sum(v for k, v in pairs.items() if len(k.split()) > 2),
                  "most_common_groups": dict(sorted(pairs.items(), key=lambda kv: -kv[1])[:8])}))
