# Parity — StreetMap Premium lines: CUDA against the NetworkX reference

- NetworkX reference: km=27.000, breaks=[1.0, 5.0, 10.0], groups=238, wall_s=17.827
- CUDA: engine=Graph.reach_sparse on the national graph, streets=50757140, nodes=40550122, points=330, rows=5277188, solve_s=2.182, solve_ms_per_point=6.612

## Lines (exact gate)

- Group files: 238 in the reference (its summary: 238); missing in CUDA: 0; only in CUDA: 0
- Start points compared: 330 (reference summary: 330); rows compared: 5277188
- Rows in one output only: **0**
- Largest difference: a1 0.000e+00, b0 0.000e+00, c0 0.000e+00, c1 0.000e+00, s0 0.000e+00, s1 0.000e+00
- Values over 1e-06: **0** (a1 0, b0 0, c0 0, c1 0, s0 0, s1 0)
- Start points with any difference: **0**
- Gate: **PASS**

