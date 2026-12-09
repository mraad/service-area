"""National graph arrays from the exported StreetMap Premium table (work/SMP/raw). Runs on the GPU host.

usage: python prep/14_graph_smp.py [--raw work/SMP/raw] [--out work/SMP/graph] [--workers 12]

Keeps the lower 48 states and the District of Columbia, and only streets a car may use in one direction or both
(F_AUTOMOBILES / T_AUTOMOBILES = N: travel From->To / To->From is not restricted).
Writes .npy arrays, one row per street, in the order of the raw files:
  eid (OBJECTID), u, v (FromNodeID, ToNodeID), wf, wb (minutes; inf = travel not allowed),
  k (scale factor of the projection at the street: projected length / k = true length),
  coff (E + 1 offsets) and xy (all line coordinates), in the projection of cuda/national.py (metres).
One projection for the whole country: a solve and its polygon never stop at a file, tile or state border.
"""
import json
import multiprocessing as mp
import os
import sys
import time

import numpy as np
import pyarrow.compute as pc
import pyarrow.parquet as pq
import shapely
from pyproj import Proj, Transformer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LCC = "+proj=lcc +lat_1=33 +lat_2=45 +lat_0=39 +lon_0=-96 +datum=WGS84 +units=m"  # conformal; cuda/national.py reads it from meta.json
NOT_LOWER_48 = ["AK", "HI", "PR", "VI", "GU", "MP", "AS"]
COLS = ["OBJECTID", "FromNodeID", "ToNodeID", "FT_Minutes", "TF_Minutes", "F_AUTOMOBILES", "T_AUTOMOBILES",
        "ISOCountryCode", "ORDER1_ABBR", "Shape"]
a = sys.argv[1:]
raw = a[a.index("--raw") + 1] if "--raw" in a else os.path.join(ROOT, "work", "SMP", "raw")
out = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "graph")
workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 12


def one(name):
    t = pq.read_table(os.path.join(raw, name), columns=COLS)
    rows = t.num_rows
    fwd, back = pc.equal(t["F_AUTOMOBILES"], "N"), pc.equal(t["T_AUTOMOBILES"], "N")
    place = pc.and_(pc.equal(t["ISOCountryCode"], "USA"), pc.invert(pc.is_in(t["ORDER1_ABBR"], pc.cast(NOT_LOWER_48, t["ORDER1_ABBR"].type))))
    place = pc.fill_null(place, False)
    states = sorted(set(t.filter(place)["ORDER1_ABBR"].to_pylist()))
    t = t.filter(pc.and_(place, pc.or_(fwd, back)))
    g = shapely.line_merge(shapely.from_wkb(t["Shape"].to_numpy(zero_copy_only=False)))
    assert (shapely.get_type_id(g) == 1).all(), f"{name}: a street is not one line"
    xy, idx = shapely.get_coordinates(g, return_index=True)
    first = np.concatenate([[0], np.cumsum(np.bincount(idx, minlength=t.num_rows))[:-1]])
    k = Proj(LCC).get_factors(xy[first, 0], xy[first, 1]).meridional_scale  # projection scale at the start of each street
    xy = np.column_stack(Transformer.from_crs(4326, LCC, always_xy=True).transform(xy[:, 0], xy[:, 1]))
    wf = np.where(pc.equal(t["F_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False), t["FT_Minutes"].to_numpy(), np.inf)
    wb = np.where(pc.equal(t["T_AUTOMOBILES"], "N").to_numpy(zero_copy_only=False), t["TF_Minutes"].to_numpy(), np.inf)
    assert (wf > 0).all() and (wb > 0).all(), f"{name}: a travel time is not positive"
    return {"rows": rows, "place": int(pc.sum(place).as_py()), "states": states,
            "eid": t["OBJECTID"].to_numpy().astype(np.int64), "u": t["FromNodeID"].to_numpy(), "v": t["ToNodeID"].to_numpy(),
            "wf": wf, "wb": wb, "k": np.asarray(k, np.float64), "n": np.bincount(idx, minlength=t.num_rows), "xy": xy}


if __name__ == "__main__":
    t0 = time.perf_counter()
    manifest = json.load(open(os.path.join(raw, "manifest.json")))
    assert manifest["rows"] == manifest["source_rows"], "the export is not complete"
    with mp.Pool(workers) as pool:
        parts = pool.map(one, [f["file"] for f in manifest["files"]])
    os.makedirs(out, exist_ok=True)
    for k in ("eid", "u", "v", "wf", "wb", "k", "xy"):
        np.save(os.path.join(out, k + ".npy"), np.concatenate([p[k] for p in parts]))
    n = np.concatenate([p["n"] for p in parts])
    np.save(os.path.join(out, "coff.npy"), np.concatenate([[0], np.cumsum(n)]))
    states = sorted(set().union(*(p["states"] for p in parts)))
    meta = {"source_rows": sum(p["rows"] for p in parts), "lower_48_rows": sum(p["place"] for p in parts),
            "streets": int(len(n)), "coordinates": int(n.sum()), "states": states, "projection": LCC,
            "seconds": round(time.perf_counter() - t0, 1)}
    assert meta["source_rows"] == manifest["rows"]
    assert len(states) == 49, f"expected 48 states and DC, found {len(states)}: {states}"
    json.dump(meta, open(os.path.join(out, "meta.json"), "w"), indent=1)
    print(json.dumps(meta))
