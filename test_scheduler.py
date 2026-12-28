# SPDX-License-Identifier: Apache-2.0
import json
import unittest
from unittest.mock import patch

from scheduler import Allocations, observations, tail_service


class SchedulerTests(unittest.TestCase):
    def test_publications_and_deliveries_are_different(self):
        lane = dict(id=0, delivered=5, superseded=2, consumed=2, discarded=1,
                    assigned=7, max_pending=4, max_ready=1)
        s = dict(snapshots=5, reused=3, consumed=2, publication_mono_ns=1_125_000_000,
                 lanes=[lane, {**lane, "id": 1}])
        cases = [dict(name="no data", pid=8), dict(name="proof", pid=9, scheduler=s,
                 cache_stats={"stolen_declaration_branch": dict(hits=2, misses=5)})]
        row, = observations(cases, 1, {})
        self.assertEqual(row["case"], 1)
        self.assertEqual(row["published_us"], 125000)
        self.assertEqual(row["untouched"], 3)
        self.assertEqual(row["superseded"], 4)
        self.assertEqual(row["delivered"], 10)
        self.assertEqual(row["successors"], dict(stolen=2, inline=5))
        self.assertNotIn("memory", row)
        for key, value in [("delivered", 6), ("max_ready", 6), ("id", 1)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                with patch.dict(lane, {key: value}):
                    observations(cases, 1, {})

    def test_completed_jobs_survive_cache_eviction(self):
        lane = dict(id=0, assigned=4, max_pending=3, max_ready=2,
                    delivered=3, consumed=2, superseded=1)
        s = dict(lanes=[lane], snapshots=3, reused=1, consumed=2, storage_retries=1)
        case = dict(name="proof", pid=5, scheduler=s)
        row, = observations([case], 0, {})
        self.assertEqual(row["storage_retries"], 1)
        self.assertNotIn("discarded", row)
        s["storage_isolated"] = 1
        self.assertEqual(observations([case], 0, {})[0]["storage_isolated"], 1)
        with patch.dict(s, storage_isolated=2), self.assertRaisesRegex(ValueError, "retry"):
            observations([case], 0, {})
        with patch.dict(lane, delivered=4), self.assertRaisesRegex(ValueError, "incomplete"):
            observations([case], 0, {})

    def test_memory_lifetimes_and_address_reuse(self):
        alloc = Allocations([
            "PROOF_RANGE 1 200 20 Slot", "PROOF_RANGE 3 200 0 Slot",
            "PROOF_RANGE 4 128 128 [u32; 5]", "PROOF_RANGE 7 128 0 [u32; 5]",
            "PROOF_RANGE 7 200 20 Job"])
        def sample(ns, addr=212, bits=0x800000):
            alloc.sample(ns, f"cpu/mem-loads,ldlat=30/upp: {addr:x} {bits:x} |OP LOAD|")
        sample(0)
        sample(1)
        sample(2, 220)
        sample(3)
        sample(4, bits=0x800000 | (1 << 37))
        sample(7, bits=0)
        sample(8, bits=0x800000 | (0x400 << 5))
        data = alloc.counts
        self.assertEqual(data["Unattributed"]["loads"], 3)
        self.assertEqual(data["Slot"], dict(loads=1, hitm=1, remote_hitm=0))
        self.assertEqual(data["[u32; 5]"]["remote_hitm"], 1)
        self.assertEqual(data["Job"], dict(loads=2, hitm=1, remote_hitm=1))
        self.assertNotIn("PROOF_RANGE", json.dumps(data))

    def test_tail_excludes_other_processes_and_clips_dispatches(self):
        rows = [dict(case=0, published_us=10, tail_ns=20_000),
                dict(case=1, published_us=25, tail_ns=None)]
        threads = [[0], [0], [1]]
        spans = [(5, 18, 0, 0, "run", 0), (18, 40, 0, -1, "ready", 0),
                 (0, 36, 1, 2, "run", 0), (15, 40, 2, 3, "run", 0)]
        tail_service(rows, threads, spans)
        self.assertEqual(rows[0]["tail_cpu_us"], 28)
        self.assertEqual(rows[0]["tail_ready_us"], 12)
        self.assertNotIn("tail_cpu_us", rows[1])

    def test_perf_load_only_inside_checker_lifetime(self):
        from prooftrace import Trace, linux
        report = dict(results=[dict(pid=8, start_seconds=0)], checker_sha256="a", elapsed_seconds=1)
        trace = Trace(report, [["core", [0]]], "Linux")
        trace.allocations[8] = Allocations(["PROOF_RANGE 1 256 16 Shared"])
        sample = "1024 cpu/mem-loads,ldlat=30/upp: 108 800000 |OP LOAD|"
        linux(trace, 1, [
            f"8/8 [000] 1.000000000: {sample}",
            "8/8 [000] 1.100000000: PERF_RECORD_COMM exec: kefir:8/8",
            f"8/8 [000] 1.200000000: {sample}",
            f"7/7 [000] 1.300000000: {sample}",
            "8/8 [000] 1.400000000: PERF_RECORD_EXIT(8:8):(7:7)",
        ])
        self.assertEqual(trace.allocations[8].counts["Shared"]["hitm"], 1)

    def test_corrupt_markers(self):
        with self.assertRaisesRegex(ValueError, "unpaired"):
            Allocations(["PROOF_RANGE 1 100 0 Slot"])
        with self.assertRaisesRegex(ValueError, "overlapping"):
            Allocations(["PROOF_RANGE 1 100 8 Slot", "PROOF_RANGE 3 100 8 Slot"])


if __name__ == "__main__":
    unittest.main()
