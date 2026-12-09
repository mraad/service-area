# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Goal and priority

Network service areas (drive-time zones, breaks 1 / 5 / 10 min) on a street network, computed three ways. Priority order: **fidelity with ArcGIS Network Analyst first, speed second.** `README.md` is the full reference (rules, measured results, procedures in section 11); `tasks/todo.md` holds findings and status, `tasks/lessons.md` holds corrections.

Scope: Adams County, Ohio is the gate county (source layers `Adams_Streets` and `Adams_Crashes` in `OhioTGN.gdb`). Franklin County is the dense-network check: a pilot of 20 crashes is compared, the run of 2,000 crashes (`Franklin_s2000`) is not compared yet. Use the named source dataset, not a derived copy.

## Three machines

Nothing but the Node tests and static file edits runs on the Mac. Code is edited here and copied to the remotes (`scp`/`rsync`); the remotes are not git clones.

| Where | Path | Runs |
| --- | --- | --- |
| Mac (this repo) | this checkout | editing, Node tests (`tests/*.mjs`), browser |
| `gpu-x86` (Linux, 2× RTX, CUDA 13) | `~/service-area`, venv `.venv` | `cuda/`, `parity/`, `client/`, `docs/`, Python tests |
| `gpu-arm` (Linux aarch64, NVIDIA GB10, CUDA 13.0) | `~/service-area`, venv `.venv` (uv, same pins as gpu-x86) | alternative to gpu-x86 for `cuda/`, `parity/`, Python tests, server (`client/` not run yet); outputs equal gpu-x86 bit for bit (`results/gpu-arm.md`) |
| `arcgis-win` (Windows, ArcGIS Pro 3.7, NA licence) | `%USERPROFILE%\service-area` | `prep/` (ArcPy) with `"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"` |

`data/`, `web/data/` and `work/` are git-ignored, except `work/Adams` and `work/Adams_s100` (prepared streets, crashes, the 100-crash sample and its ArcGIS outputs), which are tracked so batch and the parity gate run without an ArcGIS licence; `work/Adams_s100/cuda_*` stays ignored. `web/data/` is built on gpu-x86 and copied to the Mac for the Node tests. The dated experiments in README sections 18–19 name other hosts: `gc5` (GPU) and `mraadmlwin` / `Pro37` (Windows). Stop the gpu-x86 tmux session and the tunnel when a task ends.

## Commands

```bash
# gpu-x86: Python tests (all / one by name filter)
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s tests -k test_name -v

# gpu-x86: CUDA batch + parity gate against ArcGIS output (--locations esri | own)
.venv/bin/python cuda/batch.py Adams_s100 --locations esri
.venv/bin/python parity/compare.py Adams_s100 --locations esri   # report: results/parity_adams_s100_esri.md

# gpu-x86: client data (web/data/adams.bin, adams.json, fixture.json); then copy web/data/ to the Mac
.venv/bin/python client/build_client_data.py Adams

# Mac: Node tests, one file each, no runner. Fixture-free: test_app.mjs, test_greedy.mjs.
# The rest need web/data/; test_client_geom.mjs (part 2) and test_planner.mjs also need `npm ci` (geos-wasm).
node tests/test_client.mjs         # browser engine vs CUDA fixture
node tests/test_client_arcpy.mjs   # client lines vs ArcPy lines
node tests/test_client_geom.mjs    # GEOS polygons vs Builder.polygon
node tests/test_planner.mjs

# live server (binds 127.0.0.1:8765 on gpu-x86) + tunnel
ssh gpu-x86 "cd ~/service-area && tmux new -d -s sa \"ARCGIS_PORTAL_URL=$ARCGIS_PORTAL_URL ARCGIS_CLIENT_ID=$ARCGIS_CLIENT_ID .venv/bin/python cuda/server.py Adams\""
ssh -N -L 8765:localhost:8765 gpu-x86        # then http://localhost:8765/ and /client/check.html
ssh gpu-x86 'tmux kill-session -t sa'

# arcgis-win: prep\01_prepare.py Adams, prep\02_build_nd.py Adams, prep\03_solve_arcpy.py Adams --sample 100 --seed 7
```

`ARCGIS_PORTAL_URL` and `ARCGIS_CLIENT_ID` come from the environment of the Mac at run time: the local shell expands them into the `ssh` command, so set them on the Mac, not on the remote (dark basemap after OAuth sign-in; OSM is the fallback). Never write their values into files.

## Architecture

Pipeline: `prep/` (ArcPy) → Parquet in `work/<County>[_s<N>]` → `cuda/` → `parity/` and `web/`.

- **`prep/`** makes the street network both engines share: filter by MTFCC, planarize, `Integrate` at the network XY tolerance, drop duplicate streets, `Minutes` from the speed table in `speeds.py` (single source of the cost model). `03_solve_arcpy.py` solves with the Network Analyst *layer* API (the `arcpy.nax` API fails: no travel modes) and writes the reference lines, polygons and facility locations. All geometry is EPSG:3735 (US survey feet).
- **`cuda/engine.py`** `Graph`: directed CSR graph with one cost per direction (`wf`, `wb`; `inf` = not allowed). `Graph(edges_parquet)` is the Ohio form (nodes joined on exact coordinates, `wf = wb`); `Graph.from_arrays` takes node ids and per-direction costs (one-way streets). CuPy `RawKernel` shortest paths (one thread block per crash, fp64, cutoff pruning), `locate()` snapping, `reached()` → per-edge reached intervals `[0,a1]`, `[b0,1]`, own-edge `[s0,s1]`, merged by `intervals()`.
- **`cuda/polygons.py`** `Builder`: the one polygon builder. `classify()` splits reached edges into full edges, partial pieces, node disks and filled faces; `polygon()` unions flat-cap buffers of them, then keeps only the ground whose nearest street piece is reached (Voronoi cells of 50 ft pieces, `TERR_FT`; a piece reached in part counts as reached). `POS_EPS` and `MIN_HOLE_FT2` exist to remove slivers and zero-area holes; do not loosen them.
- **`cuda/batch.py`** (offline, all crashes) and **`cuda/server.py`** (FastAPI `/sa`, `/config`, `/crashes`, static `web/`) both use `Graph` + `Builder`.
- **`parity/compare.py`** is the gate. Lines are the exact check against native Network Analyst (cost ≤ 1e-6 min, interval ≤ 1e-6). Polygons are compared with the *same* `Builder` on both sides (IoU ≥ 0.99, Hausdorff ≤ 50 ft); native Esri polygons are reported as reference only, because Esri's polygon generalization is not reproducible. One known residual class, Esri "unsplit break crossing" lines, is labelled but still fails the gate — it is not a tolerance problem, do not widen tolerances to hide it.
- **Browser engine** (`web/client/`), an alternative to the server, not a replacement: `client/build_client_data.py` bakes the graph, snap geometry and a static mesh (offset by the trim distance in EPSG:3735, then projected to Web Mercator). `sa.js` (`ServiceArea`, no SDK imports, also runs in Node) does snapping and a Float64 Dijkstra and reproduces `Builder.classify` as flags. `layer.js` is a `BaseLayerViewGL2D` WebGL2 layer: a mask pass where rasterization is the union and the fragment shader applies the cutoff per pixel, a depth-tested pass that keeps only pixels whose nearest street piece is reached, then a composite pass; it produces a picture, not geometry. `geom.js` builds the real polygon with GEOS-wasm (same rules, Voronoi cells from `cellXY`). `web/app.js` switches Server | Client | Both and warns when `edgesSha256` in `web/data/adams.json` differs from the server's `/config`.
- **WebGPU pages**: `gpu.js` ports the CUDA kernel to WGSL in fp32 (no f64 in WGSL), used by `web/live.html` (click/hover service area, GEOS polygon) and the station planner (`planner.js`, `web/planner.html`: greedy placement of k stations). In the planner fp32 is only for ranking: reported coverage is recomputed in Float64 with `ServiceArea.solve`. The live page draws its polygon from the fp32 distances when WebGPU works and does not recompute it; `web/client/bench_gpu.html` is the fp32 against Float64 check.

- **National StreetMap Premium path** (lower 48, runs on `gc5`; status in `tasks/todo.md`): `prep/10_export_smp.py` (GDAL, on the Mac) → `prep/14_graph_smp.py` (graph arrays in one conformal projection) → `prep/15_faces_smp.py` (blocks wider than a tile margin). `cuda/national.py` keeps the whole graph on one GPU: `Graph.reach_sparse` solves one start point with work that follows the reached area; polygons come from the same `Builder` per 5 km tile, made on first use and cached. A tile first answers with `Builder.polygon`; `Builder.fast_tables` then runs in the background and the tile switches to `Builder.polygon_fast` (the same set: a cell that lies inside parts known to be reached is taken whole, and buffers are unioned only near the other cells). `polygon` is the reference; `parity/compare_tiles.py` checks `polygon_fast` against it. Adams does not use `polygon_fast`. SMP streets cross with no node at bridges, so tiles use `Builder(node=True)` (`noded_faces`); Adams does not. `cuda/server_smp.py` + `web/national.html` are the live page. Gates: `cuda/batch_national.py` + `parity/reference_nx.py` + `parity/compare_ref.py` (exact, lines), `parity/compare_tiles.py` (tiled against untiled polygons), `parity/latency_smp.py`. There is no Network Analyst reference for SMP.

Coupling to respect:
- A rule change in `Builder.classify` / `polygon` must be mirrored in `sa.js` `flags()`, `geom.js` `polygon()` and the shaders in `layer.js`; `tests/test_client.mjs` and `web/client/check.html` (pixel comparison with `/sa`) catch drift.
- After any change to `edges.parquet` or the mesh rules, rebuild the client data and recopy `web/data/`.
- Changing prep changes the network for all engines: re-run prep, the ArcGIS solve, batch and compare.
