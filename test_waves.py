# SPDX-License-Identifier: Apache-2.0
from csv import DictReader
from io import StringIO
import json
import unittest

from waves import balance, gaps, waves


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

    def test_gaps_rank_all_runnable_work_and_include_boundary_starts(self):
        self.data["cases"] = [["A", 1, 0], ["B", 2, 5], ["C, extra", 3, 60]]
        stream = StringIO()
        gaps(self.data, "A", stream)
        rows = list(DictReader(StringIO(stream.getvalue())))
        self.assertEqual([x["phase"] for x in rows], ["after", "before", "between"])
        ref = {r["phase"]: r for r in self.measure() if r["phase"] != "workers"}
        for r in rows:
            for field in ("window", "shortfall_min_s", "shortfall_max_s"):
                self.assertEqual(r[field], ref[r["phase"]][field])
        self.assertEqual(json.loads(rows[0]["active_exports"]), ["A"])
        self.assertEqual(rows[0]["ready_s"], "0.000010")
        self.assertEqual((rows[0]["later_starts"], rows[0]["next_export"]), ("0", ""))
        self.assertEqual(rows[1]["run_s"], "0.000015")
        self.assertEqual(set(json.loads(rows[2]["active_exports"])), {"A", "B"})
        self.assertEqual(rows[2]["ready_s"], "0.000010")
        self.assertEqual((rows[2]["later_starts"], rows[2]["next_export"]), ("1", "C, extra"))

    def test_gaps_bound_an_absent_thread_without_naming_it(self):
        self.data["cases"] = [["A", 1, 0], ["B", 2, 5]]
        self.data["spans"] = [s for s in self.data["spans"] if s[4] != "ready"]
        self.data["exit_bounds"] = {"intervals": [{"thread": 0, "start_ns": 93001, "end_ns": 96999}]}
        stream = StringIO()
        gaps(self.data, None, stream)
        tail = next(r for r in DictReader(StringIO(stream.getvalue())) if r["phase"] == "after")
        self.assertEqual(tail["window"], "#window=80,100")
        self.assertEqual((tail["shortfall_min_s"], tail["shortfall_max_s"]), ("0.000036", "0.000040"))
        self.assertEqual(tail["active_exports"], "[]")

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

    def balance(self, name=None):
        stream = StringIO()
        balance(self.data, name, stream)
        return list(DictReader(StringIO(stream.getvalue())))

    def test_balance_separates_exports_and_disjoint_groups(self):
        a, b, c = self.balance()
        self.assertEqual((a["export"], b["export"], c["export"]), ("A", "A", "B"))
        self.assertEqual((a["busiest_tid"], a["workers"], a["max_over_mean"]), ("3", "2", "1.6000"))
        self.assertEqual(a["worker_cpu_s"], "0.000025")
        self.assertEqual(b["window"], "#window=60,80")
        self.assertEqual(self.balance("B"), [c])
        with self.assertRaisesRegex(ValueError, "no worker CPU time"):
            self.balance("missing")

    def test_last_worker_can_have_less_cpu_and_more_ready_time(self):
        self.data["spans"] += [[50, 59, 2, 0, "run", 0], [35, 50, 2, 0, "ready", 0],
                               [0, 30, 2, 1, "ready", 0]]
        a, _ = self.balance("A")
        self.assertEqual((a["busiest_tid"], a["last_tid"]), ("3", "4"))
        self.assertEqual(a["last_cpu_s"], "0.000014")
        self.assertEqual(a["last_ready_s"], "0.000015")

    def test_service_is_per_lifetime_and_exit_bound_matches_group(self):
        self.data["cases"][0].append(100)
        self.data["threads"][3][1] = 3
        tail = dict(thread=1, start_ns=50000, end_ns=50123, name="A", pid=100, tid=3)
        self.data["exit_bounds"] = dict(intervals=[tail], censored_cpu_upper_ns=123)
        a, b = self.balance("A")
        self.assertEqual(a["exit_bound_s"], "0.000000123")
        self.assertEqual(b["exit_bound_s"], "0.000000000")
        self.assertEqual(b["worker_cpu_s"], "0.000020")
        tail.update(start_ns=48000, end_ns=48123)
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self.balance("A")
