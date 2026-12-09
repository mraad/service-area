"""Read StreetMap Premium streets around a point from the grid files of prep/12_grid_smp.py.

A solve must never stop at a cell, county or state border. `near` returns every street whose bounding
box touches a square window around the point, from every cell the window touches, each street once.
With km >= fastest speed x cutoff, nothing outside the window can be reached, so a solve on these
streets equals a solve on the whole network.
"""
import math
import os

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRID = os.path.join(ROOT, "work", "SMP", "grid")
KM_PER_DEG_LAT = 110.574
# Centres of 20 large cities, then 10 cities at a state border (start points with dense streets).
CITIES = [(-74.006, 40.7128), (-118.2437, 34.0522), (-87.6298, 41.8781), (-95.3698, 29.7604), (-112.074, 33.4484),
          (-75.1652, 39.9526), (-98.4936, 29.4241), (-117.1611, 32.7157), (-96.797, 32.7767), (-121.8863, 37.3382),
          (-97.7431, 30.2672), (-81.6557, 30.3322), (-82.9988, 39.9612), (-86.1581, 39.7684), (-80.8431, 35.2271),
          (-122.4194, 37.7749), (-122.3321, 47.6062), (-104.9903, 39.7392), (-77.0369, 38.9072), (-71.0589, 42.3601),
          (-94.5786, 39.0997), (-84.512, 39.1031), (-90.049, 35.1495), (-94.0477, 33.4418), (-122.6765, 45.5152),
          (-90.1994, 38.627), (-85.7585, 38.2527), (-95.9345, 41.2565), (-85.3097, 35.0456), (-96.7898, 46.8772)]


def window(lon, lat, km):
    """Square of half-width km around the point, in degrees (longitude widened for the latitude)."""
    dy = km / KM_PER_DEG_LAT
    dx = km / (111.320 * math.cos(math.radians(min(89.0, abs(lat) + dy))))
    return lon - dx, lat - dy, lon + dx, lat + dy


def groups(points):
    """Start points in half-degree groups: {key: [point, ...]}. One graph serves one group."""
    out = {}
    for p in points:
        out.setdefault(f"{math.floor(p['lon'] * 2)}_{math.floor(p['lat'] * 2)}", []).append(p)
    return out


def around(points, km, columns=None):
    """Every street within km of any of the points: one window around the group, widened by its size."""
    lon0 = sum(p["lon"] for p in points) / len(points)
    lat0 = sum(p["lat"] for p in points) / len(points)
    kx = 111.320 * math.cos(math.radians(lat0))
    size = max(max(abs(p["lon"] - lon0) * kx, abs(p["lat"] - lat0) * KM_PER_DEG_LAT) for p in points)
    t = near(lon0, lat0, km + size, columns)
    assert t is not None, f"no streets near {lon0}, {lat0}"
    return t


def near(lon, lat, km, columns=None, grid=None):
    grid = grid or GRID  # read at call time, so a test can point GRID at its own files
    x0, y0, x1, y1 = window(lon, lat, km)
    tables = []
    for cx in range(math.floor(x0), math.floor(x1) + 1):
        for cy in range(math.floor(y0), math.floor(y1) + 1):
            path = os.path.join(grid, f"cell_{cx}_{cy}.parquet")
            if not os.path.exists(path):
                continue
            t = pq.read_table(path)
            keep = pc.and_(pc.and_(pc.less_equal(t["xmin"], x1), pc.greater_equal(t["xmax"], x0)),
                           pc.and_(pc.less_equal(t["ymin"], y1), pc.greater_equal(t["ymax"], y0)))
            # a street that touches several of the cells read here is kept from one of them: the first
            # cell of the loop that its box touches
            fx = pc.max_element_wise(pc.floor(t["xmin"]), math.floor(x0))
            fy = pc.max_element_wise(pc.floor(t["ymin"]), math.floor(y0))
            first = pc.and_(pc.equal(fx, cx), pc.equal(fy, cy))
            tables.append(t.filter(pc.and_(keep, first)))
    t = pa.concat_tables(tables) if tables else None
    return t if t is None or columns is None else t.select(columns)
