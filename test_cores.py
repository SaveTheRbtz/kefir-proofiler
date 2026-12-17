# SPDX-License-Identifier: Apache-2.0
from csv import DictReader
from io import StringIO
import unittest

from cores import core_usage


class CorePlacement(unittest.TestCase):
    def setUp(self):
        self.data = dict(duration=100, cores=[["P0", [0, 4]], ["P1", [3, 5]]],
                         cases=[["A"], ["B"]],
                         threads=[[0, 1, "Worker"], [1, 2, "Worker"], [1, 3, "Checker"]],
                         spans=[[10, 60, 0, 0, "run", 0], [0, 50, 1, 4, "run", 0],
                                [50, 100, 1, 3, "run", 0], [20, 40, 2, 5, "ready", 0]])

    def measure(self, export="A"):
        stream = StringIO()
        core_usage(self.data, export, stream)
        return list(DictReader(StringIO(stream.getvalue())))

    def test_worker_windows_split_other_exports_at_both_boundaries(self):
        rows = self.measure()
        self.assertEqual([r["phase"] for r in rows if r["core"] == "all"],
                         ["before", "workers", "after"])
        a, b, total = rows[3:6]
        self.assertEqual(a["shared_s"], "0.000040")
        self.assertEqual(a["solo_s"], "0.000010")
        self.assertEqual(a["cpu_s"], "0.000090")
        self.assertEqual(b["empty_s"], "0.000040")
        self.assertEqual(total["selected_cpu_s"], "0.000050")
        self.assertEqual(total["cpu_s"], "0.000100")
        self.assertEqual(total["spread_core_s"], "0.000040")
        self.assertEqual(total["window"], "#window=10,60")
        self.assertEqual(rows[-1]["cpu_s"], "0.000040")
        self.assertEqual(self.measure(None)[-1]["selected_cpu_s"], "0.000150")

    def test_one_free_core_can_take_only_one_extra_thread(self):
        self.data["cores"] = [[0, [0, 4, 5]], [1, [3]]]
        self.data["spans"] = [[0, 100, i, cpu, "run", 0] for i, cpu in enumerate((0, 4, 5))]
        row = self.measure()[-1]
        self.assertEqual(row["shared_s"], "0.000100")
        self.assertEqual(row["cpu_s"], "0.000300")
        self.assertEqual(row["spread_core_s"], "0.000100")

    def test_censored_ends_exclude_union_rounded_outward(self):
        self.data["exit_bounds"] = {"intervals": [
            dict(start_ns=9_001, end_ns=25_500), dict(start_ns=21_135, end_ns=31_002)]}
        rows = self.measure()
        self.assertEqual(rows[2]["excluded_s"], "0.000001")
        self.assertEqual(rows[5]["excluded_s"], "0.000022")
        self.assertEqual(rows[5]["selected_cpu_s"], "0.000028")
        self.assertEqual(rows[5]["spread_core_s"], "0.000018")
        self.assertEqual(rows[8]["excluded_s"], "0.000000")

    def test_handoffs_need_distinct_lanes_only_during_overlap(self):
        self.data["spans"] = [[0, 50, 0, 4, "run", 0], [50, 100, 1, 4, "run", 0]]
        self.assertEqual(self.measure(None)[-1]["spread_core_s"], "0.000000")
        self.data["spans"][1][0] = 49
        with self.assertRaisesRegex(ValueError, "overlapping runs"):
            self.measure()

    def test_unknown_or_duplicated_cpu(self):
        self.data["cores"][0][1] = [0]
        with self.assertRaisesRegex(ValueError, "invalid logical CPU"):
            self.measure()
        self.data["cores"][0][1] = [3]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.measure()
