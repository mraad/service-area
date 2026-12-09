"""Large network faces (blocks) of the national graph (work/SMP/graph). Runs on the GPU host (CPU only).

usage: python prep/15_faces_smp.py [--graph work/SMP/graph] [--workers 40]

A tile of cuda/national.py holds the streets within HALO_M of its square, so it finds every face that is at
most HALO_M wide. A wider face can cross a tile border and is then found by no tile. This script finds those
faces once for the whole country: the country is polygonized in blocks of BLOCK_M with a margin of MARGIN_M,
and a face wider than HALO_M is kept by the block that holds the centre of its bounding box.
Faces are made by cuda/polygons.py noded_faces (streets split at bridge crossings), as in the tiles.
shortcut: a face that does not fit in a block with its margin (wider than 2 x MARGIN_M at least) is not kept,
so it is never filled; meta counts them (faces_too_wide). Raise MARGIN_M if such faces matter.
Writes faces.parquet (wkb, edges: national street indices) and faces_meta.json.
"""
import json
import multiprocessing as mp
import os
import sys
import time

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "cuda"))
from polygons import noded_faces  # noqa: E402
HALO_M = 1000.0     # must equal cuda/national.py HALO_M (checked there against faces_meta.json)
BLOCK_M = 50_000.0
MARGIN_M = 25_000.0
a = sys.argv[1:]
graph = a[a.index("--graph") + 1] if "--graph" in a else os.path.join(ROOT, "work", "SMP", "graph")
workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 40
G = {}  # arrays of the parent, read by the forked workers


def block(key):
    bx, by = key
    x0, y0 = bx * BLOCK_M, by * BLOCK_M
    box = (x0 - MARGIN_M, y0 - MARGIN_M, x0 + BLOCK_M + MARGIN_M, y0 + BLOCK_M + MARGIN_M)
    b, coff, xy = G["b"], G["coff"], G["xy"]
    idx = np.nonzero((b[:, 2] >= box[0]) & (b[:, 0] <= box[2]) & (b[:, 3] >= box[1]) & (b[:, 1] <= box[3]))[0]
    if len(idx) == 0:
        return [], [], 0
    n = coff[idx + 1] - coff[idx]
    pos = np.repeat(coff[idx] - (np.cumsum(n) - n), n) + np.arange(n.sum())
    geom = shapely.linestrings(xy[pos], indices=np.repeat(np.arange(len(idx)), n))
    faces, face_edges = noded_faces(geom, shapely.STRtree(geom))
    fb = shapely.bounds(faces)
    cx, cy = (fb[:, 0] + fb[:, 2]) / 2, (fb[:, 1] + fb[:, 3]) / 2
    keep = ((np.maximum(fb[:, 2] - fb[:, 0], fb[:, 3] - fb[:, 1]) > HALO_M)
            & (cx >= x0) & (cx < x0 + BLOCK_M) & (cy >= y0) & (cy < y0 + BLOCK_M))
    # only inside the selection box is every street known: a face that leaves the box is not kept (counted)
    inside = (fb[:, 0] > box[0]) & (fb[:, 1] > box[1]) & (fb[:, 2] < box[2]) & (fb[:, 3] < box[3])
    dropped = int((keep & ~inside).sum())
    keep = np.nonzero(keep & inside)[0]
    return list(shapely.to_wkb(faces[keep])), [idx[face_edges[i]] for i in keep], dropped


if __name__ == "__main__":
    t0 = time.perf_counter()
    G["coff"] = np.load(os.path.join(graph, "coff.npy"))
    G["xy"] = np.load(os.path.join(graph, "xy.npy"))
    start = G["coff"][:-1]
    G["b"] = np.column_stack([np.minimum.reduceat(G["xy"][:, 0], start), np.minimum.reduceat(G["xy"][:, 1], start),
                              np.maximum.reduceat(G["xy"][:, 0], start), np.maximum.reduceat(G["xy"][:, 1], start)])
    lo = np.floor(G["b"][:, :2].min(axis=0) / BLOCK_M).astype(int)
    hi = np.floor(G["b"][:, 2:].max(axis=0) / BLOCK_M).astype(int)
    keys = [(x, y) for x in range(lo[0], hi[0] + 1) for y in range(lo[1], hi[1] + 1)]
    with mp.get_context("fork").Pool(workers) as pool:
        parts = pool.map(block, keys, chunksize=1)
    wkb = [w for p in parts for w in p[0]]
    edges = [e for p in parts for e in p[1]]
    pq.write_table(pa.table({"wkb": pa.array(wkb, pa.binary()), "edges": pa.array(edges, pa.list_(pa.int64()))}),
                   os.path.join(graph, "faces.parquet"), compression="zstd")
    meta = {"faces": len(wkb), "face_edges": int(sum(len(e) for e in edges)), "halo_m": HALO_M, "block_m": BLOCK_M,
            "margin_m": MARGIN_M, "blocks": len(keys), "faces_too_wide": sum(p[2] for p in parts),
            "seconds": round(time.perf_counter() - t0, 1)}
    json.dump(meta, open(os.path.join(graph, "faces_meta.json"), "w"), indent=1)
    print(json.dumps(meta))
