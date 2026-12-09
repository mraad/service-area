"""Builder.polygon rules on small synthetic networks: nearest-street cut, plain buffer, block fill."""
import os
import sys
import tempfile
import unittest

import numpy as np
import shapely

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cuda"))
import engine  # noqa: E402
from polygons import TERR_FT, TRIM_FT, Builder, noded_faces  # noqa: E402
from test_engine import write  # noqa: E402


def builder(lines):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "edges.parquet")
        write(lines, np.ones(len(lines)), path)
        return Builder(engine.Graph(path))


def edge(b, a, c):
    """Index of the edge from point a to point c."""
    return next(i for i, g in enumerate(b.g.geom) if g.equals(shapely.LineString([a, c])))


class PolygonRules(unittest.TestCase):
    def test_unreached_parallel_street_cuts_the_buffer(self):
        # two streets 150 ft apart, joined far to the right; only the lower one is reached
        b = builder([shapely.LineString([(0, 0), (2000, 0)]), shapely.LineString([(0, 150), (2000, 150)]),
                     shapely.LineString([(2000, 0), (2000, 150)])])
        p = b.polygon([edge(b, (0, 0), (2000, 0))], [[[0.0, 0.5]]])
        ys = shapely.get_coordinates(p)[:, 1]
        self.assertAlmostEqual(ys.max(), 75.0, delta=1.0)     # stops at the midline, not at the trim distance
        self.assertAlmostEqual(ys.min(), -TRIM_FT, delta=1e-6)  # the free side keeps the full trim distance
        self.assertTrue(p.is_valid)

    def test_street_alone_is_the_plain_buffer(self):
        line = shapely.LineString([(0, 0), (2000, 0)])
        b = builder([line])
        p = b.polygon([0], [[[0.2, 0.6]]])
        want = shapely.buffer(shapely.LineString([(400, 0), (1200, 0)]), TRIM_FT, cap_style="flat")
        self.assertLess(shapely.symmetric_difference(p, want).area, 1e-6 * want.area)

    def test_reached_block_is_filled(self):
        s = 1000.0  # block larger than twice the trim distance: its middle is beyond every buffer
        ring = [(0, 0), (s, 0), (s, s), (0, s), (0, 0)]
        b = builder([shapely.LineString([ring[i], ring[i + 1]]) for i in range(4)])
        p = b.polygon([0, 1, 2, 3], [[[0.0, 1.0]]] * 4)
        self.assertTrue(p.contains(shapely.Point(s / 2, s / 2)))
        self.assertEqual(len(p.interiors), 0)

    def test_pieces_are_at_most_terr_ft(self):
        b = builder([shapely.LineString([(0, 0), (2000, 0)])])
        self.assertEqual(b.piece_n[0], int(np.ceil(2000 / TERR_FT)))

    def test_polygon_fast_is_the_same_set(self):
        """A 4 x 4 grid of 600 ft blocks, reached in part: polygon_fast (with and without a clip) = polygon."""
        n, s = 5, 600.0
        lines = [shapely.LineString([(i * s, j * s), ((i + 1) * s, j * s)]) for i in range(n - 1) for j in range(n)]
        lines += [shapely.LineString([(i * s, j * s), (i * s, (j + 1) * s)]) for i in range(n) for j in range(n - 1)]
        b = builder(lines)
        mid = shapely.get_coordinates(shapely.centroid(b.g.geom)).sum(axis=1)
        full = np.nonzero(mid > 3.8 * s)[0]  # a corner of the grid, with the last street: some blocks are filled
        part = np.nonzero((mid <= 3.8 * s) & (mid > 2.8 * s))[0]
        filled = b.classify(full, [[[0.0, 1.0]]] * len(full))[3]
        self.assertGreater(len(filled), 1)
        b.face_edges[filled[0]] = np.array([-1])  # as national.Tile marks a block that must never be filled
        part_ivs = [[[[0.0, 0.4]], [[0.3, 1.0]]][i % 2] for i in range(len(part))]
        want = b.polygon(np.concatenate([full, part]), [[[0.0, 1.0]]] * len(full) + part_ivs)
        self.assertEqual(len(b.classify(full, [[[0.0, 1.0]]] * len(full))[3]), len(filled) - 1)
        for clip in (None, shapely.box(s / 2, s / 2, 3 * s, 3 * s)):
            b.fast_tables(clip)
            self.assertGreater((b.solid > 0).sum(), 0)
            got = b.polygon_fast(full, part, part_ivs)
            if clip is not None:
                got, ref = shapely.intersection(got, clip), shapely.intersection(want, clip)
            else:
                ref = want
            self.assertLess(shapely.symmetric_difference(got, ref).area, 1e-6)



class NodedFacesTest(unittest.TestCase):
    def test_bridge_crossing(self):
        """A street that crosses a block with no node (a bridge) splits it; both halves list the bridge street."""
        sq = [((0, 0), (100, 0)), ((100, 0), (100, 100)), ((100, 100), (0, 100)), ((0, 100), (0, 0))]
        bridge = ((50, -20), (50, 120))   # crosses the bottom and top sides, shares no end point with them
        outside = ((100, 0), (200, 0))    # touches the block at one node only
        geom = shapely.linestrings([list(s) for s in sq + [bridge, outside]])
        faces, streets = noded_faces(geom, shapely.STRtree(geom))
        self.assertEqual(len(faces), 2)
        self.assertEqual(sorted(round(f.area) for f in faces), [5000, 5000])
        left = int(np.argmin([f.centroid.x for f in faces]))
        self.assertEqual(sorted(streets[left].tolist()), [0, 2, 3, 4])       # bottom, top, left side, bridge
        self.assertEqual(sorted(streets[1 - left].tolist()), [0, 1, 2, 4])   # bottom, right side, top, bridge

if __name__ == "__main__":
    unittest.main()
