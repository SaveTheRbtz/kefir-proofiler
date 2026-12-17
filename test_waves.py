# SPDX-License-Identifier: Apache-2.0
from csv import DictReader
from io import StringIO
import unittest

from waves import waves


class WorkerWindows(unittest.TestCase):
    def setUp(self):
        self.data = dict(duration=100, cores=[[0, [0, 1]]], cases=[["A"], ["B"]],
                         threads=[[0, 1, "Checker"], [0, 3, "Worker"], [0, 4, "Worker"],
                                  [0, 5, "Worker"], [1, 6, "Worker"]],
                         spans=[[0, 10, 0, 0, "run", 0], [10, 20, 1, 0, "run", 0],
                                [20, 40, 1, 0, "sync", 0], [30, 35, 2, 0, "run", 0],
                                [40, 50, 1, 0, "run", 0], [60, 80, 3, 0, "run", 0],
                                [5, 70, 4, 1, "run", 0], [12, 90, 0, 0, "ready", 0]])

    def measure(self, name="A"):
        stream = StringIO()
        waves(self.data, name, stream)
        return list(DictReader(StringIO(stream.getvalue())))

    def test_shortfall_uses_all_threads_even_when_selection_is_one_export(self):
        rows = self.measure()
        self.assertEqual([row["phase"] for row in rows],
                         ["before", "workers", "between", "workers", "after"])
        self.assertEqual([row["workers"] for row in rows], ["0", "2", "0", "1", "0"])
        self.assertEqual(rows[1]["selected_cpu_s"], "0.000025")
        self.assertEqual(rows[2]["window"], "#window=50,60")
        self.assertEqual(rows[2]["other_cpu_s"], "0.000010")
        self.assertEqual(rows[2]["gap_min_s"], "0.000010")
        self.assertEqual(rows[2]["shortfall_max_s"], "0.000000")
        self.assertEqual(rows[-1]["shortfall_max_s"], "0.000030")
        self.assertEqual(len(self.measure(None)), 3)
        for r in rows:
            capacity = 2 * (float(r["end_s"]) - float(r["start_s"]))
            self.assertAlmostEqual(capacity, sum(float(r[k]) for k in
                                   ("selected_cpu_s", "other_cpu_s", "gap_max_s")))

    def test_missing_exit_only_covers_its_own_window(self):
        self.data["exit_bounds"] = {"intervals": [{"thread": 0, "start_ns": 93001, "end_ns": 96999}]}
        rows = self.measure()
        self.assertEqual(rows[-1]["shortfall_min_s"], "0.000026")
        self.assertEqual(rows[-1]["shortfall_max_s"], "0.000030")
        self.assertTrue(all(r["gap_min_s"] == r["gap_max_s"] for r in rows[:-1]))

    def test_no_worker_service(self):
        with self.assertRaisesRegex(ValueError, "no worker CPU time"):
            self.measure("unrecorded")

    def test_touching_lifetimes_and_no_empty_edges(self):
        self.data["spans"] = [[0, 30, 1, 0, "run", 0], [30, 100, 2, 0, "run", 0]]
        row, = self.measure()
        self.assertEqual(row["workers"], "2")
        self.assertEqual(row["gap_max_s"], "0.000100")
