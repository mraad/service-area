"""Live CUDA service-area server for the national StreetMap Premium graph (also serves web/).

usage: python cuda/server_smp.py [--graph work/SMP/graph] [--port 8765]     page: /national.html
GET /sa?lon=&lat=&minutes=1..10  -> GeoJSON Feature (WGS84). properties: the time of each stage in ms
                                    (snap, solve, polygon, total), streets reached, tiles used, tiles made (cold),
                                    tiles that have their fast tables (fast)
GET /config                      -> {portalUrl, clientId, national: {streets, nodes, states, load_s}}
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import shapely
import uvicorn
from fastapi import FastAPI, Query
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from national import MAX_SNAP_M, National  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
a = sys.argv[1:]
nat = National(a[a.index("--graph") + 1] if "--graph" in a else os.path.join(ROOT, "work", "SMP", "graph"))
pool = ThreadPoolExecutor(16)  # GEOS releases the GIL: tiles are made and run on 16 threads
union_pool = ThreadPoolExecutor(16)  # the union inside one tile (a second pool: a tile task waits for it)
app = FastAPI()


@app.get("/sa")
def sa(lon: float = Query(ge=-125.5, le=-66.0, allow_inf_nan=False),  # the lower 48 states; outside it the
       lat: float = Query(ge=24.0, le=50.0, allow_inf_nan=False),     # projection has no finite point (422)
       minutes: float = Query(5.0, gt=0, le=10, allow_inf_nan=False)):
    t0 = time.perf_counter()
    edge, frac, snap = nat.locate(lon, lat)
    t1 = time.perf_counter()
    props = {"minutes": minutes, "snap_m": round(snap, 1), "snap_ms": round((t1 - t0) * 1000, 2)}
    geom = shapely.Polygon()
    if snap <= MAX_SNAP_M:
        with nat.lock_gpu:  # one solve at a time: the kept cost array belongs to one solve
            edges, ivs = nat.reach(edge, frac, minutes)
        t2 = time.perf_counter()
        geom, info = nat.polygon(edges, ivs, pool, union_pool)
        t3 = time.perf_counter()
        props.update(streets=len(edges), solve_ms=round((t2 - t1) * 1000, 2), polygon_ms=round((t3 - t2) * 1000, 2),
                     tiles=info["tiles"], cold=info["cold"], fast=info["fast"], build_ms=round(info["build_ms"], 2))
    props["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    body = '{"type":"Feature","properties":%s,"geometry":%s}' % (json.dumps(props), shapely.to_geojson(nat.ll(geom)))
    return Response(body, media_type="application/json")


@app.get("/config")
def config():
    return {"portalUrl": os.environ.get("ARCGIS_PORTAL_URL"), "clientId": os.environ.get("ARCGIS_CLIENT_ID"),
            "national": {"streets": len(nat.g.wf), "nodes": nat.g.N, "states": len(nat.meta["states"]),
                         "load_s": round(nat.load_s, 1)}}


app.mount("/", StaticFiles(directory=os.path.join(ROOT, "web"), html=True), name="web")

if __name__ == "__main__":
    port = int(a[a.index("--port") + 1]) if "--port" in a else 8765
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
