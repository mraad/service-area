"""Shared service-area polygon builder (used for both the CUDA and the ArcGIS reached lines).

Rule, calibrated against ArcGIS NA "High" polygons (results/parity_*.md reports the residual):
- each reached line piece is buffered by the trim distance with FLAT caps (Esri cuts flat at cutoff tips);
- a round disk of the trim radius is added at reached nodes whose incident edges are all fully
  reached (junction interiors), and at reached dead ends;
- a network face (block) is filled when every edge on its boundary and inside it is fully reached;
- the union of the above is cut to the ground whose nearest street is reached there. A buffer along a
  freeway otherwise covers the unreached streets beside it; ArcGIS does not include that ground;
- the result is the polygon.
"""
import numpy as np
import shapely
from shapely.ops import substring

TRIM_FT = 100.0 / 0.3048006096012192  # 100 m in US survey feet (EPSG:3735)
POS_EPS = 1e-9  # positions this close are equal: float noise must not create slivers or flip "full edge"
TERR_FT = 50.0  # streets are cut into pieces of at most this length for the nearest-street cells
MIN_HOLE_FT2 = 1e-6  # union leaves zero-area holes (~1e-20 ft2) where flat caps nearly touch; real holes are >10 ft2


def noded_faces(geom, tree):
    """Faces of streets that can cross with no node (bridges): (faces, streets of each face).

    polygonize needs lines that meet only at their ends; with crossings its faces change with the set of
    lines it is given. The lines are split at every crossing first, so a face depends only on the streets
    near it. The streets of a face are the streets with a piece on its boundary or inside it.
    """
    pieces = shapely.get_parts(shapely.node(shapely.multilinestrings(geom)))
    _, first = np.unique(shapely.to_wkb(shapely.normalize(pieces)), return_index=True)  # equal lines give equal pieces
    pieces = pieces[np.sort(first)]
    faces = shapely.get_parts(shapely.polygonize(pieces))
    mid = shapely.line_interpolate_point(pieces, 0.5, normalized=True)
    pi, si = tree.query(mid, predicate="dwithin", distance=1e-6)  # the street(s) each piece is a part of
    order = np.argsort(pi, kind="stable")
    si, ptr = si[order], np.concatenate([[0], np.cumsum(np.bincount(pi, minlength=len(pieces)))])
    fi, pj = shapely.STRtree(pieces).query(faces, predicate="covers")
    n = ptr[pj + 1] - ptr[pj]
    pair = np.unique(np.column_stack([np.repeat(fi, n), si[np.repeat(ptr[pj] - (np.cumsum(n) - n), n) + np.arange(n.sum())]]), axis=0)
    cut = np.searchsorted(pair[:, 0], np.arange(len(faces) + 1))
    return faces, [pair[cut[i]:cut[i + 1], 1] for i in range(len(faces))]


class Builder:
    def __init__(self, graph, trim_ft=TRIM_FT, node=False, piece_n=None):
        """node: the streets can cross with no node (StreetMap Premium); faces are then made by noded_faces.
        piece_n: pieces per street for the nearest-street cells, when the caller must fix them (tiles of one
        network must cut a street the same way); default: from the length."""
        self.g, self.trim = graph, trim_ft
        g = graph
        if node:
            self.faces, self.face_edges = noded_faces(g.geom, g.tree)
        else:
            _, first = np.unique(shapely.to_wkb(shapely.normalize(g.geom)), return_index=True)
            self.faces = shapely.get_parts(shapely.polygonize(g.geom[np.sort(first)]))
            # A freeway or ramp crossing a street with no node (an overpass) can make polygonize return a
            # self-intersecting ring; union_all then fails. Only those faces are repaired: valid faces stay as they are.
            bad = ~shapely.is_valid(self.faces)
            self.faces[bad] = shapely.make_valid(self.faces[bad])
            self.face_edges = [
                np.union1d(g.tree.query(shapely.buffer(f.boundary, 0.05), predicate="contains"),
                           g.tree.query(shapely.buffer(f, -0.05), predicate="intersects"))
                for f in self.faces]
        self.faces_of_edge = [[] for _ in range(len(g.w))]
        for i, fe in enumerate(self.face_edges):
            for e in fe:
                self.faces_of_edge[e].append(i)
        self.deg = np.bincount(np.concatenate([g.eu, g.ev]), minlength=g.N)
        self.inc = [[] for _ in range(g.N)]
        for e, (u, v) in enumerate(zip(g.eu, g.ev)):
            self.inc[u].append(e)
            self.inc[v].append(e)
        xy = np.empty((g.N, 2))
        xy[g.eu] = shapely.get_coordinates(shapely.get_point(g.geom, 0))
        xy[g.ev] = shapely.get_coordinates(shapely.get_point(g.geom, -1))
        self.node_xy = xy
        # Buffers of whole edges and node disks never change: made once, not per polygon.
        self.edge_buf = shapely.buffer(g.geom, trim_ft, cap_style="flat")
        self.disk_buf = shapely.buffer(shapely.points(xy), trim_ft)
        # Territory: the ground nearer to one street piece than to any other piece. Edge e has piece_n[e]
        # equal pieces; piece k is cells[piece_cell[piece_off[e] + k]], the Voronoi cell of its midpoint.
        # shortcut: cells are point-Voronoi cells of piece midpoints, so a border between two streets is off by
        # up to TERR_FT / 2; use a segment Voronoi if borders must be exact.
        self.piece_n = np.maximum(1, np.ceil(shapely.length(g.geom) / TERR_FT)).astype(np.int64) if piece_n is None else piece_n
        self.piece_off = np.concatenate([[0], np.cumsum(self.piece_n)])
        e = np.repeat(np.arange(len(g.w)), self.piece_n)
        k = np.arange(self.piece_off[-1]) - self.piece_off[e]
        mid = shapely.get_coordinates(shapely.line_interpolate_point(g.geom[e], (k + 0.5) / self.piece_n[e], normalized=True))
        # 0.001 ft: unrounded midpoints gave one Voronoi cell with a float-noise spike (Franklin), which breaks the coverage
        mid, self.piece_cell = np.unique(np.round(mid, 3), axis=0, return_inverse=True)  # pieces at one point share a cell
        self.cell_xy = mid  # the browser (web/client/geom.js) makes the same cells from these points
        self.piece_cell = self.piece_cell.ravel()
        box = shapely.buffer(shapely.box(*mid.min(axis=0), *mid.max(axis=0)), 4 * trim_ft)
        self.cells = shapely.get_parts(shapely.voronoi_polygons(shapely.multipoints(mid), extend_to=box, ordered=True))
        self.piece_edge = e
        self.solid = None  # set by fast_tables

    def fast_tables(self, clip=None):
        """Make the tables of polygon_fast(). clip: polygon_fast() is wanted inside this rectangle only.
        Can run while other threads call polygon(): polygon_fast() is used only after self.solid is set, last."""
        g, piece_edge = self.g, self.piece_edge
        # (face, street) pairs. A face with a street -1 (see national.Tile) has fewer pairs than face_n: never filled.
        self.face_n = np.array([len(fe) for fe in self.face_edges], np.int64)
        self.fe_face = np.repeat(np.arange(len(self.faces)), self.face_n)
        self.fe_edge = np.concatenate(self.face_edges).astype(np.int64) if len(self.faces) else np.zeros(0, np.int64)
        self.fe_face, self.fe_edge = self.fe_face[self.fe_edge >= 0], self.fe_edge[self.fe_edge >= 0]
        self.edge_nf = np.array([len(x) for x in self.faces_of_edge], np.int64)
        # clip: parts and cells that cannot touch the rectangle are left out
        self.clip = clip
        if clip is not None:
            self.edge_in, self.node_in = shapely.intersects(self.edge_buf, clip), shapely.intersects(self.disk_buf, clip)
            self.face_in, self.cell_in = shapely.intersects(self.faces, clip), shapely.intersects(self.cells, clip)
        # solid piece: its cell is inside parts that are in the polygon for certain, so the whole cell is in the
        # polygon and no union is needed to know it. For a fully reached street:
        # 1: the cell is inside the flat buffer of the street;
        # 2: inside the round buffer (flat buffer + disks of the two end nodes) and the flat buffers of the streets
        #    at those nodes. Needs both disks; a disk is there only when every street at its node is fully reached;
        # 3: as 2 with the faces at the street (a cell that goes far into a block). Needs those faces filled too.
        # What is left of each cell after the parts are taken away one by one; nothing left = solid.
        def pad(lists):  # ragged lists -> array, -1 = none
            out = np.full((len(lists), max(map(len, lists), default=0)), -1, np.int64)
            for i, x in enumerate(lists):
                out[i, :len(x)] = x
            return out

        def take(rem, idx, table, geoms):
            for col in table.T:
                sel = np.nonzero((col[idx] >= 0) & ~shapely.is_empty(rem))[0]
                rem[sel] = shapely.difference(rem[sel], geoms[col[idx[sel]]])
            return rem

        code = np.zeros(len(piece_edge), np.int8)
        cell = self.cells[self.piece_cell]
        code[shapely.contains(self.edge_buf[piece_edge], cell)] = 1
        left = np.nonzero(code == 0)[0]
        pe = piece_edge[left]
        rem = shapely.difference(cell[left], self.edge_buf[pe])
        rem = shapely.difference(rem, self.disk_buf[g.eu[pe]])
        rem = shapely.difference(rem, self.disk_buf[g.ev[pe]])
        around = pad([sorted({y for v in (g.eu[x], g.ev[x]) for y in self.inc[v]} - {x}) for x in range(len(g.w))])
        rem = take(rem, pe, around, self.edge_buf)
        code[left[shapely.is_empty(rem)]] = 2
        rem = take(rem, pe, pad(self.faces_of_edge), self.faces)
        code[left[shapely.is_empty(rem) & (code[left] == 0)]] = 3
        self.solid = code

    def classify(self, edges, ivs):
        """Parts of one polygon: (full edge set, reached pieces, disk nodes, filled face indices).

        A reached piece is (edge, line); line is None when the piece is the full edge.
        edges: edge indices; ivs: merged [[lo, hi], ...] per edge (normalized positions).
        The WebGL client (web/client/sa.js) applies the same rules; tests/test_client.mjs compares.
        """
        g = self.g
        full, segs, nodes = set(), [], set()
        for e, iv in zip(edges, ivs):
            geom = g.geom[e]
            for lo, hi in iv:
                if hi - lo <= POS_EPS:
                    continue
                if lo <= POS_EPS and hi >= 1.0 - POS_EPS:
                    full.add(int(e))
                    segs.append((int(e), None))
                else:
                    segs.append((int(e), substring(geom, lo, hi, normalized=True)))
                if lo <= POS_EPS:
                    nodes.add(int(g.eu[e]))
                if hi >= 1.0 - POS_EPS:
                    nodes.add(int(g.ev[e]))
        disk = [n for n in nodes if self.deg[n] == 1 or all(e in full for e in self.inc[n])]
        cand = {i for e in full for i in self.faces_of_edge[e]}  # only blocks touching a full edge
        faces = [i for i in sorted(cand) if all(int(e) in full for e in self.face_edges[i])]
        return full, segs, disk, faces

    def polygon(self, edges, ivs, pool=None):
        """pool: optional ThreadPoolExecutor. The union then runs in parallel on spatial groups of the parts.
        The result is the same set; vertices differ from the serial union by float noise (< 1e-4 ft measured).
        """
        full, segs, disk, faces = self.classify(edges, ivs)
        if not segs:
            return shapely.Polygon()
        parts = [self.edge_buf[e] if s is None else shapely.buffer(s, self.trim, cap_style="flat") for e, s in segs]
        parts += list(self.disk_buf[disk]) if disk else []
        parts += [self.faces[i] for i in faces]
        parts = _union_groups(parts, pool)
        # Keep only the ground whose nearest street piece is reached.
        # shortcut: a piece that is reached in part counts as reached, so up to TERR_FT of ground past a break
        # position stays where another reached street covers it. Cutting the cell there made thin slits that
        # moved with float noise in the positions; cut only with a rule that is stable against that noise.
        cells = set()
        for e, iv in zip(edges, ivs):
            n, off = self.piece_n[e], self.piece_off[e]
            for lo, hi in iv:
                if hi - lo > POS_EPS:
                    cells.update(self.piece_cell[off + int(lo * n):off + min(n, int(np.ceil(hi * n)))].tolist())
        territory = shapely.coverage_union_all(self.cells[sorted(cells)])
        return _drop_micro_holes(shapely.intersection(shapely.union_all(parts), territory))


    def polygon_fast(self, full_edges, part_edges, part_ivs, pool=None):
        """The set of polygon(), after fast_tables(): full_edges are the fully reached streets, part_edges and
        part_ivs the other reached streets with their merged intervals.

        Two things make it fast. The rules of classify() are applied with array operations, not street by street.
        And the buffers are unioned only where they are needed: a solid cell (see fast_tables) is in the polygon
        as a whole, so the buffers, disks and faces are added only near the other reached cells. In a dense city
        most cells are solid, and the union covers the edge of the area only.
        polygon() is the reference: parity/compare_tiles.py compares the two.
        """
        g = self.g
        is_full = np.zeros(len(g.w), bool)
        is_full[full_edges] = True
        touched = np.zeros(g.N, bool)  # nodes that a reached interval touches
        touched[g.eu[full_edges]] = touched[g.ev[full_edges]] = True
        reached, solid = np.zeros(len(self.cells), bool), np.zeros(len(self.cells), bool)
        segs = []
        for e, iv in zip(part_edges, part_ivs):
            n, off = self.piece_n[e], self.piece_off[e]
            for lo, hi in iv:
                if hi - lo <= POS_EPS:
                    continue
                segs.append((int(e), substring(g.geom[e], lo, hi, normalized=True)))
                touched[g.eu[e]] |= lo <= POS_EPS
                touched[g.ev[e]] |= hi >= 1.0 - POS_EPS
                reached[self.piece_cell[off + int(lo * n):off + min(n, int(np.ceil(hi * n)))]] = True
        if not segs and not len(full_edges):
            return shapely.Polygon()
        # disk: a touched node that is a dead end, or whose streets are all fully reached
        disk = touched & ((self.deg == 1) | (np.bincount(np.concatenate([g.eu[full_edges], g.ev[full_edges]]), minlength=g.N) == self.deg))
        filled = (self.face_n > 0) & (np.bincount(self.fe_face[is_full[self.fe_edge]], minlength=len(self.faces)) == self.face_n)
        # cells of the fully reached streets, and which of them are solid
        p = np.nonzero(is_full[self.piece_edge])[0]
        pe, code = self.piece_edge[p], self.solid[p]
        both = disk[g.eu[pe]] & disk[g.ev[pe]]
        faces_ok = (np.bincount(self.fe_edge[filled[self.fe_face]], minlength=len(g.w)) == self.edge_nf)[pe]
        whole = (code == 1) | (both & ((code == 2) | ((code == 3) & faces_ok)))
        reached[self.piece_cell[p]] = True
        solid[self.piece_cell[p[whole]]] = True
        if self.clip is not None:
            reached &= self.cell_in
        solid &= reached
        if not reached.any():
            return shapely.Polygon()
        territory = shapely.coverage_union_all(self.cells[reached])
        rest = reached & ~solid
        if not rest.any():
            return _drop_micro_holes(territory)
        near = np.zeros(len(g.w), bool)  # streets whose buffer can touch a cell that is not solid (by boxes: a few more)
        box = shapely.bounds(self.cells[rest]) + np.array([-1, -1, 1, 1]) * self.trim
        near[g.tree.query(shapely.box(*box.T))[1]] = True
        node_near = np.zeros(g.N, bool)
        node_near[g.eu[near]] = node_near[g.ev[near]] = True
        face_near = np.zeros(len(self.faces), bool)
        face_near[self.fe_face[near[self.fe_edge]]] = True
        use, disk, filled = near, disk & node_near, filled & face_near
        if self.clip is not None:
            use, disk, filled = use & self.edge_in, disk & self.node_in, filled & self.face_in
        parts = list(self.edge_buf[is_full & use]) + [shapely.buffer(s, self.trim, cap_style="flat") for e, s in segs if use[e]]
        parts += list(self.disk_buf[disk]) + list(self.faces[filled])
        parts = _union_groups(parts, pool)
        if solid.any():
            parts.append(shapely.coverage_union_all(self.cells[solid]))
        return _drop_micro_holes(shapely.intersection(shapely.union_all(parts), territory))


def _union_groups(parts, pool):
    """With a pool and enough parts: the parts unioned in spatial groups on the pool. Else the parts as they are."""
    if pool is None or len(parts) < 64:  # small unions are faster serial
        return parts
    parts = np.array(parts, dtype=object)
    c = shapely.get_coordinates(shapely.centroid(parts)).sum(axis=1)  # neighbours stay together
    return list(pool.map(shapely.union_all, np.array_split(parts[np.argsort(c, kind="stable")], pool._max_workers)))


def _drop_micro_holes(geom, min_area=MIN_HOLE_FT2):
    polys = []
    for p in shapely.get_parts(geom):
        if p.geom_type != "Polygon" or p.is_empty:  # an intersection can leave points or lines where parts only touch
            continue
        holes = [r for r in p.interiors if shapely.area(shapely.Polygon(r)) >= min_area]
        polys.append(shapely.Polygon(p.exterior, holes))
    return polys[0] if len(polys) == 1 else shapely.MultiPolygon(polys) if polys else shapely.Polygon()
