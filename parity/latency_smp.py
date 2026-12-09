"""Latency of the national /sa endpoint (cuda/server_smp.py). Runs on the GPU host, against the live server.

usage: python parity/latency_smp.py [--base http://localhost:8765] [--n 100] [--seed 11] [--out results/latency_smp.md]

Two sets of start points: the centres of 20 large cities (dense streets), each moved by up to 2 km, and
--n random places in the lower 48 states with a street within 5 km (mostly rural).
Each request is sent two times: the first can make new tiles (first visit), the second finds them (warm).
A tile makes the tables of Builder.polygon_fast in the background after its first use; the third visit (fast)
is sent when every tile of the request has them.
Times are server times from the response (solve = GPU shortest paths, polygon = tiles + union) and the round trip.
"""
import json
import random
import sys
import time
import urllib.request

import numpy as np

from smp import CITIES  # run as python parity/latency_smp.py: parity/ is on the path

a = sys.argv[1:]
base = a[a.index("--base") + 1] if "--base" in a else "http://localhost:8765"
n = int(a[a.index("--n") + 1]) if "--n" in a else 100
seed = int(a[a.index("--seed") + 1]) if "--seed" in a else 11
out = a[a.index("--out") + 1] if "--out" in a else None
rng = random.Random(seed)


def get(lon, lat, m):
    t0 = time.perf_counter()
    p = json.load(urllib.request.urlopen(f"{base}/sa?lon={lon:.6f}&lat={lat:.6f}&minutes={m}"))["properties"]
    p["round_trip_ms"] = (time.perf_counter() - t0) * 1000
    return p


places = []
while len(places) < n:
    lon, lat = rng.uniform(-124.7, -67.0), rng.uniform(25.1, 49.4)
    if "streets" in get(lon, lat, 1):
        places.append((lon, lat))
sets = {"city": [(x + rng.uniform(-0.02, 0.02), y + rng.uniform(-0.018, 0.018)) for x, y in CITIES[:20]], "place": places}
net = json.load(urllib.request.urlopen(base + "/config"))["national"]
rows = ["| start points | minutes | visit | n | streets reached p50 | solve p50 ms | solve p95 ms | polygon p50 ms | polygon p95 ms | server total p50 ms | server total p95 ms | round trip p50 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|"]
for name, pts in sets.items():
    for m in (1, 5, 10):
        runs = {"first": [], "warm": [], "fast": []}
        for lon, lat in pts:
            for visit in ("first", "warm"):
                p = get(lon, lat, m)
                if "streets" in p:
                    runs[visit].append(p)
        for lon, lat in pts:  # fast: after the background tables of the tiles are made
            for _ in range(240):
                p = get(lon, lat, m)
                if "streets" not in p or p["fast"] == p["tiles"]:
                    break
                time.sleep(0.5)
            p = get(lon, lat, m)
            if "streets" in p and p["fast"] == p["tiles"]:
                runs["fast"].append(p)
        for visit, ps in runs.items():
            col = lambda k: np.array([p[k] for p in ps])  # noqa: E731
            rows.append(f"| {name} | {m} | {visit} | {len(ps)} | {np.median(col('streets')):.0f} | "
                        + " | ".join(f"{np.percentile(col(k), q):.1f}" for k in ("solve_ms", "polygon_ms", "total_ms") for q in (50, 95))
                        + f" | {np.median(col('round_trip_ms')):.1f} |")
            print(rows[-1], flush=True)
text = (f"# National /sa latency ({net['streets']:,} streets, {net['nodes']:,} junctions, one GPU; sequential requests, seed {seed})\n\n"
        + "\n".join(rows) + "\n")
if out:
    open(out, "w").write(text)
