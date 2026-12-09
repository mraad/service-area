"""CUDA service-area engine: CSR graph, batched bounded SSSP (one block per facility), reached intervals.

Graph and costs come from edges.parquet (the same noded Streets the ArcGIS ND is built on), or from
arrays with node ids and one cost per direction (Graph.from_arrays).
Costs are fp64 so cumulative minutes match Network Analyst to ~1e-12.
"""
import functools
import cupy as cp
import numpy as np
import pyarrow.parquet as pq
import shapely

MAX_SNAP_FT = 5000 / 0.3048006096012192  # ArcGIS search tolerance (5000 m); farther points are unlocated

_SRC = r"""
extern "C" __global__
void sssp(const int* __restrict__ rowptr, const int* __restrict__ col, const double* __restrict__ w,
          int N, const int* __restrict__ seed_u, const int* __restrict__ seed_v,
          const double* __restrict__ seed_cu, const double* __restrict__ seed_cv, double cutoff,
          double* dist, int* qa, int* qb, int* inq)
{
    // Worklist Bellman-Ford for facility blockIdx.x. Exact shortest paths for nodes <= cutoff.
    const size_t off = (size_t)blockIdx.x * N;
    volatile double* d = dist + off;
    int* cur = qa + off; int* nxt = qb + off; int* in = inq + off;
    __shared__ int ncur, nnext;
    for (int i = threadIdx.x; i < N; i += blockDim.x) { d[i] = __longlong_as_double(0x7ff0000000000000LL); in[i] = 0; }
    __syncthreads();
    if (threadIdx.x == 0) {
        int u = seed_u[blockIdx.x], v = seed_v[blockIdx.x];
        double cu = seed_cu[blockIdx.x], cv = seed_cv[blockIdx.x];
        ncur = 0;
        if (cu <= cutoff) { d[u] = cu; cur[ncur++] = u; }
        if (cv <= cutoff) { if (v == u) { if (cv < d[u]) d[u] = cv; if (ncur == 0) cur[ncur++] = u; }
                            else { d[v] = cv; cur[ncur++] = v; } }
        nnext = 0;
    }
    __syncthreads();
    while (ncur > 0) {
        for (int k = threadIdx.x; k < ncur; k += blockDim.x) {
            int i = cur[k];
            double di = d[i];
            for (int a = rowptr[i]; a < rowptr[i + 1]; ++a) {
                double nd = di + w[a];
                if (nd > cutoff) continue;
                int j = col[a];
                unsigned long long* p = (unsigned long long*)(dist + off + j);
                unsigned long long nb = (unsigned long long)__double_as_longlong(nd);
                // non-negative doubles order like their bit patterns
                if (atomicMin(p, nb) > nb) {
                    if (atomicExch(in + j, 1) == 0) nxt[atomicAdd(&nnext, 1)] = j;
                }
            }
        }
        __syncthreads();
        for (int k = threadIdx.x; k < nnext; k += blockDim.x) in[nxt[k]] = 0;
        __syncthreads();
        if (threadIdx.x == 0) { ncur = nnext; nnext = 0; }
        int* t = cur; cur = nxt; nxt = t;
        __syncthreads();
    }
}
"""
_kernel = cp.RawKernel(_SRC, "sssp")

# The same worklist for one start point on a network of any size. dist (all inf) and in (all 0) are kept
# between solves; the kernel lists every node it gives a cost (touched), so the caller reads and resets
# only those nodes. The work of a solve follows the reached area, not N.
_SRC_SPARSE = r"""
extern "C" __global__
void sssp_sparse(const int* __restrict__ rowptr, const int* __restrict__ col, const double* __restrict__ w,
                 int u, int v, double cu, double cv, double cutoff,
                 double* dist, int* in, int* cur, int* nxt, int* touched, int cap, int* stat)
{
    const unsigned long long INF = 0x7ff0000000000000ULL;
    volatile double* d = dist;
    __shared__ int ncur, nnext;
    if (threadIdx.x == 0) {
        ncur = 0; int nt = 0;
        if (cu <= cutoff) { d[u] = cu; cur[ncur++] = u; touched[nt++] = u; }
        if (cv <= cutoff) { if (v == u) { if (cv < d[u]) d[u] = cv; if (ncur == 0) { cur[ncur++] = u; touched[nt++] = u; } }
                            else { d[v] = cv; cur[ncur++] = v; touched[nt++] = v; } }
        nnext = 0; stat[0] = nt; stat[1] = 0;
    }
    __syncthreads();
    while (ncur > 0) {
        for (int k = threadIdx.x; k < ncur; k += blockDim.x) {
            int i = cur[k];
            double di = d[i];
            for (int a = rowptr[i]; a < rowptr[i + 1]; ++a) {
                double nd = di + w[a];
                if (nd > cutoff) continue;
                int j = col[a];
                unsigned long long* p = (unsigned long long*)(dist + j);
                unsigned long long nb = (unsigned long long)__double_as_longlong(nd);
                unsigned long long old = atomicMin(p, nb);
                if (old > nb) {
                    if (old == INF) { int t = atomicAdd(stat, 1); if (t < cap) touched[t] = j; else stat[1] = 1; }
                    if (atomicExch(in + j, 1) == 0) { int q = atomicAdd(&nnext, 1); if (q < cap) nxt[q] = j; else stat[1] = 1; }
                }
            }
        }
        __syncthreads();
        if (threadIdx.x == 0 && nnext > cap) nnext = cap;  // overflow: stat[1] is set, the caller raises
        __syncthreads();
        for (int k = threadIdx.x; k < nnext; k += blockDim.x) in[nxt[k]] = 0;
        __syncthreads();
        if (threadIdx.x == 0) { ncur = nnext; nnext = 0; }
        int* t = cur; cur = nxt; nxt = t;
        __syncthreads();
    }
}
"""
_kernel_sparse = cp.RawKernel(_SRC_SPARSE, "sssp_sparse")
SPARSE_CAP = 1 << 22  # most nodes one solve may reach (4 M; a 10-minute area in the densest city is far below)


class Graph:
    """Street graph. Edge e runs from node eu[e] to node ev[e] (its digitized direction).

    wf[e] is the cost of travel eu -> ev, wb[e] of travel ev -> eu; inf where that travel is not allowed.
    w is wf (the two are equal for a network with one cost per street).
    """

    def __init__(self, edges_parquet):
        t = pq.read_table(edges_parquet)
        w = t["Minutes"].to_numpy().astype(np.float64)
        geom = shapely.from_wkb(np.array(t["wkb"].to_pylist(), dtype=object))
        geom = shapely.force_2d(shapely.line_merge(geom))
        a = shapely.get_coordinates(shapely.get_point(geom, 0))
        b = shapely.get_coordinates(shapely.get_point(geom, -1))
        # prep/01 runs Integrate at the ND XY tolerance, so connected ends are bit-identical.
        _, node = np.unique(np.vstack([a, b]), axis=0, return_inverse=True)
        node = node.ravel()
        self._build(t["EID"].to_numpy(), node[:len(w)], node[len(w):], w, w, geom)

    @classmethod
    def from_arrays(cls, eid, node_u, node_v, wf, wb, geom=None):
        """Graph from node ids and one cost per direction. Without geom: no snapping and no polygons."""
        g = cls.__new__(cls)
        g.node_id, node = np.unique(np.concatenate([node_u, node_v]), return_inverse=True)
        g._build(eid, node[:len(node_u)], node[len(node_u):], wf, wb, geom)
        return g

    def _build(self, eid, eu, ev, wf, wb, geom):
        self.eid = np.asarray(eid).astype(np.int64)
        self.wf, self.wb = np.asarray(wf, np.float64), np.asarray(wb, np.float64)
        self.w = self.wf
        self.geom = geom
        self._sp = None  # arrays of reach_sparse, made on first use
        self.eu, self.ev = eu.astype(np.int32), ev.astype(np.int32)
        self.N = int(max(eu.max(), ev.max())) + 1
        fwd, back = np.isfinite(self.wf), np.isfinite(self.wb)  # only allowed travel becomes an arc
        src = np.concatenate([self.eu[fwd], self.ev[back]])
        dst = np.concatenate([self.ev[fwd], self.eu[back]])
        wt = np.concatenate([self.wf[fwd], self.wb[back]])
        order = np.argsort(src, kind="stable")
        self.rowptr = np.concatenate([[0], np.cumsum(np.bincount(src, minlength=self.N))]).astype(np.int32)
        self.col = dst[order].astype(np.int32)
        self.warc = wt[order]
        self.tree = shapely.STRtree(geom) if geom is not None else None
        self._dev = None  # device arrays, uploaded on first GPU use (CPU-only workers never touch CUDA)

    @functools.cached_property
    def eid_to_idx(self):
        return {int(e): i for i, e in enumerate(self.eid)}

    def dev(self):
        if self._dev is None:
            self._dev = tuple(cp.asarray(x) for x in (self.rowptr, self.col, self.warc, self.eu, self.ev, self.wf, self.wb))
        return self._dev

    def locate(self, x, y):
        """Nearest edge, normalized position along it (Esri PosAlong), and snap distance (ft).

        Callers drop points with snap distance > MAX_SNAP_FT, as ArcGIS leaves them unlocated.
        """
        pts = shapely.points(np.asarray(x, float), np.asarray(y, float))
        idx = self.tree.nearest(pts)
        frac = shapely.line_locate_point(self.geom[idx], pts, normalized=True)
        snap = shapely.distance(self.geom[idx], pts)
        return np.asarray(idx, np.int64), np.asarray(frac, np.float64), np.asarray(snap, np.float64)

    def sssp(self, edge_idx, frac, cutoff, threads=256):
        """Node costs (F x N, device fp64, inf beyond cutoff) from facilities at (edge, frac)."""
        F = len(edge_idx)
        edge_idx = np.asarray(edge_idx)
        frac = np.asarray(frac, np.float64)
        su = cp.asarray(self.eu[edge_idx])
        sv = cp.asarray(self.ev[edge_idx])
        wf, wb = self.wf[edge_idx], self.wb[edge_idx]
        # To the start node against the edge direction, to the end node along it; inf (no seed) where that
        # travel is not allowed. A facility at frac 0 or 1 stands on the node: it costs 0 in every case.
        cu = cp.asarray(np.where(np.isfinite(wb), frac * np.where(np.isfinite(wb), wb, 0.0), np.where(frac == 0.0, 0.0, np.inf)))
        cv = cp.asarray(np.where(np.isfinite(wf), (1.0 - frac) * np.where(np.isfinite(wf), wf, 0.0), np.where(frac == 1.0, 0.0, np.inf)))
        dist = cp.empty((F, self.N), cp.float64)
        qa = cp.empty((F, self.N), cp.int32)
        qb = cp.empty((F, self.N), cp.int32)
        inq = cp.empty((F, self.N), cp.int32)
        d_rowptr, d_col, d_w = self.dev()[:3]
        _kernel((F,), (threads,), (d_rowptr, d_col, d_w, np.int32(self.N),
                                    su, sv, cu, cv, np.float64(cutoff), dist, qa, qb, inq))
        return dist

    def reached(self, dist, edge_idx, frac, breaks):
        """Reached edge intervals per facility and break.

        Returns dict of host arrays: fac, brk, edge, a1, b0, c0, c1, s0, s1 where
        [0,a1] is reached from the edge's start node (cost c0 there; a1 = -1 if not reached),
        [b0,1] from its end node (cost c1; b0 = 2 if not reached), and on the facility's own edge
        [s0,s1] from the facility itself (s0 > s1 if not the own edge).
        Positions are normalized along the digitized direction.
        [0,a1] is travel along the edge (cost wf), [b0,1] against it (cost wb); a direction that is not
        allowed (inf) gives no interval, and the own interval does not grow on that side.
        """
        cutoff = max(breaks)
        _, _, _, d_eu, d_ev, d_wf, d_wb = self.dev()
        cu = dist[:, d_eu]  # F x E
        cv = dist[:, d_ev]
        hit = (cu < cutoff) | (cv < cutoff)
        own_f = cp.arange(len(edge_idx))
        own_e = cp.asarray(np.asarray(edge_idx))
        hit[own_f, own_e] = True
        f_idx, e_idx = cp.nonzero(hit)
        fr = cp.asarray(np.asarray(frac, np.float64))[f_idx]
        return self._records(f_idx, e_idx, cu[f_idx, e_idx], cv[f_idx, e_idx], fr, e_idx == own_e[f_idx], breaks)

    def _records(self, f_idx, e_idx, c0, c1, fr, own, breaks):
        """The reached records of `reached` from the node costs c0, c1 at the two ends of edges e_idx."""
        out = {k: [] for k in ("fac", "brk", "edge", "a1", "b0", "c0", "c1", "s0", "s1")}
        d_wf, d_wb = self.dev()[5:7]
        wf, wb = d_wf[e_idx], d_wb[e_idx]
        for B in breaks:
            a1 = cp.clip((B - c0) / wf, 0.0, 1.0)
            b0 = cp.clip(1.0 - (B - c1) / wb, 0.0, 1.0)
            a1 = cp.where(cp.isfinite(c0) & (c0 < B) & cp.isfinite(wf), a1, -1.0)  # -1: start side not reached
            b0 = cp.where(cp.isfinite(c1) & (c1 < B) & cp.isfinite(wb), b0, 2.0)   # 2: end side not reached
            s0 = cp.where(own, cp.clip(fr - B / wb, 0.0, 1.0), 2.0)  # own-edge interval [s0,s1]; B / inf = 0
            s1 = cp.where(own, cp.clip(fr + B / wf, 0.0, 1.0), -1.0)
            keep = (a1 >= 0) | (b0 <= 1) | (s0 <= s1)
            out["fac"].append(cp.asnumpy(f_idx[keep]))
            out["brk"].append(np.full(out["fac"][-1].size, B, np.float64))
            out["edge"].append(cp.asnumpy(e_idx[keep]))
            for k, v in (("a1", a1), ("b0", b0), ("c0", c0), ("c1", c1), ("s0", s0), ("s1", s1)):
                out[k].append(cp.asnumpy(v[keep]))
        return {k: np.concatenate(v) for k, v in out.items()}

    def reach_sparse(self, edge, frac, breaks, threads=256):
        """`reached(sssp(...))` for one start point, with work that follows the reached area and not N.

        Same records, same order. For a network too large for the N-sized arrays of `sssp`.
        """
        d_rowptr, d_col, d_w, d_eu, d_ev = self.dev()[:5]
        if self._sp is None:
            # streets at each node (both ends), as CSR: the edges a reached node can put in the result
            node = np.concatenate([self.eu, self.ev])
            order = np.argsort(node, kind="stable")
            ptr = np.concatenate([[0], np.cumsum(np.bincount(node, minlength=self.N))])
            self._sp = (cp.full(self.N, cp.inf), cp.zeros(self.N, cp.int32), cp.empty(SPARSE_CAP, cp.int32),
                        cp.empty(SPARSE_CAP, cp.int32), cp.empty(SPARSE_CAP, cp.int32), cp.zeros(2, cp.int32),
                        cp.asarray(ptr), cp.asarray((order % len(self.eu)).astype(np.int32)))
        dist, inq, qa, qb, touched, stat, inc_ptr, inc_edge = self._sp
        edge, frac, cutoff = int(edge), float(frac), float(max(breaks))
        wf, wb = self.wf[edge], self.wb[edge]
        # seeds as in `sssp`: inf (no seed) where that travel is not allowed; on a node the cost is 0
        cu = frac * wb if np.isfinite(wb) else (0.0 if frac == 0.0 else np.inf)
        cv = (1.0 - frac) * wf if np.isfinite(wf) else (0.0 if frac == 1.0 else np.inf)
        _kernel_sparse((1,), (threads,), (d_rowptr, d_col, d_w, np.int32(self.eu[edge]), np.int32(self.ev[edge]),
                                           np.float64(cu), np.float64(cv), np.float64(cutoff),
                                           dist, inq, qa, qb, touched, np.int32(SPARSE_CAP), stat))
        n, over = (int(x) for x in stat.get())
        if over:
            dist.fill(cp.inf)
            inq.fill(0)
            raise RuntimeError(f"a solve reached more than {SPARSE_CAP} nodes; raise SPARSE_CAP")
        nodes = touched[:n]
        try:
            start = inc_ptr[nodes]
            cum = cp.cumsum(inc_ptr[nodes + 1] - start)
            pos = cp.arange(int(cum[-1])) if n else cp.arange(0)
            k = cp.searchsorted(cum, pos, side="right")
            e_idx = cp.unique(cp.concatenate([inc_edge[start[k] + pos - (cum[k] - (inc_ptr[nodes + 1] - start)[k])],
                                              cp.asarray([edge], cp.int32)])).astype(cp.int64)
            c0, c1 = dist[d_eu[e_idx]], dist[d_ev[e_idx]]
        finally:
            dist[nodes] = cp.inf  # ready for the next solve, also when a step above fails (costs left here would be wrong answers)
        hit = (c0 < cutoff) | (c1 < cutoff) | (e_idx == edge)
        e_idx, c0, c1 = e_idx[hit], c0[hit], c1[hit]
        return self._records(cp.zeros(len(e_idx), cp.int64), e_idx, c0, c1, cp.full(len(e_idx), frac), e_idx == edge, breaks)


def intervals(a1, b0, s0, s1):
    """Merge one reached record (see Graph.reached) into disjoint [lo, hi] intervals along the edge."""
    iv = []
    if a1 >= 0:
        iv.append([0.0, float(a1)])
    if b0 <= 1:
        iv.append([float(b0), 1.0])
    if s0 <= s1:
        iv.append([float(s0), float(s1)])
    iv.sort()
    merged = []
    for lo, hi in iv:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return merged
