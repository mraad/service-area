"""Tiled polygons against one untiled Builder on the same reached streets (national graph). Runs on the GPU host.

usage: python parity/compare_tiles.py [--graph work/SMP/graph] [--n 60] [--seed 7] [--minutes 1,5,10] [--slow]

Start points: random streets (uniform over streets, so mostly where streets are dense) and the same number of
random places (uniform over the lower 48, snapped; mostly rural). Gate as parity/compare.py for polygons:
IoU >= 0.99 and Hausdorff <= 50 ft. Writes results/smp_tiles.md and exits 1 when a polygon fails.
Tiles use Builder.polygon_fast. --slow: tiles use Builder.polygon, the path of a first visit
(results/smp_tiles_slow.md); run it after a change to national.Tile.
"""
import json
import os
import sys
import time

import numpy as np
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "cuda"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compare import hausdorff  # noqa: E402  (the measure of the Network Analyst gate)
from national import FT, MAX_SNAP_M, National  # noqa: E402

a = sys.argv[1:]
n = int(a[a.index("--n") + 1]) if "--n" in a else 60
seed = int(a[a.index("--seed") + 1]) if "--seed" in a else 7
breaks = [float(v) for v in (a[a.index("--minutes") + 1] if "--minutes" in a else "1,5,10").split(",")]
nat = National(a[a.index("--graph") + 1] if "--graph" in a else os.path.join(ROOT, "work", "SMP", "graph"),
               tables="never" if "--slow" in a else "now")
rng = np.random.default_rng(seed)
starts = [("street", int(e), float(f)) for e, f in zip(rng.integers(0, len(nat.g.wf), n), rng.random(n))]
while len(starts) < 2 * n:
    e, f, snap = nat.locate(rng.uniform(-124.7, -67.0), rng.uniform(25.1, 49.4))
    if snap <= MAX_SNAP_M:
        starts.append(("place", e, f))
rows, fails = [], 0
for kind, e, f in starts:
    for B in breaks:
        edges, ivs = nat.reach(e, f, B)
        t0 = time.perf_counter()
        tiled, info = nat.polygon(edges, ivs)
        t1 = time.perf_counter()
        ref = nat.untiled(edges, ivs)
        t2 = time.perf_counter()
        union = shapely.area(shapely.union(tiled, ref))
        iou = shapely.area(shapely.intersection(tiled, ref)) / union if union else 1.0
        to_ft = 1.0 / (nat.k[e] * FT)  # projected metres -> true feet at the start street
        haus = hausdorff(tiled, ref) * to_ft if union else 0.0
        ok = iou >= 0.99 and haus <= 50.0
        fails += not ok
        # A failure can be a slit of no width in one polygon (Builder float noise where flat caps nearly touch).
        # It is labelled, not hidden: the gate stays as it is. Closed: gaps narrower than 2 mm filled on both sides.
        closed = None if ok else hausdorff(*(shapely.buffer(shapely.buffer(g, 0.001), -0.001) for g in (tiled, ref))) * to_ft
        lon, lat = nat.to_ll.transform(*shapely.get_coordinates(shapely.line_interpolate_point(nat.g.geom[e], f, normalized=True))[0])
        rows.append({"kind": kind, "lon": round(lon, 5), "lat": round(lat, 5), "minutes": B, "streets": len(edges),
                     "tiles": info["tiles"], "iou": iou, "hausdorff_ft": haus, "ok": bool(ok), "hausdorff_closed_ft": closed,
                     "tiled_s": t1 - t0, "untiled_s": t2 - t1})
        print(json.dumps(rows[-1]), flush=True)
with open(os.path.join(ROOT, "results", "smp_tiles_slow.md" if "--slow" in a else "smp_tiles.md"), "w") as fh:
    fh.write(f"# Tiled against untiled polygons, national StreetMap Premium graph\n\n"
             f"- Tiles use: {'Builder.polygon (first visit)' if '--slow' in a else 'Builder.polygon_fast'}.\n"
             f"- Start points: {n} random streets and {n} random places, seed {seed}; breaks {breaks} min.\n"
             f"- Polygons: {len(rows)}; pass (IoU >= 0.99 and Hausdorff <= 50 ft): {len(rows) - fails}; fail: {fails}.\n"
             f"- Minimum IoU: {min(r['iou'] for r in rows):.6f}; maximum Hausdorff: {max(r['hausdorff_ft'] for r in rows):.2f} ft.\n"
             f"- Failures that are only slits narrower than 2 mm (pass when such gaps are closed on both sides): "
             f"{sum(1 for r in rows if not r['ok'] and r['iou'] >= 0.99 and r['hausdorff_closed_ft'] <= 50.0)} of {fails}.\n"
             f"- Gate: **{'PASS' if not fails else 'FAIL'}**\n\n| kind | lon | lat | min | streets | tiles | IoU | Hausdorff ft |\n|---|---|---|---|---|---|---|---|\n")
    for r in sorted(rows, key=lambda r: (r["ok"], r["iou"]))[:25]:
        fh.write(f"| {r['kind']} | {r['lon']} | {r['lat']} | {r['minutes']:g} | {r['streets']} | {r['tiles']} | {r['iou']:.6f} | {r['hausdorff_ft']:.2f} |\n")
sys.exit(1 if fails else 0)
