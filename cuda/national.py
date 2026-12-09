"""Service areas on the national StreetMap Premium graph (arrays of prep/14_graph_smp.py).

The graph of the whole country stays on the GPU: `Graph.reach_sparse` solves one start point with work that
follows the reached area. The polygon is made by the shared `Builder`, tile by tile: a tile is a square of the
national projection, its Builder is made the first time a solve reaches it and is kept (least recently used
tiles are dropped). A tile holds every street within HALO_M of its square, so the rules of the Builder see the
same streets as an untiled build wherever the result is kept (the square itself).
A network face (block) wider than HALO_M can cross a tile border, and then no tile finds it. Those faces are
found once for the whole country (prep/15_faces_smp.py) and are filled here, per solve, by the Builder rule.
`untiled` is the reference for the tiled polygon (parity/compare_tiles.py).
"""
import json
import os
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor

import numpy as np
import pyarrow.parquet as pq
import shapely
from pyproj import Proj, Transformer

from engine import Graph, intervals
from polygons import MIN_HOLE_FT2, POS_EPS, TERR_FT, Builder, _drop_micro_holes

TILE_M = 5000.0   # tile side, projected metres
HALO_M = 1000.0   # streets this far outside the square are in the tile
REACH_M = 250.0   # a reached street changes the polygon at most this far away (trim 100 m, with margin)
MAX_SNAP_M = 5000.0  # as ArcGIS: a point farther from every street is not located
FT = 0.3048006096012192  # the Builder constants are US survey feet
CACHE_STREETS = 3_000_000  # tiles are dropped when the kept tiles hold more streets than this


class Tile:
    """Builder for the streets within `halo` of a rectangle of the national projection."""

    def __init__(self, nat, x0, y0, x1, y1, halo=HALO_M):
        g = nat.g
        self.rect = (x0, y0, x1, y1)
        self.idx = np.sort(g.tree.query(shapely.box(x0 - halo, y0 - halo, x1 + halo, y1 + halo), predicate="intersects"))
        self.builder = None
        if len(self.idx) == 0:
            return
        # Local true feet: the projection is conformal, so one scale factor (at the centre) makes distances true.
        lon, lat = nat.to_ll.transform((x0 + x1) / 2, (y0 + y1) / 2)
        self.o = np.array([x0, y0])
        self.s = 1.0 / (nat.proj.get_factors(lon, lat).meridional_scale * FT)
        local = shapely.transform(g.geom[self.idx], lambda c: (c - self.o) * self.s)
        b = self.builder = Builder(Graph.from_arrays(self.idx, g.eu[self.idx], g.ev[self.idx], g.wf[self.idx], g.wb[self.idx], local), node=True, piece_n=nat.piece_n[self.idx])
        # Only inside the selection box is every street known. A face that leaves the box is never filled by the
        # tile (-1 is no street): such a face is wider than the halo, so National.big_faces fills it.
        box = shapely.box(*((np.array([x0 - halo, y0 - halo, x1 + halo, y1 + halo]) - np.tile(self.o, 2)) * self.s))
        for i in np.nonzero(~shapely.contains(box, b.faces))[0]:
            b.face_edges[i] = np.array([-1])

    def fast(self):
        """Make the tables of Builder.polygon_fast; polygon() then uses it."""
        if self.builder is not None:
            x0, y0, x1, y1 = self.rect
            self.builder.fast_tables(shapely.box(0.0, 0.0, (x1 - x0) * self.s, (y1 - y0) * self.s))

    def polygon(self, edges, ivs, pool=None, full=None):
        """Polygon of the reached records inside the rectangle, national projection. edges: sorted national indices.
        full: which of edges are fully reached (National.full); needed after fast()."""
        if self.builder is None:
            return shapely.Polygon()
        k = np.searchsorted(edges, self.idx)
        here = np.nonzero((k < len(edges)) & (edges[np.minimum(k, len(edges) - 1)] == self.idx))[0]  # tile streets that are reached
        if len(here) == 0:
            return shapely.Polygon()
        if self.builder.solid is None:
            p = self.builder.polygon(here, [ivs[i] for i in k[here]], pool=pool)
        else:
            fl = full[k[here]]
            p = self.builder.polygon_fast(here[fl], here[~fl], [ivs[i] for i in k[here][~fl]], pool=pool)
        p = shapely.transform(p, lambda c: c / self.s + self.o)
        return shapely.clip_by_rect(p, *self.rect)  # exact rectangle sides: neighbour tiles meet with no gap


class National:
    def __init__(self, d, tables="background"):
        """tables: when a tile makes the tables of Builder.polygon_fast. "background": after its first answer (made
        with Builder.polygon), so the first visit does not wait for them. "now": with the tile. "never": the checks."""
        assert tables in ("background", "now", "never")
        self.tables = tables
        self.bg = ThreadPoolExecutor(4) if tables == "background" else None
        t0 = time.perf_counter()
        self.meta = json.load(open(os.path.join(d, "meta.json")))
        a = {k: np.load(os.path.join(d, k + ".npy")) for k in ("eid", "u", "v", "wf", "wb", "k", "coff", "xy")}
        geom = shapely.linestrings(a["xy"], indices=np.repeat(np.arange(len(a["eid"])), np.diff(a["coff"])))
        self.g = Graph.from_arrays(a["eid"], a["u"], a["v"], a["wf"], a["wb"], geom)
        # One cut of each street into pieces for the whole country (true length): every tile makes the same cells.
        self.k = a["k"]
        self.piece_n = np.maximum(1, np.ceil(shapely.length(geom) / a["k"] / FT / TERR_FT)).astype(np.int64)
        # Faces wider than HALO_M: polygons, and the (street, face) pairs sorted by street.
        fm = json.load(open(os.path.join(d, "faces_meta.json")))
        assert fm["halo_m"] == HALO_M, "prep/15_faces_smp.py was run with a different HALO_M"
        t = pq.read_table(os.path.join(d, "faces.parquet"))
        self.faces = shapely.from_wkb(t["wkb"].to_numpy(zero_copy_only=False))
        fe = t["edges"].combine_chunks()
        flat = fe.values.to_numpy()
        self.face_n = np.diff(fe.offsets.to_numpy())
        order = np.argsort(flat, kind="stable")
        self.fe_edge, self.fe_face = flat[order], np.repeat(np.arange(len(self.faces)), self.face_n)[order]
        self.proj = Proj(self.meta["projection"])
        self.to_xy = Transformer.from_crs(4326, self.meta["projection"], always_xy=True)
        self.to_ll = Transformer.from_crs(self.meta["projection"], 4326, always_xy=True)
        self.tiles, self.kept, self.lock = OrderedDict(), 0, threading.Lock()
        self.lock_gpu = threading.Lock()  # reach_sparse keeps one cost array: one solve at a time
        self.g.reach_sparse(0, 0.5, [1.0])  # upload the graph, compile and warm the kernel
        self.load_s = time.perf_counter() - t0

    def locate(self, lon, lat):
        """Nearest street: (edge index, position along it, snap distance in metres)."""
        x, y = self.to_xy.transform(lon, lat)
        p = shapely.points(x, y)
        e = int(self.g.tree.nearest(p))
        line = self.g.geom[e]
        k = self.proj.get_factors(lon, lat).meridional_scale
        return e, float(shapely.line_locate_point(line, p, normalized=True)), float(shapely.distance(line, p)) / k

    def reach(self, edge, frac, minutes):
        """Reached streets of one break: (sorted edge indices, merged intervals per edge)."""
        r = self.g.reach_sparse(edge, frac, [minutes])
        return r["edge"], [intervals(*v) for v in zip(r["a1"], r["b0"], r["s0"], r["s1"])]

    def tile(self, key):
        """(tile, made now). A tile is made once: a second solve that needs it meanwhile waits for the first."""
        with self.lock:
            f = self.tiles.get(key)
            cold = f is None
            if cold:
                f = self.tiles[key] = Future()
            else:
                self.tiles.move_to_end(key)
        if not cold:
            return f.result(), False
        ix, iy = key
        try:
            t = Tile(self, ix * TILE_M, iy * TILE_M, (ix + 1) * TILE_M, (iy + 1) * TILE_M)
            if self.tables == "now":
                t.fast()
        except BaseException as err:
            with self.lock:
                self.tiles.pop(key, None)
            f.set_exception(err)
            raise
        f.set_result(t)
        if self.bg is not None:  # an error here would be lost: the tile would stay slow with no sign of it
            self.bg.submit(t.fast).add_done_callback(lambda job: job.exception() and print(
                f"fast tables of tile {key} failed: {job.exception()!r}", file=sys.stderr, flush=True))
        with self.lock:
            self.kept += len(t.idx)
            # drop the least recently used finished tiles; a tile still being made is never the one dropped
            for old in [k for k, v in self.tiles.items() if v.done() and k != key]:
                if self.kept <= CACHE_STREETS:
                    break
                self.kept -= len(self.tiles.pop(old).result().idx)
        return t, True

    def keys(self, edges):
        """Tiles whose square a reached street can change."""
        b = shapely.bounds(self.g.geom[edges])
        lo = np.floor((b[:, :2] - REACH_M) / TILE_M).astype(np.int64)
        hi = np.floor((b[:, 2:] + REACH_M) / TILE_M).astype(np.int64)
        out = set()
        for x0, y0, x1, y1 in np.unique(np.hstack([lo, hi]), axis=0).tolist():
            out.update((x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1))
        return sorted(out)

    @staticmethod
    def full(ivs):
        """Which streets are fully reached, as Builder.classify decides it (one of the intervals is the whole street)."""
        return np.array([any(lo <= POS_EPS and hi >= 1.0 - POS_EPS for lo, hi in iv) for iv in ivs], bool)

    def big_faces(self, edges, full):
        """Faces wider than HALO_M whose streets (boundary and inside) are all fully reached. full: full(ivs)."""
        full = edges[full]
        lo, hi = np.searchsorted(self.fe_edge, full, "left"), np.searchsorted(self.fe_edge, full, "right")
        n = hi - lo
        face, count = np.unique(self.fe_face[np.repeat(lo - (np.cumsum(n) - n), n) + np.arange(n.sum())], return_counts=True)
        return self.faces[face[count == self.face_n[face]]]

    def polygon(self, edges, ivs, pool=None, union_pool=None):
        """Polygon in the national projection, and {tiles, cold, fast, build_ms}; fast: tiles that have their fast tables.

        pool runs the tiles; union_pool (a different pool: a tile waits for it) runs the union inside a tile.
        """
        t0 = time.perf_counter()
        keys = self.keys(edges)
        got = list(pool.map(self.tile, keys)) if pool else [self.tile(k) for k in keys]
        t1 = time.perf_counter()
        full = self.full(ivs)
        fast = sum(t.builder is None or t.builder.solid is not None for t, _ in got)
        run = lambda t: t[0].polygon(edges, ivs, union_pool, full)  # noqa: E731
        parts = list(pool.map(run, got)) if pool else [run(t) for t in got]
        geom = _drop_micro_holes(shapely.union_all([p for p in parts if not p.is_empty] + list(self.big_faces(edges, full))), MIN_HOLE_FT2 * FT * FT)
        return geom, {"tiles": len(keys), "cold": sum(c for _, c in got), "fast": fast, "build_ms": (t1 - t0) * 1000}

    def untiled(self, edges, ivs):
        """The same rules with one Builder for the whole reached area: the reference for the tiled polygon."""
        x0, y0, x1, y1 = shapely.total_bounds(self.g.geom[edges])
        return Tile(self, x0 - REACH_M, y0 - REACH_M, x1 + REACH_M, y1 + REACH_M).polygon(edges, ivs)

    def ll(self, geom):
        """To WGS84 with Esri ring order (exterior clockwise, holes counter-clockwise)."""
        geom = shapely.transform(geom, lambda c: np.column_stack(self.to_ll.transform(c[:, 0], c[:, 1])))
        return shapely.orient_polygons(geom, exterior_cw=True)
