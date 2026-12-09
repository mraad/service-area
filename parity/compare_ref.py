"""Parity on the StreetMap Premium network: CUDA lines (cuda/batch_national.py) against the NetworkX reference.

usage: python parity/compare_ref.py [--ref work/SMP/ref_nx] [--cuda work/SMP/cuda]

Gate (exact): the two outputs hold the same (start point, break, street) rows, and a1, b0, c0, c1, s0, s1
are equal within 1e-6 (minutes for c0 and c1, edge fraction for the others; "none" markers and inf must
be equal). Writes results/parity_smp.md. Exit code 1 when the gate fails.
"""
import glob
import json
import os
import sys

import numpy as np
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOL = 1e-6
VALUES = ["a1", "b0", "c0", "c1", "s0", "s1"]


def load(path):
    t = pq.read_table(path)
    order = np.lexsort((t["OBJECTID"].to_numpy(), t["brk"].to_numpy(), t["id"].to_numpy()))
    return {c: t[c].to_numpy()[order] for c in t.column_names}


def main():
    a = sys.argv[1:]
    ref_dir = a[a.index("--ref") + 1] if "--ref" in a else os.path.join(ROOT, "work", "SMP", "ref_nx")
    cuda_dir = a[a.index("--cuda") + 1] if "--cuda" in a else os.path.join(ROOT, "work", "SMP", "cuda")
    names = sorted(os.path.basename(p) for p in glob.glob(os.path.join(ref_dir, "group_*.parquet")))
    missing = [n for n in names if not os.path.exists(os.path.join(cuda_dir, n))]
    extra = sorted(set(os.path.basename(p) for p in glob.glob(os.path.join(cuda_dir, "group_*.parquet"))) - set(names))
    rows = key_diff = 0
    worst = {c: 0.0 for c in VALUES}
    bad = {c: 0 for c in VALUES}
    points, bad_points, examples = set(), set(), []
    for n in names:
        if n in missing:
            continue
        r, c = load(os.path.join(ref_dir, n)), load(os.path.join(cuda_dir, n))
        points.update(np.unique(r["id"]).tolist())
        same_keys = len(r["id"]) == len(c["id"]) and all(np.array_equal(r[k], c[k]) for k in ("id", "brk", "OBJECTID"))
        if not same_keys:
            rk = set(zip(r["id"].tolist(), r["brk"].tolist(), r["OBJECTID"].tolist()))
            ck = set(zip(c["id"].tolist(), c["brk"].tolist(), c["OBJECTID"].tolist()))
            diff = rk ^ ck
            # the same keys but a different number of rows: one output repeats a row
            repeats = abs(len(r["id"]) - len(c["id"])) + abs((len(r["id"]) - len(rk)) - (len(c["id"]) - len(ck)))
            key_diff += len(diff) if diff else max(1, repeats)
            bad_points.update(k[0] for k in diff)
            examples += [f"row only in {'reference' if k in rk else 'CUDA'}: start {k[0]} break {k[1]:g} street {k[2]}" for k in sorted(diff)[:3]]
            if not diff:
                examples.append(f"{n}: repeated rows (reference {len(r['id'])} rows, {len(rk)} distinct; CUDA {len(c['id'])} rows, {len(ck)} distinct)")
            continue
        rows += len(r["id"])
        for col in VALUES:
            x, y = r[col], c[col]
            both_inf = np.isinf(x) & np.isinf(y)
            d = np.where(both_inf, 0.0, np.abs(np.where(both_inf, 0.0, x) - np.where(both_inf, 0.0, y)))
            d = np.nan_to_num(d, nan=np.inf)  # inf on one side only
            worst[col] = max(worst[col], float(d.max()) if len(d) else 0.0)
            over = d > TOL
            if over.any():
                bad[col] += int(over.sum())
                bad_points.update(r["id"][over].tolist())
                i = int(np.argmax(d))
                examples.append(f"{col}: start {r['id'][i]} break {r['brk'][i]:g} street {r['OBJECTID'][i]}: reference {x[i]!r} CUDA {y[i]!r}")
    # the reference's own summary says how many groups and start points it holds: all must be compared
    ref_summary = json.load(open(os.path.join(ref_dir, "summary.json")))
    want_groups, want_points = ref_summary["groups"], len(ref_summary["points"])
    complete = len(names) == want_groups and len(points) == want_points
    ok = complete and not missing and not extra and key_diff == 0 and not any(bad.values()) and rows > 0
    rpt = ["# Parity — StreetMap Premium lines: CUDA against the NetworkX reference", ""]
    for label, d in (("NetworkX reference", ref_dir), ("CUDA", cuda_dir)):
        path = os.path.join(d, "summary.json")
        if os.path.exists(path):
            s = json.load(open(path))
            rpt.append(f"- {label}: " + ", ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in s.items() if k != "points" or not isinstance(v, list)))
    rpt += ["", "## Lines (exact gate)", "",
            f"- Group files: {len(names)} in the reference (its summary: {want_groups}); missing in CUDA: {len(missing)}; only in CUDA: {len(extra)}",
            f"- Start points compared: {len(points)} (reference summary: {want_points}); rows compared: {rows}",
            f"- Rows in one output only: **{key_diff}**",
            "- Largest difference: " + ", ".join(f"{c} {worst[c]:.3e}" for c in VALUES),
            f"- Values over {TOL}: **{sum(bad.values())}** (" + ", ".join(f"{c} {bad[c]}" for c in VALUES) + ")",
            f"- Start points with any difference: **{len(bad_points)}**",
            f"- Gate: **{'PASS' if ok else 'FAIL'}**", ""]
    rpt += [f"  - {e}" for e in examples[:12]]
    out = os.path.join(ROOT, "results", "parity_smp.md")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        f.write("\n".join(rpt) + "\n")
    print("\n".join(rpt))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
