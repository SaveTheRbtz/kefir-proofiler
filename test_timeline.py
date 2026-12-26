# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's test_timeline.py for standalone use. Test the independent renderer.
"""Known scheduler sequences for the Linux and ETW timelines."""
from contextlib import redirect_stdout
import base64
import csv
import gzip
import shutil
import subprocess
import sys
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from prooftrace import Trace, attach_paths, classify_samples, linux, summarize, wait_reason, windows
from account import account
from budget import budget, read_remaining, read_split, read_worker_calls, read_worker_shares
from proofiler import compare, coverage, read_timeline
from live import decode


class TimeBudget(unittest.TestCase):
    def setUp(self):
        # The two exports launch workers 1s and 2s after their processes.
        # Both workers receive 2s of CPU. Their raw TIDs happen to agree.
        self.data = dict(cores=[["one", [0, 1]]], duration=6_000_000,
                         cases=[["a", 7, 0], ["b", 8, 1_000_000]],
                         threads=[[0, 7, "Checker"], [0, 9, "Worker"], [1, 9, "Worker"]],
                         spans=[[0, 1_000_000, 0, 0, "run", 0],
                                [1_000_000, 3_000_000, 1, 0, "run", 0],
                                [3_000_000, 5_000_000, 2, 1, "run", 0],
                                [5_000_000, 6_000_000, 0, 1, "sync", 0]],
                         samples=[])

    def rows(self, target=3, factor=2, phases=None, **scope):
        out = StringIO()
        budget(self.data, target, factor, phases, out, **scope)
        return list(csv.DictReader(StringIO(out.getvalue())))

    def test_account_picks_nearest_visible_frame_and_separates_unsampled_cpu(self):
        self.data.update(details=["outer", "inner", "read", "leaf"],
                         samples=[[0, 1, 0, 0, 3, 0, [1, 1, 0]], [1, 1, 0, 0, 0, 0, [1]],
                                  [2, 1, 0, 0, 2, 0, [0]], [3, 1, 0, 0, 3, 0],
                                  [4, 0, 0, 0, 1, 0]])
        out = StringIO()
        account(self.data, ["outer", "inner", "read", "rea"], out)
        rows = {(r["export"], r["region"]): r for r in csv.DictReader(StringIO(out.getvalue()))}
        self.assertEqual(rows["", "inner"]["samples"], "1")
        self.assertEqual(rows["", "outer"]["samples"], "1")
        self.assertEqual(rows["a", "rea"]["samples"], "0")
        self.assertEqual(rows["a", "read"]["samples"], "1")
        self.assertEqual(float(rows["a", "[unmatched]"]["fraction"]), .25)
        self.assertEqual(float(rows["", "[unsampled]"]["fraction"]), .5)
        self.assertEqual(float(rows["b", "[unsampled]"]["worker_cpu_s"]), 2)
        self.assertEqual(sum(float(r["worker_cpu_s"]) for (e, _), r in rows.items() if not e), 4)

    def test_account_weights_by_each_worker_duration_and_validates_symbols(self):
        self.data.update(details=["outer", "inner"],
                         samples=[[0, 1, 0, 0, 0], [1, 1, 0, 0, 0], [2, 2, 1, 0, 1]])
        self.data["threads"][2][0] = 0
        out = StringIO()
        account(self.data, ["outer", "inner"], out)
        rows = list(csv.DictReader(StringIO(out.getvalue())))
        self.assertEqual([float(r["fraction"]) for r in rows[:2]], [.5, .5])
        for query in ([], [""], ["a", "a"], ["[unsampled]"], ["[unmatched]"]):
            with self.assertRaises(ValueError):
                account(self.data, query, out)
        self.data["spans"] = []
        with self.assertRaisesRegex(ValueError, "no dispatched workers"):
            account(self.data, ["x"], out)

    def test_released_waves_count_each_worker_once(self):
        # A reused TID starts in a second group. The other export already
        # runs at that time. It must neither join nor bridge these groups.
        self.data["threads"].append([0, 9, "Worker"])
        self.data["spans"].append([4_000_000, 6_000_000, 3, 0, "run", 0])
        pooled = self.rows()
        split = self.rows(waves=True)
        self.assertNotIn("wave", pooled[0])
        for i in (0, 1):
            self.assertEqual(split[i], dict(pooled[i], wave=""))
        self.assertEqual([(r["export"], r["wave"], r["delay_s"], r["eligible_s"])
                          for r in split if r["constraint"] == "late teams"],
                         [("a", "2", "4.0", "1.0"), ("b", "1", "2.0", "2.0"),
                          ("a", "1", "1.0", "3.0")])
        self.assertEqual(split[2]["required_factor"], "impossible")
        self.assertEqual(float(split[2]["modeled_s"]), 5)
        self.assertEqual(float(split[3]["modeled_s"]), 4.5)
        partial = self.rows(waves=True, split={"a": (.25, .5)})
        self.assertEqual(float(partial[2]["modeled_s"]), 5)
        self.assertEqual(float(partial[3]["modeled_s"]), 4.5)
        # Touching lifetimes are one release even if no CPUs run in parallel.
        self.data["spans"][-1][0] = 3_000_000
        self.assertEqual(self.rows(waves=True), [
            dict(r, wave="" if i < 2 else "1") for i, r in enumerate(self.rows())])

    def test_empty_runtime_cannot_bridge_two_releases(self):
        self.data["threads"].append([0, 5, "Worker"])
        self.data["spans"].extend([[500_000, 500_000, 1, 0, "run", 0],
                                   [3_000_000, 3_000_000, 3, 0, "run", 0],
                                   [4_000_000, 6_000_000, 3, 0, "run", 0]])
        launches = [(r["wave"], r["delay_s"]) for r in self.rows(waves=True)
                    if r["export"] == "a" and r["constraint"] == "fixed lane"]
        self.assertEqual(launches, [("2", "4.0"), ("1", "1.0")])

    def test_tied_releases_and_unknown_wave_membership(self):
        self.data["threads"].append([0, 10, "Worker"])
        self.data["spans"].append([4_000_000, 6_000_000, 3, 0, "run", 0])
        self.data["cases"][1][2] = 0
        self.data["spans"][2][0] = 4_000_000
        late = [r for r in self.rows(waves=True) if r["constraint"] == "late teams"]
        self.assertEqual((late[0]["export"], late[0]["wave"]), ("a + b", "2 + 1"))
        self.assertEqual(float(late[0]["eligible_s"]), 1.5)
        for arg in ("worker_calls", "worker_shares"):
            with self.assertRaisesRegex(ValueError, "individual waves"):
                self.rows(waves=True, **{arg: {}})

    def test_missing_worker_exit_can_change_the_limit_but_not_the_group(self):
        tail = dict(thread=1, name="a", pid=7, tid=9, start_ns=3_000_000_000, end_ns=3_200_000_000)
        bounds = dict(intervals=[tail], censored_cpu_upper_ns=200_000_000,
                      capacity_gap_ns=[5_800_000_000, 6_000_000_000])
        self.data["exit_bounds"] = bounds
        self.data["threads"].append([0, 10, "Worker"])
        self.data["spans"].append([4_000_000, 6_000_000, 3, 0, "run", 0])
        with self.assertRaisesRegex(ValueError, "censored Worker"):
            self.rows(bound_exits=True, waves=True)
        with self.assertRaisesRegex(ValueError, "all-worker"):
            self.rows(bound_workers=True, remaining={"a": .5})
        rows = self.rows(waves=True, bound_workers=True)
        values = {r["constraint"]: float(r["modeled_s"]) for r in rows}
        self.assertAlmostEqual(values["capacity upper"] - values["capacity lower"], .1)
        self.assertAlmostEqual(values["same gaps upper"] - values["same gaps lower"], .05)
        self.assertAlmostEqual(values["fixed lane upper"] - values["fixed lane lower"], .1)
        self.assertAlmostEqual(values["late teams upper"] - values["late teams lower"], .05)
        self.assertEqual([r["export"] for r in rows if r["constraint"] == "fixed lane upper"], ["a"])
        tail.update(end_ns=4_000_000_000)
        bounds.update(censored_cpu_upper_ns=1_000_000_000)
        with self.assertRaisesRegex(ValueError, "merge"):
            self.rows(waves=True, bound_workers=True)
        self.data["spans"][1][1] += 1
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.rows(waves=True, bound_workers=True)

    def test_late_launch_and_combined_service(self):
        cap, gaps, lane_b, pool_b, lane_a, pool_a = self.rows()
        self.assertEqual(float(cap["modeled_s"]), 1.5)
        self.assertEqual(float(gaps["modeled_s"]), 5)
        self.assertEqual(gaps["required_factor"], "impossible")
        self.assertEqual([r["export"] for r in (lane_b, pool_b, lane_a, pool_a)], ["b", "b", "a", "a"])
        self.assertEqual(float(lane_b["required_factor"]), 2)
        self.assertEqual(float(pool_b["modeled_s"]), 2.5)
        self.assertEqual(float(pool_a["modeled_s"]), 2)
        self.data["cases"][1][2] = 2_000_000
        together = self.rows()
        self.assertEqual(len(together), 5)
        self.assertEqual(together[-1]["export"], "a + b")
        self.assertEqual(float(together[-1]["eligible_s"]), 2)

    def test_removed_service_stays_out_of_gaps(self):
        costs = read_remaining(StringIO('export,remaining\n"b",0.25\n'))
        cap, gaps, lane_b, pool_b, lane_a, pool_a = self.rows(remaining=costs)
        self.assertEqual(float(cap["modeled_s"]), 1.125)
        self.assertEqual(float(gaps["modeled_s"]), 4.625)
        self.assertEqual(float(lane_b["modeled_s"]), 2.25)
        self.assertEqual(float(pool_b["modeled_s"]), 2.125)
        self.assertEqual(float(lane_a["modeled_s"]), 2)
        self.assertEqual(float(pool_a["modeled_s"]), 1.625)
        self.assertEqual(self.rows(), self.rows(remaining={"a": 1}))
        self.assertEqual(float(self.rows(remaining={"a": 0, "b": 0})[0]["modeled_s"]), .5)

    def test_incompatible_or_malformed_worker_inputs(self):
        with self.assertRaisesRegex(ValueError, "no worker service"):
            self.rows(remaining={"typo": 0})
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.rows(phases=["Infer"], remaining={"b": .5})
        for rows in ("", "a,nan", "a,1.1", "a,-1", "a,0\na,1", "a", ",0", '"a,0'):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                read_remaining(StringIO("export,remaining\n" + rows))

    def test_two_disjoint_changes(self):
        costs = read_split(StringIO("export,fixed,eligible\nb,0.25,0.5\n"))
        cap, gaps, b, pool_b, a, pool_a = self.rows(split=costs)
        # On b keep 0.5 s and halve 1 s. The unlisted worker keeps both seconds.
        self.assertEqual([float(r["modeled_s"]) for r in (cap, gaps, b, pool_b, a, pool_a)],
                         [2, 5.5, 3, 2.5, 3, 2.5])
        self.assertEqual(float(b["required_factor"]), 2)
        self.assertEqual(float(cap["eligible_s"]), .5)
        self.assertEqual(float(cap["fixed_s"]), 1.75)
        self.assertEqual(float(a["eligible_s"]), 0)
        self.assertEqual(self.rows(split={"a": (0, 0), "b": (0, .75)}),
                         self.rows(remaining={"a": 0, "b": .75}))

    def test_split_rejects_double_counting(self):
        for row in ("", "a,.6,.5", "a,-.1,.2", "a,0,nan", "a,.25", "a,0,1\na,0,1"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                read_split(StringIO("export,fixed,eligible\n" + row))
        with self.assertRaisesRegex(ValueError, "no worker service"):
            self.rows(split={"typo": (.1, .2)})
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.rows(split={"a": (.1, .2)}, under=["infer"])
        with self.assertRaisesRegex(ValueError, "choose"):
            self.rows(split={"a": (.1, .2)}, remaining={"a": .3})

    def test_sample_shares_are_worker_local(self):
        self.data["samples"] = [[1_100_000, 1, 0, "Infer"], [1_200_000, 1, 0, "Compare"]]
        cap, _, b, _, a, _ = self.rows(phases=["Infer"])
        self.assertEqual(float(cap["unsampled_worker_cpu_s"]), 2)
        self.assertEqual(float(cap["eligible_s"]), .5)
        self.assertEqual(float(a["modeled_s"]), 2.5)
        self.assertEqual(float(b["modeled_s"]), 4)
        self.assertEqual(b["required_factor"], "impossible")
        with self.assertRaisesRegex(ValueError, "choose phases"):
            self.rows(phases=["typo"])

    def test_overlapping_call_paths_are_one_unit_of_work(self):
        self.data["details"] = ["a::check", "b::infer", "other", "unused"]
        self.data["samples"] = [
            [100, 0, 0, "Infer", 1, "full"],
            [1_100_000, 1, 0, "Infer", 1, "full", [0, 0, 1]],
            [1_200_000, 1, 0, "Infer", 2, "full"],
            [3_100_000, 2, 0, "Compare", 2, "full", [0]]]
        cap, _, b, _, a, _ = self.rows(under=["::check", "infer"])
        self.assertEqual(float(cap["eligible_s"]), 1.5)
        self.assertEqual(float(b["modeled_s"]), 3)
        self.assertEqual(float(a["modeled_s"]), 2.5)
        self.assertEqual(float(self.rows(under=["infer"])[0]["eligible_s"]), .5)
        with self.assertRaisesRegex(ValueError, "unused"):
            self.rows(under=["infer", "unused"])
        with self.assertRaisesRegex(ValueError, "phases or call paths"):
            self.rows(phases=["Infer"], under=["infer"])

    def test_missing_data_and_invalid_limits(self):
        with self.assertRaisesRegex(ValueError, "no CPU samples"):
            self.rows(under=["infer"])
        with self.assertRaisesRegex(ValueError, "no CPU samples"):
            self.rows(phases=["Infer"])
        for target, factor in [(0, 1), (float("nan"), 1), (1, .99), (1, float("inf"))]:
            with self.assertRaisesRegex(ValueError, "finite"):
                self.rows(target, factor)
        self.data["spans"] = self.data["spans"][:1]
        with self.assertRaisesRegex(ValueError, "workers"):
            self.rows()


class WorkerShares(unittest.TestCase):
    def setUp(self):
        # Three unpaired workers on one export and one on a second export.
        self.data = dict(cores=[["one", [0, 1, 2, 3]]], duration=6_000_000,
                         cases=[["a", 7, 0], ["b", 8, 0]],
                         threads=[[0, 9, "Worker"], [0, 10, "Worker"],
                                  [0, 11, "Worker"], [1, 9, "Worker"]],
                         spans=[[1_000_000, (1 + t) * 1_000_000, i, i, "run", 0]
                                for i, t in enumerate((3, 1, 5, 2))])

    def project(self, shares, factor=4, **kw):
        out = StringIO()
        budget(self.data, 4, factor, None, out, worker_shares=shares, **kw)
        return list(csv.DictReader(StringIO(out.getvalue())))

    def test_extremes_agree_with_all_assignments(self):
        from itertools import permutations
        shares = read_worker_shares(StringIO("export,eligible\na,.5\na,1\na,0\n"))
        for factor in (1, 2, 4, 20):
            rows = self.project(shares, factor)
            all_times = [[t * (1 - f + f / factor) for t, f in zip([3, 1, 5], order)]
                         for order in permutations(shares["a"])]
            for label, extreme in [("favorable", min), ("unfavorable", max)]:
                block = [r for r in rows if r["pairing"] == label]
                total = next(float(r["modeled_s"]) for r in block if r["constraint"] == "capacity")
                self.assertAlmostEqual(total, (extreme(map(sum, all_times)) + 2) / 4)
                lanes = {r["thread"]: float(r["modeled_s"]) for r in block
                         if r["constraint"] == "fixed lane"}
                self.assertEqual(lanes.pop("3"), 3)
                self.assertEqual(max(lanes.values()), 1 + extreme(map(max, all_times)))

    def test_uneven_shares_can_make_a_deadline_impossible(self):
        rows = self.project({"a": [.5, 1, 0]})
        slow = [r for r in rows if r["thread"] == "2"]
        self.assertEqual([r["required_factor"] for r in slow], ["1.6667", "impossible"])

    def test_paired_budget_cli(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = base64.b64encode(gzip.compress(json.dumps(self.data).encode())).decode()
            (root / "trace.html").write_text(f'atob("{data}")')
            (root / "shares.csv").write_text("export,eligible\na,.5\na,1\na,0\n")
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("proofiler.py")), "budget",
                   str(root / "trace.html"), "--target", "4", "--factor", "4",
                   "--worker-shares", str(root / "shares.csv")]
            result = subprocess.run(cmd, capture_output=True, check=True, text=True)
            got = list(csv.DictReader(StringIO(result.stdout)))
            self.assertEqual(got, self.project({"a": [1, 0, .5]}))

    def test_validate_unpaired_worker_fractions(self):
        for suffix in ("", "a,nan", "a,1.1", "a,-0.2", "a,0,1", ",1"):
            with self.assertRaises(ValueError):
                read_worker_shares(StringIO("export,eligible\n" + suffix))
        for worker_shares in ({"a": [.5]}, {"b": [.5, .4]}, {"c": [0]}, {"b": [float("inf")]}):
            with self.assertRaises(ValueError):
                self.project(worker_shares)
        with self.assertRaises(ValueError):
            self.project({"b": [.25]}, under=["infer"])
        self.data["cases"][1][0] = "a"
        with self.assertRaisesRegex(ValueError, "multiple teams"):
            self.project({"a": [.5] * 4})


    def costs(self, text, target=8, **kw):
        out = StringIO()
        counts = read_worker_calls(StringIO("export,eligible,calls\n" + text))
        budget(self.data, target, 4, None, out, worker_calls=counts, **kw)
        return list(csv.DictReader(StringIO(out.getvalue())))

    def test_cost_handles_new_slowest_worker_and_unmeasured_team(self):
        rows = self.costs("a,.5,2\na,1,100\na,0,1\n")
        # The zero-share worker limits baseline time. With a tax the
        # worker who can speed up the most is the first to miss.
        a = [r for r in rows if r["constraint"] == "fixed lane" and r["export"] == "a"]
        self.assertEqual([float(r["modeled_s"]) for r in a], [4.125, 2.25, 6.])
        self.assertEqual([float(r["ns_per_call"]) for r in a], [1937500000, 57500000, 2000000000])
        b = next(r for r in rows if r["export"] == "b")
        self.assertEqual((b["calls"], b["ns_per_call"]), ("0", ""))
        self.assertEqual(rows[-1]["calls"], "103")
        self.assertEqual(self.costs("b,1,0\n", target=3)[0]["ns_per_call"], "impossible")

    def test_cost_agrees_with_permutations(self):
        from itertools import permutations
        # One second of non-worker service, the second team starts later.
        self.data["threads"].append([0, 12, "Driver"])
        self.data["spans"].append([0, 1000000, 4, 2, "run", 0])
        self.data["spans"][3][:2] = [2000000, 4000000]
        pairs = [(0., 1), (.4, 80), (.9, 100)]
        csv_in = "".join(f"a,{p},{n}\n" for p, n in pairs) + "b,0.5,10\n"
        for reserve in (0, 12, 20):
            expected = []
            for order in permutations(pairs):
                lanes = [(t * (1 - .75 * p), n) for t, (p, n) in zip([3, 1, 5], order)]
                b = 2 * (1 - .75 * .5)
                load = sum(t for t, _ in lanes) + b
                events = sum(n for _, n in lanes) + 10
                expected.extend((8 - 1 - t) / n for t, n in lanes)
                expected.extend([(8 - 2 - b) / 10, (4 * (8 - 2) - b) / 10,
                                 (4 * (8 - 1) - load) / events, (4 * 8 - load - 1 - reserve) / events])
            rows = self.costs(csv_in, idle_cpu=reserve)
            got = min(float(r["ns_per_call"]) for r in rows)
            self.assertAlmostEqual(got, min(expected) * 1e9, delta=.001)
        self.assertEqual(self.costs(csv_in, idle_cpu=32)[-1]["ns_per_call"], "impossible")

    def test_invalid_calls_and_idle_time(self):
        for line in ["b,.2,1.5", "b,1,-2", "b,0,1_0", "b,nan,1", "b,1,18446744073709551616",
                     "b,.1,0\nb,.2,1", "a,.3,1", "unknown,0,0"]:
            with self.assertRaises(ValueError):
                self.costs(line)
        for reserve in (-1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                self.costs("b,.5,1", idle_cpu=reserve)
        with self.assertRaises(ValueError):
            self.project({"b": [1]}, idle_cpu=1)

    def test_cost_cli(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = base64.b64encode(gzip.compress(json.dumps(self.data).encode())).decode()
            (root / "trace.html").write_text(f'atob("{data}")')
            text = "b,0.5,10\n"
            (root / "calls.csv").write_text("export,eligible,calls\n" + text)
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("proofiler.py")), "budget",
                   str(root / "trace.html"), "--target", "8", "--factor", "4",
                   "--worker-calls", str(root / "calls.csv"), "--idle-cpu", "3"]
            result = subprocess.run(cmd, capture_output=True, check=True, text=True)
            self.assertEqual(list(csv.DictReader(StringIO(result.stdout))), self.costs(text, idle_cpu=3))


class Standalone(unittest.TestCase):
    def test_coverage_attributes_each_sample_once_to_its_export(self):
        data = dict(details=["check", "apply", "infer"], threads=[[1], [0], [0]],
                    cases=[["a,b"], ["b"], ["idle"]],
                    samples=[[0, 0, 2, "", 0, "full", [0, 0, 2]],
                             [1, 0, 2, "", 1, "full", [2, 2]],
                             [2, 1, 2, "", 0, "full"],
                             [3, 2, 2, "", 1, "full"]])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "timeline.html"
            payload = base64.b64encode(gzip.compress(json.dumps(data).encode())).decode()
            path.write_text(f'atob("{payload}")')
            stream = StringIO()
            coverage(path, ["check", "infer"], stream)
            rows = list(csv.reader(StringIO(stream.getvalue())))
            self.assertEqual(rows, [
                ["export", "samples", "with_callers", "any", "overlap", "hit:check", "hit:infer"],
                ["", "4", "2", "3", "1", "2", "2"],
                ["b", "2", "2", "2", "1", "1", "2"],
                ["a,b", "2", "0", "1", "0", "1", "0"],
                ["idle", "0", "0", "0", "0", "0", "0"],
            ])
            with self.assertRaisesRegex(ValueError, "distinct"):
                coverage(path, ["check", "check"], stream)
            empty = StringIO()
            coverage(path, ["unknown"], empty)
            self.assertEqual(list(csv.reader(StringIO(empty.getvalue())))[1][-1], "0")
            path.write_text("unrelated file")
            with self.assertRaisesRegex(ValueError, "timeline"):
                coverage(path, ["check"], stream)

    def test_example_from_another_directory(self):
        here = Path(__file__).resolve().parent
        with TemporaryDirectory() as tmp:
            capture = Path(tmp) / "example"
            capture.mkdir()
            for name in ("windows.json", "switches.txt"):
                shutil.copyfile(here / "example" / name, capture / name)
            summary = subprocess.check_output(
                [sys.executable, "-ESB", here / "proofiler.py", "render", "example", "--json"],
                cwd=tmp, text=True,
            )
            data = json.loads(summary)
            self.assertEqual(data, json.loads((capture / "summary.json").read_bytes()))
            self.assertEqual(data["shortfall_s"], .42)
            self.assertEqual(data["wait_overlap"]["combined_s"], .17)
            trace = read_timeline(capture / "timeline.html")
            with self.assertRaisesRegex(ValueError, "no CPU samples"):
                coverage(capture / "timeline.html", ["check"], StringIO())
            self.assertEqual(trace["duration"], 1_000_000)
            self.assertEqual(len(trace["threads"]), 3)
            self.assertEqual(trace["wait_overlap"], data["wait_overlap"])


class Timeline(unittest.TestCase):
    def setUp(self):
        self.report = dict(elapsed_seconds=1, checker_sha256="image", results=[
            dict(pid=8, start_seconds=0, seconds=1, name="proof"),
        ])
        self.cores = [["core0", [0, 4]], ["core1", [1]]]
        self.raw = """\
      8/8       [004] 900.000000000: PERF_RECORD_COMM exec: kefir:8/8
      8/8       [004] 900.100000000: PERF_RECORD_FORK(8:9):(8:8)
      8/9       [000] 900.110000000: PERF_RECORD_SWITCH IN
      8/8       [004] 900.190000000: context-switches/period=1/:
\tffffffff82a00000 schedule
\tffffffff82b00000 futex_do_wait

      8/8       [004] 900.200000000: PERF_RECORD_SWITCH OUT
      7/7       [004] 900.200000000: PERF_RECORD_COMM exec: unrelated:7/7
      8/9       [000] 900.250000000: cpu-clock/period=10000000/u:
\t00000000000a0000 kefir::check::environment::kernel::defeq::compare
      8/9       [000] 900.300000000: PERF_RECORD_SWITCH OUT preempt
      8/9       [001] 900.400000000: PERF_RECORD_SWITCH IN
      8/9       [001] 900.800000000: PERF_RECORD_EXIT(8:9):(7:7)
      8/8       [000] 900.900000000: PERF_RECORD_SWITCH IN
      8/8       [000] 901.000000000: PERF_RECORD_EXIT(8:8):(7:7)
"""

    def decode(self, raw):
        return linux(Trace(self.report, self.cores, "Linux"), 900, StringIO(raw)).data()

    def test_reader_crosses_several_gaps_in_different_rank_order(self):
        trace = Trace(self.report, [["core", [0, 1]]], "Linux")
        trace.threads = [[0, 8, "Process"], [0, 9, "Checker"]]
        trace.span(1, 0, 1000000, 0)
        trace.span(0, 200000, 300000, 1)
        trace.span(0, 800000, 900000, 1)
        gaps = summarize(trace.data())["largest_shortfalls"]
        self.assertEqual([(g["start_s"], g["busiest"][0]["run_s"]) for g in gaps],
                         [(.3, .5), (0, .2), (.9, .1)])

    def test_parser_is_not_a_proof_worker(self):
        from prooftrace import export_stats
        # Linux reports the name after dispatch. The next lifetime reuses
        # the same TID without inheriting the name.
        raw = self.raw.replace("      8/8       [004] 900.190", """\
      8/9       [000] 900.120000000: PERF_RECORD_FORK(8:10):(8:9)
      8/10      [001] 900.130000000: PERF_RECORD_SWITCH IN
      8/10      [001] 900.135000000: PERF_RECORD_COMM: parse:8/10
      8/10      [001] 900.145000000: PERF_RECORD_EXIT(8:10):(7:7)
      8/9       [000] 900.150000000: PERF_RECORD_FORK(8:10):(8:9)
      8/10      [001] 900.155000000: PERF_RECORD_SWITCH IN
      8/10      [001] 900.160000000: PERF_RECORD_COMM: parse-more:8/10
      8/10      [001] 900.180000000: PERF_RECORD_EXIT(8:10):(7:7)
      8/8       [004] 900.190""")

        def decode(name):
            trace = Trace(self.report, self.cores, "Linux")
            return linux(trace, 900, StringIO(raw), parser_thread=name).data()

        default, named = self.decode(raw), decode("parse")
        self.assertEqual(default["spans"], named["spans"])
        self.assertEqual([t[2] for t in named["threads"]], ["Process", "Checker", "Parser", "Worker"])
        old, new = (export_stats(d)[0][0] for d in (default, named))
        self.assertEqual(old["scheduled_s"], new["scheduled_s"])
        self.assertEqual((old["first_worker_s"], new["first_worker_s"]), (.13, .155))
        self.assertEqual(new["worker_service_s"], [.025])
        with self.assertRaisesRegex(ValueError, "no helper"):
            decode("absent")

    def test_parser_cpu_follows_the_reader_until_first_dispatch(self):
        trace = Trace(self.report, [["one", [0, 1]], ["two", [2, 3]]], "Linux")
        trace.threads = [[0, 8, "Process"], [0, 9, "Checker"], [0, 10, "Worker"],
                         [0, 11, "Parser"], [0, 12, "Parser"]]
        trace.span(1, 40000, 60000, -1, "new")
        trace.span(1, 60000, 200000, 0)
        trace.span(1, 200000, 220000, -1, "ready")
        trace.span(1, 220000, 250000, -1, "io")
        trace.span(1, 250000, 300000, -1, "sync")
        trace.span(1, 300000, 600000, 2)
        trace.span(2, 500000, 700000, 3)
        # The reader changes physical core while the parser stays put.
        trace.span(3, 10000, 540000, 1)
        trace.span(3, 540000, 650000, -1, "wait")
        trace.span(4, 100000, 180000, 3)
        launch, = summarize(trace.data())["launches"]
        self.assertEqual(launch["parser_cpu"], dict(
            run_s=.57, sibling_s=.14, different_core_s=.28, ready_s=.02,
            waiting_s=.08, new_s=.02, unseen_s=.03,
        ))
        self.assertEqual(launch["delay_s"], .5)
        self.assertEqual(launch["run_s"], .34)

    def test_late_parser_leaves_launch_unchanged(self):
        trace = Trace(self.report, [["one", [0, 1]]], "Linux")
        trace.threads = [[0, 9, "Checker"], [0, 10, "Worker"], [0, 11, "Parser"]]
        trace.span(0, 0, 50000, 0)
        trace.span(1, 50000, 60000, 0)
        trace.span(2, 50000, 80000, 1)
        launch, = summarize(trace.data())["launches"]
        self.assertNotIn("parser_cpu", launch)

    def test_first_worker_partitions_reader_time(self):
        trace = Trace(self.report, [["core", [0, 1, 2]], ["other", [3]]], "Linux")
        trace.threads = [[0, 8, "Process"], [0, 9, "Checker"], [0, 10, "Worker"],
                         [0, 11, "Process"]]
        # First run shared twice, once on a core with three occupants.
        # Migrate, then keep running after worker dispatch.
        trace.span(1, 50000, 70000, -1, "new")
        trace.span(1, 70000, 300000, 0)
        trace.span(0, 100000, 200000, 1)
        trace.span(3, 150000, 180000, 2)
        trace.span(0, 220000, 330000, 1)
        trace.span(1, 300000, 350000, -1, "ready")
        trace.span(1, 350000, 420000, -1, "io")
        trace.span(1, 420000, 450000, -1, "sync")
        trace.span(1, 450000, 900000, 3)
        trace.span(2, 480000, 500000, -1, "new")
        trace.span(2, 500000, 800000, 0)
        stats = summarize(trace.data())
        self.assertEqual(stats["launches"], [dict(
            name="proof", start_s=0, end_s=.5, delay_s=.5, run_s=.28,
            shared_s=.18, ready_s=.05, io_s=.07, sync_s=.03, other_s=.02, unseen_s=.05,
        )])
        from trace_pair import panel
        self.assertIn("#window=0,500000", panel("A", "a.html", stats, 4))
        trace.threads[3][2] = "Checker"
        self.assertEqual(summarize(trace.data())["launches"], [])

    def test_migration_smt_overlap_and_gap(self):
        data = self.decode(self.raw)
        self.assertEqual(data["threads"], [[0, 8, "Process"], [0, 9, "Checker"]])
        self.assertEqual(data["samples"][0][:4], [250000, 1, 0, "Compare"])
        stats = summarize(data)
        self.assertEqual(stats["by_cpu_s"], {0: .29, 1: .4, 4: .2})
        self.assertEqual(stats["time_at_concurrency_s"], {0: .2, 1: .71, 2: .09})
        self.assertEqual(stats["thread_seconds"]["Process"]["sync"], .7)
        self.assertEqual(stats["thread_seconds"]["Checker"]["ready"], .1)
        self.assertEqual(stats["capacity_gap_s"], 2.11)
        self.assertEqual(stats["full_core_gap_s"], 1.2)
        self.assertEqual(stats["gap_with_ready_s"], .1)
        self.assertEqual(stats["shortfall_s"], 2.01)
        gap, = stats["largest_shortfalls"]
        self.assertEqual(gap["busiest"][0], dict(name="proof", tid=9, role="Checker", run_s=.59))
        self.assertEqual(gap["sites"], {"kefir::check::environment::kernel::defeq::compare": 1})

    def test_comparison_links_and_checks_workload_before_writing(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            a, b = root / "old #1", root / "new"
            output = root / "report.html"
            for directory in (a, b):
                directory.mkdir()
                data = self.decode(self.raw)
                data["cases"][0][0] = "<input>"
                stats = summarize(data)
                (directory / "summary.json").write_text(json.dumps(stats))
                (directory / "timeline.html").touch()
                (directory / "cores.json").write_text(json.dumps(self.cores))
                info = dict(arena="same", checker_sha256=stats["binary"],
                            results=[dict(name="<input>", outcome="accept")])
                (directory / "arena.json").write_text(json.dumps(info))
            with redirect_stdout(StringIO()):
                compare(a, b, html=output)
                with self.assertRaises(FileExistsError):
                    compare(a, b, html=output)
            page = output.read_text(encoding="utf-8")
            self.assertIn("old%20%231/timeline.html#window=0,1000000", page)
            self.assertIn("&lt;input&gt;", page)
            self.assertNotIn("<input>", page)
            self.assertIn("<td>0.297</td>", page)  # 0.89 scheduled seconds / three CPUs
            info["results"][0]["outcome"] = "reject"
            (b / "arena.json").write_text(json.dumps(info))
            with self.assertRaisesRegex(ValueError, "different inputs"):
                compare(a, b, html=root / "wrong.html")
            self.assertFalse((root / "wrong.html").exists())

    def test_samples_use_global_half_open_gaps_before_display_binning(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.threads = [[0, 8, "Process"], [0, 9, "Checker"], [0, 10, "Worker"]]
        trace.span(0, 0, 1000000, 0)
        trace.span(1, 0, 10, 4)
        trace.span(1, 10, 30, -1, "ready")
        trace.span(1, 30, 1000000, 4)
        trace.span(2, 0, 20, 1)
        trace.span(2, 30, 1000000, 1)
        for time in (9, 10, 19, 20, 30, 1000000):
            trace.sample(0, time, 0, ["leaf"], outer="caller")
        trace.load_samples = [trace.samples[3].copy()]
        data = trace.data()
        data["gap_slices"] = []
        summarize(data, gap_slices=data["gap_slices"])
        groups = classify_samples(data)
        self.assertEqual(data["gap_slices"], [[10, 20, 0, 1], [20, 30, 1, 1]])
        self.assertEqual([s[5] for s in data["samples"]],
                         ["full", "ready", "ready", "shortfall", "full", "outside"])
        self.assertEqual(groups["samples"]["ready"], dict(count=2, locations={"leaf": 2}))
        self.assertEqual(groups["functions"]["full"]["locations"], {"caller": 2})
        self.assertEqual(groups["load_samples"], {"shortfall": dict(count=1, locations={"leaf": 1})})

    def test_lbr_keeps_unknown_leaf_and_matches_only_real_callers(self):
        line = "cpu-clock/period=10000000/u:"
        event = "17003 cycles/period=17003,call-graph=lbr/u:"
        raw = self.raw.replace(line, event + "\n\t10 [unknown]\n\t40 kefir::solver+0x4")
        trace = linux(Trace(self.report, self.cores, "Linux perf"), 900, StringIO(raw))
        data = trace.data()
        data["gap_slices"] = []
        stats = summarize(data, gap_slices=data["gap_slices"])
        self.assertEqual(stats["cycle_period"], 17003)
        self.assertEqual(stats["top_sample_locations"], {"[unknown]": 1})
        classify_samples(data)
        calls = attach_paths(data, trace.paths)
        self.assertEqual(calls["callers"], {"kefir::solver": 1,
                         "kefir::check::environment::kernel::defeq::compare": 1})
        self.assertEqual(data["samples"][0][5], "shortfall")
        with self.assertRaisesRegex(ValueError, "cycle sampling period"):
            self.decode(raw.replace("17003 cycles", "4000 cycles"))
        with self.assertRaisesRegex(ValueError, "unrecognized cycle"):
            self.decode(raw.replace("call-graph=lbr", "call-graph=no"))

    def test_live_capture_clips_only_observed_dispatches(self):
        events = """QPC 1000
C 0 1
P 8 1000 2000
O 1250 9 0 1 0
I 1400 9 1 0 0
S 1100 9 0 123
S 1450 9 1 123
complete
"""

        def read(text):
            return decode(dict(name="live", checker_sha256="digest", pid=8), StringIO(text),
                          lambda offsets: {123: ("kefir::positive::push", "kefir::compare")})
        result = summarize(read(events).data())
        self.assertEqual(result["by_cpu_s"], {0: .25, 1: .6})
        self.assertEqual(result["thread_seconds"]["Thread"]["ready"], .15)
        self.assertEqual(result["phase_samples"], {"Compare": 2})
        self.assertEqual(result["top_functions"], {"kefir::compare": 2})
        for bad in ["S 1100 9 1", "S 1300 9 0", "S 1100 33 0"]:
            with self.assertRaisesRegex(ValueError, "matching dispatch"):
                read(events.replace("S 1100 9 0", bad))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            read(events.replace("complete", ""))

    def test_live_continuous_thread_needs_two_samples_and_an_exclusive_cpu(self):
        def read(events):
            text = "QPC 1000\nC 0 1\nP 8 1000 2000\n" + events + "complete\n"
            return decode(dict(name="live", checker_sha256="digest", pid=8), StringIO(text),
                          lambda offsets: {123: ("leaf", "outer")}).data()

        dots = "S 1100 9 0 123\nS 1900 9 0 123\n"
        data = read(dots + "O 1300 10 1 1 0\n")
        report = summarize(data)
        self.assertIn("sample-bounded", report["source"])
        self.assertEqual(report["by_cpu_s"], {0: .8, 1: .3})
        self.assertEqual(len(data["samples"]), 2)
        self.assertIn("No switch", data["details"][data["spans"][1][-1]])
        for extra in ("S 1950 9 1 123\n", "S 1800 9 0 123\n", "S 2001 9 0 123\n",
                      "O 1300 10 0 1 0\n", "R 1200 9 0 0 0\n",
                      "S 1300 10 0 123\nS 1500 10 0 123\n"):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "sample"):
                read(dots + extra)

    def test_live_stacks_match_qpc_thread_and_sample_ip(self):
        events = """QPC 1000
C 0 1
P 8 1000 2000
O 1500 9 0 1 0
S 1100 9 0 123
S 1200 9 0 123
B 1100 10 123 83
B 1100 9 123 80 80 85
B 1200 9 124 81
B 1201 9 123 82
complete
"""

        def resolve(offsets):
            self.assertEqual(offsets, {123, 79, 84})
            return {123: ("leaf", "outer"), 79: ("kefir::step (x.rs:5)", "kefir::step"),
                    84: ("runtime", "runtime")}

        info = dict(name="live", checker_sha256="digest", pid=8, stacks=True)
        trace = decode(info, StringIO(events), resolve)
        data = trace.data()
        data["gap_slices"] = []
        summarize(data, gap_slices=data["gap_slices"])
        classify_samples(data)
        self.assertEqual(attach_paths(data, trace.paths),
                         dict(matched=1, samples=2, callers={"kefir::step (x.rs:5)": 1}))
        for points in (data["samples"], data["functions"]):
            self.assertEqual(points[0][6], [data["details"].index("kefir::step (x.rs:5)")] * 2)
            self.assertEqual(len(points[1]), 6)
        with self.assertRaisesRegex(ValueError, "ambiguous stack"):
            decode(info, StringIO(events.replace("1100 10", "1100 9")), resolve)
        with self.assertRaisesRegex(ValueError, "no matching"):
            decode(info, StringIO(events.replace("1100 9 123 80", "1100 9 122 80")),
                   lambda _: {123: ("leaf", "outer")})

    def test_shortfalls_split_on_ready_and_clip_threads_and_samples(self):
        trace = Trace(self.report, [["core", [0, 1]]], "Linux perf")
        trace.threads = [[0, 9, "Checker"], [0, 10, "Worker"]]
        trace.span(0, 0, 950000, 0)
        trace.span(1, 150000, 200000, 1)
        trace.span(1, 200000, 400000, -1, "ready")
        trace.span(1, 400000, 500000, 1)
        trace.sample(0, 150000, 0, ["outside"])
        trace.sample(0, 500000, 0, ["inside"])
        stats = summarize(trace.data())
        self.assertEqual(stats["shortfall_s"], .7)
        self.assertEqual(stats["gap_with_ready_s"], .2)
        big, small = stats["largest_shortfalls"]
        self.assertEqual((big["shortfall_s"], big["start_s"], big["end_s"]), (.55, .5, 1))
        self.assertEqual(big["busiest"][0]["run_s"], .45)
        self.assertEqual(big["sites"], {"inside": 1})
        self.assertEqual((small["shortfall_s"], small["samples"]), (.15, 0))

    def test_precise_load_keeps_leaf_offset_separate_from_cpu_samples(self):
        load = """\
      8/9       [000] 900.225000000:   100007   mem_load_retired.l3_miss/period=2053,call-graph=no/upp:   00000000000a0010 memcpy+0x10
"""
        raw = self.raw.replace("      8/9       [000] 900.250", load+"      8/9       [000] 900.250")
        raw = raw.replace(": cpu-clock/", ": 10000000  cpu-clock/").replace(
            ": context-switches/", ": 1  context-switches/")
        stats = summarize(self.decode(raw.replace("::compare\n", "::compare+0x56\n")))
        self.assertEqual(stats["load_period"], 100007)
        self.assertEqual(stats["requested_load_period"], 2053)
        self.assertEqual(stats["top_load_locations"], {"memcpy+0x10": 1})
        self.assertEqual(stats["top_sample_locations"], {"kefir::check::environment::kernel::defeq::compare": 1})
        with self.assertRaisesRegex(ValueError, "sampling period"):
            self.decode(raw.replace(load, load + load.replace("2053", "4093")))
        with self.assertRaisesRegex(ValueError, "sampling period"):
            self.decode(raw.replace(load, load + load.replace("100007", "4093")))
        with self.assertRaisesRegex(ValueError, "sampling period"):
            self.decode(raw.replace("100007", ""))
        with self.assertRaisesRegex(ValueError, "unrecognized load"):
            self.decode(raw.replace(",call-graph=no", ""))

    def test_attempt_excludes_preemption_and_matches_thread(self):
        row = self.report["results"][0]
        line = "PROOF_SPAN 9 900150000000 900500000000 Frozen 14 73 403 false test.δ x"
        row["attempts"] = [line]
        data = self.decode(self.raw)
        self.assertEqual(data["attempts"], [
            [150000, 500000, 1, "Frozen", 14, 73, 403, False, 250000, "test.δ x"]])
        item, = summarize(data)["busiest_attempts"]
        self.assertEqual((item["tid"], item["name_id"], item["run_s"]), (9, 14, .25))
        # First 50 ms share one free lane with another running thread.
        # Two 100 ms slices get two spare lanes each. Exclude preemption.
        self.assertEqual(item["shortfall_share_s"], .425)
        for broken in (line.replace(" 9 ", " 10 "), line.replace("900150", "900000"),
                       line.replace("false", "unknown"), line.replace("Frozen", "other")):
            row["attempts"] = [broken]
            with self.assertRaises(ValueError):
                self.decode(self.raw)

    def test_shortfall_ranking_skips_covered_work_and_counts_ready_threads(self):
        trace = Trace(self.report, self.cores, "test")
        trace.threads = [[0, i, "Worker"] for i in range(3)]
        trace.span(0, 0, 1000000, 0)
        trace.span(1, 0, 900000, 4)
        trace.span(2, 0, 900000, -1, "ready")
        trace.attempts = [
            [0, 900000, 1, "Frozen", 11, 0, 10, True, 900000, "covered"],
            [900000, 1000000, 0, "Frozen", 12, 1, 10, True, 100000, "tail"],
        ]
        stats = summarize(trace.data())
        self.assertEqual(stats["busiest_attempts"][0]["declaration"], "covered")
        item, = stats["most_exposed_attempts"]
        self.assertEqual(item["declaration"], "tail")
        self.assertEqual(item["shortfall_share_s"], stats["shortfall_s"])

    def test_worker_windows_preserve_total_gap_and_overlap(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.cases.append(dict(pid=11, start_seconds=.3, seconds=.7, name="other"))
        trace.threads = [[0, 9, "Worker"], [0, 10, "Worker"], [1, 12, "Worker"]]
        trace.span(0, 100000, 500000, 0)
        trace.span(1, 200000, 700000, 1)
        trace.span(2, 300000, 900000, 4)
        stats = summarize(trace.data())
        rows = stats["team_windows"]
        self.assertEqual([r["teams"] for r in rows],
                         [[], ["proof"], ["other", "proof"], ["other"], []])
        self.assertAlmostEqual(sum(r["gap_s"] for r in rows), stats["capacity_gap_s"])
        self.assertEqual(stats["largest_exports"][0]["last_two_finishes_apart_s"], .2)
        tail, = stats["worker_tails"]
        self.assertEqual(tail, dict(name="proof", tid=10, start_s=.5, end_s=.7,
                                    run_s=.2, shortfall_share_s=.1))

    def test_last_worker_only_gets_uncovered_dispatches(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.cases.append(dict(pid=11, start_seconds=0, seconds=1, name="other"))
        trace.threads = [[0, 9, "Worker"], [0, 10, "Worker"], [1, 11, "Main"], [1, 12, "Reader"]]
        trace.span(0, 0, 100000, 1)
        trace.span(1, 0, 250000, 0)
        trace.span(1, 250000, 800000, -1, "sync")
        trace.span(1, 800000, 900000, 4)
        trace.span(2, 100000, 250000, 1)
        trace.span(3, 100000, 250000, -1, "ready")
        stats = summarize(trace.data())
        tail, = stats["worker_tails"]
        self.assertEqual(tail["run_s"], .25)
        self.assertEqual(tail["shortfall_share_s"], .2)
        self.assertFalse(stats["attempt_shares_us"])

    def test_tied_workers_have_no_tail(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.threads = [[0, 9, "Worker"], [0, 10, "Worker"]]
        trace.span(0, 0, 800000, 1)
        trace.span(1, 0, 800000, 0)
        tail, = summarize(trace.data())["worker_tails"]
        self.assertEqual(tail["shortfall_share_s"], 0)
        self.assertEqual(tail["run_s"], 0)

    def test_spare_lane_merges_migrations_and_keeps_gaps_before_surplus(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.threads = [[0, i, "Thread"] for i in range(4)]
        trace.span(0, 0, 200000, 0)
        trace.span(0, 200000, 1000000, 4)
        trace.span(1, 500000, 1000000, 0)
        trace.span(2, 500000, 1000000, 1)
        trace.span(3, 400000, 1000000, -1, "ready")
        gaps = []
        stats = summarize(trace.data(), gap_slices=gaps)
        self.assertEqual(gaps, [[0, 400000, 2, 0], [400000, 500000, 1, 1]])
        self.assertEqual(sum((b - a) * q for a, b, q, _ in gaps), stats["shortfall_s"] * 1e6)
        self.assertEqual(sum((b - a) * r for a, b, _, r in gaps), stats["gap_with_ready_s"] * 1e6)

    def test_wait_evidence(self):
        for symbol, kind in (("io_schedule", "io"), ("futex_wait", "sync"),
                             ("do_nanosleep", "timer"), ("schedule", "wait"),
                             ("__x64_sys_read", "wait")):
            self.assertEqual(wait_reason(["schedule", symbol])[0], kind)
        self.assertEqual(wait_reason([])[0], "wait")

    def test_waits_compete_for_the_same_gap_after_ready_work(self):
        trace = Trace(self.report, self.cores, "Linux perf")
        trace.threads = [[0, i, "Worker"] for i in range(6)]
        trace.span(0, 0, 1000000, 0)
        trace.span(1, 0, 1000000, -1, "ready")
        trace.span(2, 400000, 900000, 1)
        trace.span(3, 0, 300000, -1, "sync", "mutex")
        trace.span(4, 100000, 1000000, -1, "sync", "join")
        trace.span(5, 200000, 800000, -1, "io", "read")
        trace.span(5, 800000, 900000, -1, "timer")
        stats = summarize(trace.data())
        waits = stats["wait_overlap"]
        self.assertEqual(stats["shortfall_s"], .5)
        self.assertEqual(waits["combined_s"], .5)
        sync, io, timer = waits["groups"]
        self.assertEqual((sync["thread_s"], sync["overlap_s"]), (1.2, .5))
        self.assertEqual((io["thread_s"], io["overlap_s"]), (.6, .2))
        self.assertEqual(sync["example"], dict(name="proof", tid=4, site="join",
                                               start_s=.1, end_s=1, exposed_s=.4))
        self.assertEqual(timer["overlap_s"], 0)
        self.assertNotIn("example", timer)

    def test_cpu_collision_names_both_threads_and_exact_intersection(self):
        # One run is fully contained inside the other. The first thread
        # exits after the second one has already left the processor.
        data = self.decode(self.raw)
        data["spans"] = [[0, 10, 0, 0, "run", 0], [10, 60, 1, 0, "run", 0],
                         [20, 35, 0, 0, "run", 0]]
        with self.assertRaisesRegex(ValueError, "CPU 0 at 20 us") as problem:
            summarize(data)
        message = str(problem.exception)
        self.assertIn("15 us in common", message)
        self.assertIn("'proof' Checker TID 9 [10, 60)", message)
        self.assertIn("'proof' Process TID 8 [20, 35)", message)

    def test_reject_incomplete_or_ambiguous_capture(self):
        for broken in (self.raw + "PERF_RECORD_LOST 1\n", self.raw.rsplit("8/8", 1)[0],
                       self.raw.replace("8/9       [001] 900.800", "8/9       [000] 900.800"),
                       self.raw.replace("8/9       [000]", "8/9       [004]"),
                       self.raw.replace("PERF_RECORD_SWITCH IN", "other")):
            with self.assertRaises(ValueError):
                summarize(self.decode(broken))

    def test_exit_cannot_extend_run_across_a_filtered_dispatch(self):
        # Both witnesses round to the exit's display timestamp. Neither
        # the PID filter nor output rounding should hide the missing switch.
        exit_event = "      8/9       [001] 900.800000000: PERF_RECORD_EXIT"
        other = ("     77/78      [001] 900.799999800: PERF_RECORD_SWITCH IN\n"
                 "     77/78      [001] 900.799999950: PERF_RECORD_SWITCH OUT\n")
        with self.assertRaisesRegex(ValueError, "logical CPU 1") as problem:
            self.decode(self.raw.replace(exit_event, other + exit_event))
        message = str(problem.exception)
        self.assertIn("'proof' Checker TID 9", message)
        self.assertIn("TID 78 dispatched at 799999800 ns", message)
        self.assertIn("EXIT at 800000000 ns", message)

    def test_exit_may_coincide_with_next_dispatch(self):
        exit_event = "      8/9       [001] 900.800000000: PERF_RECORD_EXIT"
        other = "     77/78      [001] 900.800000000: PERF_RECORD_SWITCH IN\n"
        self.assertEqual(self.decode(self.raw.replace(exit_event, other + exit_event)),
                         self.decode(self.raw))

    def test_report_first_of_two_intervening_dispatches_before_exit(self):
        other = """\
      8/8       [001] 900.500000000: PERF_RECORD_SWITCH IN
      8/8       [001] 900.600000000: PERF_RECORD_SWITCH OUT preempt
     77/78      [001] 900.610000000: PERF_RECORD_SWITCH IN
     77/78      [001] 900.650000000: PERF_RECORD_SWITCH OUT
"""
        exit_event = "      8/9       [001] 900.800000000: PERF_RECORD_EXIT"
        with self.assertRaisesRegex(ValueError, "TID 8 dispatched at 500000000 ns"):
            self.decode(self.raw.replace(exit_event, other + exit_event))

    def test_exit_subject_must_match_live_thread(self):
        for event in (self.raw.replace("EXIT(8:9)", "EXIT(8:8)"),
                      self.raw.replace("8/9       [001] 900.800", "7/6       [001] 900.800")):
            with self.assertRaisesRegex(ValueError, "ambiguous perf EXIT"):
                self.decode(event)

    def test_windows_wakeup_separates_ready_delay(self):
        info = dict(name="proof", checker_sha256="image", target=[30, 100, 1100], switches=3)
        raw = """\
QPC 1000
C 0 3
P 30 100 1100
I 100 42 0 0 0
O 200 42 0 5 29
R 300 42 3 0 0
I 450 42 3 0 0
O 500 42 3 5 9
I 750 42 0 0 0
O 1100 42 0 4 0
complete
"""
        stats = summarize(windows(info, StringIO(raw)).data())
        self.assertEqual(stats["thread_seconds"]["Thread"],
                         dict(run=.5, sync=.1, ready=.15, io=.25))
        self.assertEqual(stats["wait_overlap"]["combined_s"], .35)
        for broken in (raw.replace("complete", ""), raw.replace("P 30", "P 31"),
                       raw.replace("O 500 42 3", "O 500 42 0")):
            with self.assertRaises(ValueError):
                windows(info, StringIO(broken))


if __name__ == "__main__":
    unittest.main()
