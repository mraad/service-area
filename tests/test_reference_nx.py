"""parity/reference_nx.py on a three-node network with a one-way street (needs networkx; skipped without it)."""
import os
import sys
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "parity"))
try:
    import networkx  # noqa: F401
    import reference_nx
    import smp
except ImportError:
    reference_nx = None

# nodes 1 - 2 - 3 on one line. Street 10: 1 <-> 2, 2 min each way. Street 20: 2 -> 3 only, 4 min.
STREETS = {"OBJECTID": [10, 20], "FromNodeID": [1, 2], "ToNodeID": [2, 3], "FT_Minutes": [2.0, 4.0], "TF_Minutes": [2.0, 4.0],
           "F_AUTOMOBILES": ["N", "N"], "T_AUTOMOBILES": ["N", "Y"], "ORDER1_ABBR": ["OH", "KY"],
           "xmin": [0.10, 0.11], "ymin": [0.10, 0.10], "xmax": [0.11, 0.12], "ymax": [0.10, 0.10]}


@unittest.skipIf(reference_nx is None, "networkx is not installed")
class Reference(unittest.TestCase):
    def solve(self, oid, frac):
        with tempfile.TemporaryDirectory() as d:
            pq.write_table(pa.table(STREETS), os.path.join(d, "cell_0_0.parquet"))
            smp.GRID, reference_nx.out_dir = d, d
            info = reference_nx.group(("t", [{"id": 0, "kind": "t", "lon": 0.11, "lat": 0.10, "OBJECTID": oid, "frac": frac}]))[0]
            rows = pq.read_table(os.path.join(d, "group_t.parquet")).to_pylist()
        return info, {(r["brk"], r["OBJECTID"]): r for r in rows}

    def test_two_way_start_reaches_the_one_way_street(self):
        info, r = self.solve(10, 0.5)  # 1 min to node 1 and to node 2
        self.assertEqual((r[(1.0, 10)]["s0"], r[(1.0, 10)]["s1"]), (0.0, 1.0))
        self.assertNotIn((1.0, 20), r)                    # node 2 costs exactly 1 min: nothing of street 20 at 1 min
        self.assertAlmostEqual(r[(5.0, 20)]["a1"], 1.0)   # 1 + 4 min = 5 min: all of it
        self.assertEqual(r[(5.0, 20)]["b0"], 2.0)         # never entered from node 3
        self.assertEqual(info["states_reached"], "KY OH")  # the area crosses the state line

    def test_one_way_start_does_not_go_back(self):
        info, r = self.solve(20, 0.5)  # only towards node 3
        self.assertEqual((r[(1.0, 20)]["s0"], r[(1.0, 20)]["s1"]), (0.5, 0.75))
        self.assertEqual((r[(10.0, 20)]["s0"], r[(10.0, 20)]["s1"]), (0.5, 1.0))
        self.assertNotIn((10.0, 10), r)                   # street 10 is behind the start, against the one-way
        self.assertEqual(info["nodes_reached"], 1)

    def test_start_at_the_from_node_of_a_one_way_street(self):
        info, r = self.solve(20, 0.0)  # the start stands on node 2: street 10 leaves it against its direction
        self.assertEqual(r[(1.0, 10)]["b0"], 0.5)         # 1 min of 2 min from node 2 towards node 1
        self.assertEqual(r[(5.0, 10)]["b0"], 0.0)
        self.assertEqual(info["nodes_reached"], 3)


if __name__ == "__main__":
    unittest.main()
