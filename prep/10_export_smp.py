"""Export the StreetMap Premium streets to Parquet with GDAL (no ArcPy, no Network Analyst).

usage: python prep/10_export_smp.py [--src C:\\data\\SMP_R4_Q3.gdb] [--out work\\SMP\\raw] [--rows 2000000] [--limit N]

Reads the Streets layer (read-only) as Arrow batches and writes work/SMP/raw/streets_<k>.parquet, --rows rows
per file, in source order. Files are a storage layout only: a solve must never stop at a file, state or
county border. Columns: the graph (node ids, minutes per direction, direction of travel), what a car may
use, the place names, and the geometry as WKB (WGS84). Writes manifest.json (rows and SHA-256 per file).
--limit N stops after N rows (a quick test).
"""
import hashlib
import json
import os
import sys
import time

import pyarrow as pa
import pyarrow.parquet as pq
from osgeo import ogr

ogr.UseExceptions()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
a = sys.argv[1:]
src = a[a.index("--src") + 1] if "--src" in a else r"C:\data\SMP_R4_Q3.gdb"
out = a[a.index("--out") + 1] if "--out" in a else os.path.join(ROOT, "work", "SMP", "raw")
rows_per_file = int(a[a.index("--rows") + 1]) if "--rows" in a else 2_000_000
limit = int(a[a.index("--limit") + 1]) if "--limit" in a else 0

KEEP = ["Link_ID", "FromNodeID", "ToNodeID", "FT_Minutes", "TF_Minutes", "Meters", "DirTravel", "FuncClass",
        "SpeedCat", "KPH", "Hierarchy", "F_ZLEV", "T_ZLEV", "FerryType", "Ramp", "Roundabout", "Paved",
        "PublicAccess", "RestrictCars", "F_AUTOMOBILES", "T_AUTOMOBILES", "F_THROUGH_TRAFFIC", "T_THROUGH_TRAFFIC",
        "LIMITED_ACCESS_ROAD", "ISOCountryCode", "ORDER1_ABBR", "ORDER8_NAME"]

ds = ogr.Open(src)  # read-only
layer = ds.GetLayerByName("Streets")
defn = layer.GetLayerDefn()
names = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
missing = [n for n in KEEP if n not in names]
assert not missing, f"fields not in the source: {missing}"
layer.SetIgnoredFields([n for n in names if n not in KEEP])
total = layer.GetFeatureCount()
assert rows_per_file > 0, "--rows must be positive"
os.makedirs(out, exist_ok=True)
for old in os.listdir(out):  # files of an earlier export must not mix with this one
    if old == "manifest.json" or (old.startswith("streets_") and old.endswith(".parquet")):
        os.remove(os.path.join(out, old))

t0 = time.perf_counter()
manifest = {"source": src, "source_rows": total, "rows_per_file": rows_per_file, "columns": None, "files": []}
writer, fh, k, in_file, done = None, None, 0, 0, 0


def close():
    global writer, fh, k, in_file
    if writer is not None:
        writer.close()
        fh.close()
        path = os.path.join(out, f"streets_{k:05d}.parquet")
        with open(path, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        manifest["files"].append({"file": os.path.basename(path), "rows": in_file, "sha256": digest})
        print(f"{os.path.basename(path)}: {in_file} rows, {done} of {total} done, {time.perf_counter() - t0:.0f} s", flush=True)
        writer, fh, k, in_file = None, None, k + 1, 0


stream = layer.GetArrowStreamAsPyArrow(["MAX_FEATURES_IN_BATCH=65536", "INCLUDE_FID=YES", "GEOMETRY_ENCODING=WKB"])
for batch in stream:
    t = pa.Table.from_batches([pa.RecordBatch.from_struct_array(batch)] if isinstance(batch, pa.StructArray) else [batch])
    if limit and done + t.num_rows > limit:
        t = t.slice(0, limit - done)
    while t.num_rows:
        if writer is None:
            # shortcut: a file object, not a path. Opening a path after GDAL's Arrow stream starts fails on macOS
            # ('file' scheme already registered): two Arrow builds in one process. Upgrade: one Arrow build (GDAL built against pyarrow).
            fh = open(os.path.join(out, f"streets_{k:05d}.parquet"), "wb")
            writer = pq.ParquetWriter(fh, t.schema, compression="zstd")
            manifest["columns"] = t.schema.names
        part = t.slice(0, rows_per_file - in_file)
        writer.write_table(part)
        in_file += part.num_rows
        done += part.num_rows
        t = t.slice(part.num_rows)
        if in_file == rows_per_file:
            close()
    if limit and done >= limit:
        break
close()
manifest["rows"] = done
manifest["seconds"] = round(time.perf_counter() - t0, 1)
assert limit or done == total, f"exported {done} rows, the source has {total}"
with open(os.path.join(out, "manifest.json"), "w") as f:
    json.dump(manifest, f, indent=1)
print(json.dumps({key: v for key, v in manifest.items() if key != "files"}))
