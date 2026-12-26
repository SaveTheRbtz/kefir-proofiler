# SPDX-License-Identifier: Apache-2.0
"""One opt-in exception to strict Linux switch accounting."""
from contextlib import redirect_stdout
import csv
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from account import account
from budget import budget
from proofiler import compare, coverage, read_timeline
from prooftrace import Trace, classify_samples, linux, render, summarize


class BoundExits(unittest.TestCase):
    raw = """\
8/8 [000] 900.000000000: PERF_RECORD_COMM exec: kefir:8/8
8/8 [000] 900.010000000: PERF_RECORD_FORK(8:9):(8:8)
8/8 [000] 900.020000000: cpu-clock:
8/9 [001] 900.100000001: PERF_RECORD_SWITCH IN
8/9 [001] 900.200000000: cpu-clock:
\t1234 kefir::check
77/78 [001] 900.250000000: PERF_RECORD_SWITCH IN
8/8 [000] 900.260000000: cpu-clock:
8/9 [001] 900.300000499: PERF_RECORD_EXIT(8:9):(7:7)
8/8 [000] 900.400000000: cpu-clock:
8/8 [000] 901.000000000: PERF_RECORD_EXIT(8:8):(7:7)
"""

    def decode(self, raw, *, enabled=True, markers=False):
        report = dict(elapsed_seconds=1, checker_sha256="image", results=[
            dict(pid=8, start_seconds=0, seconds=1, name="proof", attempts=markers),
        ])
        return linux(Trace(report, [["Core", [0, 1]]], "Linux"), 900, StringIO(raw),
                     bound_exits=enabled)

    def test_strict_by_default_and_no_change_on_a_clean_trace(self):
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.decode(self.raw, enabled=False)
        clean = self.raw.replace("77/78 [001]", "77/78 [002]")
        self.assertEqual(self.decode(clean).data(), self.decode(clean, enabled=False).data())

    def test_launcher_exec_preserves_one_dispatch(self):
        clean = self.raw.replace("77/78 [001]", "77/78 [002]")
        start, rest = clean.split("\n", 1)
        launch = start.replace("kefir", "nice")
        checker = start.replace("900.000", "900.005")
        for enabled in (False, True):
            self.assertEqual(self.decode(clean, enabled=enabled).data(),
                             self.decode("\n".join((launch, checker, rest)), enabled=enabled).data())
            for invalid in (checker.replace("[000]", "[001]"),
                            "8/8 [000] 900.003000000: PERF_RECORD_SWITCH OUT preempt\n" + checker,
                            "77/78 [000] 900.003000000: PERF_RECORD_SWITCH IN\n" + checker,
                            "8/8 [000] 900.003000000: PERF_RECORD_FORK(8:10):(8:8)\n" + checker):
                with self.subTest(invalid=invalid, enabled=enabled), self.assertRaisesRegex(
                        ValueError, "single active leader"):
                    self.decode("\n".join((launch, invalid, rest)), enabled=enabled)

    def test_exclude_the_entire_tail_even_before_the_witness(self):
        data = self.decode(self.raw).data()
        bounds = data["exit_bounds"]
        self.assertEqual(bounds["censored_cpu_upper_ns"], 200_000_498)
        self.assertEqual(bounds["observed_cpu_ns"], 10**9)
        self.assertEqual(bounds["observed_by_cpu_ns"], {"0": 10**9, "1": 0})
        self.assertEqual(bounds["capacity_gap_ns"], [799_999_502, 10**9])
        self.assertEqual(bounds["shortfall_ns"], bounds["capacity_gap_ns"])
        self.assertEqual(bounds["intervals"][0]["conflict_tid"], 78)
        self.assertEqual([span for span in data["spans"] if span[4] == "run"],
                         [[0, 1_000_000, 0, 0, "run", 0]])
        self.assertEqual([span[:5] for span in data["spans"] if span[4] == "unknown"],
                         [[100_000, 300_000, 1, -1, "unknown"]])
        classify_samples(data)
        self.assertEqual([p[5] for p in data["samples"]],
                         ["shortfall", "unknown", "unknown", "shortfall"])

    def test_sub_microsecond_tail_marks_the_entire_rounded_sample_bin(self):
        raw = (self.raw.replace("200000000", "100000002").replace("250000000", "100000003")
               .replace("260000000", "100000004").replace("300000499", "100000005"))
        data = self.decode(raw).data()
        self.assertEqual(data["exit_bounds"]["censored_cpu_upper_ns"], 4)
        self.assertEqual(data["exit_bounds"]["capacity_gap_ns"], [999_999_996, 10**9])
        classify_samples(data)
        self.assertEqual([p[5] for p in data["samples"] if p[0] == 100_000],
                         ["unknown", "unknown"])

    def test_simultaneous_tails_are_summed_per_thread(self):
        raw = self.raw.replace("77/78", """\
8/8 [000] 900.210000000: PERF_RECORD_FORK(8:10):(8:8)
8/10 [001] 900.220000000: PERF_RECORD_SWITCH IN
77/78""").replace("8/9 [001] 900.300", """\
8/10 [001] 900.280000000: PERF_RECORD_EXIT(8:10):(7:7)
8/9 [001] 900.300""")
        bounds = self.decode(raw).data()["exit_bounds"]
        self.assertEqual(bounds["censored_cpu_upper_ns"], 200_000_498 + 60_000_000)
        # The process occupies CPU 0 throughout. Both unknown threads
        # together can only cover CPU 1 during the overlap.
        self.assertEqual(bounds["capacity_gap_ns"], [799_999_502, 10**9])
        self.assertEqual(bounds["shortfall_ns"], bounds["capacity_gap_ns"])
        self.assertEqual([i["conflict_tid"] for i in bounds["intervals"]], [10, 78])

    def test_preemption_covers_runnable_demand_but_leaves_a_cpu_free(self):
        raw = self.raw.replace("8/9 [001] 900.200", """\
8/8 [000] 900.120000001: PERF_RECORD_SWITCH OUT preempt
8/8 [000] 900.160000003: PERF_RECORD_SWITCH IN
8/9 [001] 900.200""")
        bounds = self.decode(raw).data()["exit_bounds"]
        self.assertEqual(bounds["capacity_gap_ns"], [839_999_504, 1_040_000_002])
        self.assertEqual(bounds["shortfall_ns"], [799_999_502, 10**9])

    def test_changed_cpu_names_the_run_and_both_raw_endpoints(self):
        raw = self.raw.replace("77/78 [001]", "77/78 [002]").replace(
            "8/9 [001] 900.300", "8/9 [000] 900.300")
        for record, label in (("EXIT(8:9):(7:7)", "EXIT"), ("SWITCH OUT preempt", "SWITCH OUT")):
            for enabled in (False, True):
                with self.subTest(record=record, enabled=enabled), self.assertRaisesRegex(
                        ValueError, "CPU changed without a switch") as problem:
                    self.decode(raw.replace("EXIT(8:9):(7:7)", record), enabled=enabled).data()
                message = str(problem.exception)
                self.assertIn("'proof' Checker TID 9", message)
                self.assertIn("logical CPU 1 at 100000001 ns", message)
                self.assertIn(f"{label} was on CPU 0 at 300000499 ns", message)
                self.assertIn("200000498 ns later", message)

    def test_no_other_uncertainty_is_accepted(self):
        for old, new in (
            ("77/78 [001]", "77/78 [000]"),  # exec through EXIT
            ("77/78 [001]", "77/9 [001]"),  # same live TID, different PID
            ("8/9 [001] 900.200", "8/9 [000] 900.200"),
            ("8/9 [001] 900.200", "8/9 [001] 900.050"),
            ("250000000: PERF_RECORD_SWITCH IN", "250000000: PERF_RECORD_COMM exec: x"),
            ("250000000: PERF_RECORD_SWITCH IN", "250000000: PERF_RECORD_SWITCH INVALID"),
            ("250000000", "100000001"),
            ("250000000", "300000500"),
            ("EXIT(8:9)", "EXIT(8:8)"),
            ("EXIT(8:9)", "EXIT"),
            ("EXIT(8:9)", "EXIT(8:9)garbage"),
            ("EXIT(8:9)", "SWITCH OUT"),
            ("EXIT(8:9)", "LOST"),
            ("EXIT(8:9)", "unknown"),
            ("8/9 [001] 900.300", "8/9 [000] 900.300"),
            ("8/9 [001] 900.200000000: cpu-clock:", "8/9 [001] 900.200000000: context-switches:"),
            ("8/8 [000] 900.260", "8/9 [001] 900.260"),
            ("8/8 [000] 900.400", "8/9 [001] 900.400"),
        ):
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                self.decode(self.raw.replace(old, new)).data()
        with self.assertRaisesRegex(ValueError, "proof marker"):
            self.decode(self.raw, markers=True)

    def test_fork_by_interrupted_thread_is_additional_evidence(self):
        raw = self.raw.replace("8/8 [000] 900.260000000: cpu-clock:",
                               "8/9 [001] 900.260000000: PERF_RECORD_FORK(8:10):(8:9)")
        raw = raw.replace("8/8 [000] 900.400", """\
8/10 [001] 900.320000000: PERF_RECORD_SWITCH IN
8/10 [001] 900.350000000: PERF_RECORD_EXIT(8:10):(7:7)
8/8 [000] 900.400""")
        with self.assertRaisesRegex(ValueError, "additional event"):
            self.decode(raw)

    def test_round_trip_and_reject_derived_cpu_estimates(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with patch("prooftrace.read_linux", return_value=self.decode(self.raw)) as read:
                stats = render(directory, bound_exits=True)
            read.assert_called_once_with(directory, inline=False, bound_exits=True, parser_thread=None)
            self.assertEqual(json.loads((directory / "summary.json").read_text()), stats)
            page = directory / "timeline.html"
            data = read_timeline(page)
            self.assertEqual(data["exit_bounds"], stats["exit_bounds"])
            self.assertIn("Time outside the checker", page.read_text())
            self.assertNotIn("gap_slices", data)
            self.assertNotIn("scheduled_s", stats)
            self.assertNotIn("shortfall_s", stats)
            self.assertEqual(stats["samples_by_occupancy"]["samples"]["unknown"]["count"], 2)
            coverage(page, ["kefir"], StringIO())
            with self.assertRaisesRegex(ValueError, "censored"):
                summarize(data, gap_slices=[])
            with self.assertRaisesRegex(ValueError, "censored"):
                account(data, ["kefir"], StringIO())
            with self.assertRaisesRegex(ValueError, "censored"):
                budget(data, 60, 2, None, StringIO())
            with self.assertRaisesRegex(ValueError, "censored"):
                compare(directory, directory)
            (directory / "windows.json").touch()
            with self.assertRaisesRegex(ValueError, "Linux"):
                render(directory, bound_exits=True)

    def test_account_needs_complete_workers_only_when_requested(self):
        data = self.decode(self.raw).data()
        # Another export reuses the censored checker's TID for a worker.
        tail = data["exit_bounds"]["intervals"][0]
        data["cases"].append(["other", 88, 0, 1000000, False])
        worker = len(data["threads"])
        data["threads"].append([1, tail["tid"], "Worker"])
        data["spans"].append([400000, 900000, worker, 1, "run", 0])
        data["samples"].append([500000, worker, 1, 0, 0, 0])
        with self.assertRaisesRegex(ValueError, "censored"):
            account(data, ["kefir"], StringIO())
        out = StringIO()
        account(data, ["kefir"], out, bound_exits=True)
        control = StringIO()
        complete = {k: v for k, v in data.items() if k != "exit_bounds"}
        account(complete, ["kefir"], control)
        self.assertEqual(out.getvalue(), control.getvalue())
        self.assertIn("0.500000", out.getvalue())
        data["threads"][tail["thread"]][2] = "Parser"
        parsers = StringIO()
        account(data, ["kefir"], parsers, bound_exits=True)
        self.assertEqual(parsers.getvalue(), control.getvalue())

        intervals = data["exit_bounds"]["intervals"]
        for bad in ({}, dict(tail, thread=-1), dict(tail, thread=worker),
                    dict(tail, thread=worker, name="other", pid=88)):
            intervals.append(bad)
            out = StringIO()
            with self.assertRaisesRegex(ValueError, "censored"):
                account(data, ["kefir"], out, bound_exits=True)
            self.assertEqual(out.getvalue(), "")
            intervals.pop()

    def test_account_can_bound_a_missing_worker_exit(self):
        data = self.decode(self.raw).data()
        tail = data["exit_bounds"]["intervals"][0]
        worker = tail["thread"]
        data["threads"][worker][2] = "Worker"
        with self.assertRaisesRegex(ValueError, "censored Worker"):
            account(data, ["kefir"], StringIO(), bound_exits=True)

        def rows():
            out = StringIO()
            account(data, ["kefir"], out, bound_workers=True)
            return list(csv.DictReader(StringIO(out.getvalue())))

        # Initially the only worker sample belongs to the unknown tail.
        a = rows()
        self.assertEqual(len(a), 6)
        for r in a:
            self.assertEqual(r["samples"], "0")
            self.assertEqual(r["fraction"], "")
            self.assertEqual((float(r["fraction_min"]), float(r["fraction_max"])), (0, 1))
            self.assertEqual(int(r["unknown_worker_ns"]), 200_000_498)

        data["spans"].append([50000, 100000, worker, 1, "run", 0])
        data["samples"].append([99999, worker, 1, 0, 0, 0])
        data["samples"].append([100000, worker, 1, 0, 0, 0])
        r = rows()
        for match, miss in [(r[0], r[1]), (r[3], r[4])]:
            self.assertEqual(match["samples"], "0")
            self.assertEqual(miss["samples"], "1")
            self.assertAlmostEqual(float(match["fraction_max"]), 200000498 / 250000498)
            self.assertAlmostEqual(float(miss["fraction_min"]), 50000000 / 250000498)
            self.assertEqual(float(miss["fraction_max"]), 1)
        data["spans"][-1][1] += 1
        with self.assertRaisesRegex(ValueError, "overlaps"):
            rows()
        data["spans"].pop()
        data["exit_bounds"]["intervals"].append(tail)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            rows()
        data["exit_bounds"]["intervals"].pop()
        tail["end_ns"] += 1
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            rows()

    def test_account_groups_missing_worker_time_by_export(self):
        data = self.decode(self.raw).data()
        bounds = data["exit_bounds"]
        tail = bounds["intervals"][0]
        data["threads"][tail["thread"]][2] = "Worker"
        data["cases"].append(["other", 88, 0, 1000000, False])
        worker = len(data["threads"])
        data["threads"].append([1, tail["tid"], "Worker"])
        data["spans"].append([0, 500000, worker, 1, "run", 0])
        bounds["intervals"].append(dict(tail, thread=worker, name="other", pid=88,
                                         start_ns=500000000, end_ns=500000300))
        bounds["censored_cpu_upper_ns"] += 300
        out = StringIO()
        account(data, ["kefir"], out, bound_workers=True)
        rows = {r["export"]: r for r in csv.DictReader(StringIO(out.getvalue()))
                if r["region"] == "[unsampled]"}
        self.assertEqual({k: int(v["unknown_worker_ns"]) for k, v in rows.items()},
                         {"": 200000798, "proof": 200000498, "other": 300})
        self.assertEqual(float(rows["other"]["worker_cpu_s"]), 0.5)
        self.assertAlmostEqual(float(rows[""]["fraction_min"]), 500000000 / 700000798)

    def test_budget_bounds_only_nonworker_service(self):
        data = self.decode(self.raw).data()
        bounds = data["exit_bounds"]
        # A different worker lifetime with the same TID as the missing exit.
        tail = bounds["intervals"][0]
        data["cases"].append(["other", 88, 0, 1000000, False])
        worker = len(data["threads"])
        data["threads"].append([1, tail["tid"], "Worker"])
        data["spans"].append([400000, 900000, worker, 1, "run", 0])
        data["samples"].append([500000, worker, 1, 0, 0, 0])
        # Only 120 ms of missing CPU time could fit in free lanes.
        bounds["capacity_gap_ns"] = [1380000000, 1500000000]

        def project(**kwargs):
            out = StringIO()
            budget(data, 1, 2, None, out, **kwargs)
            return {r["constraint"]: r for r in csv.DictReader(StringIO(out.getvalue()))}

        with self.assertRaisesRegex(ValueError, "censored"):
            project()
        rows = project(bound_exits=True)
        low, high = rows["capacity lower"], rows["capacity upper"]
        self.assertAlmostEqual(float(high["modeled_s"]) - float(low["modeled_s"]), .06)
        self.assertEqual(low["eligible_s"], high["eligible_s"])
        self.assertEqual(float(rows["same gaps"]["modeled_s"]), .875)
        limits = project(bound_exits=True, worker_calls={"other": [(1., 100)]})
        self.assertEqual(float(limits["capacity lower"]["ns_per_call"])
                         - float(limits["capacity upper"]["ns_per_call"]), 1200000)

        del data["exit_bounds"]
        self.assertEqual(project(), project(bound_exits=True))
        self.assertEqual(project()["same gaps"], rows["same gaps"])
        data["exit_bounds"] = bounds
        for bad in (None, [1], [-1, 1], [2, 1], [0, 10**9], [0, True]):
            bounds["capacity_gap_ns"] = bad
            with self.assertRaisesRegex(ValueError, "capacity bounds"):
                project(bound_exits=True)
        bounds["capacity_gap_ns"] = [0, 1]
        data["threads"][tail["thread"]][2] = "Worker"
        with self.assertRaisesRegex(ValueError, "censored Worker"):
            project(bound_exits=True)

    def test_compare_missing_exits_keeps_bounds_and_validates_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, last = root / "old #1", root / "new"
            page = root / "pair.html"
            for d in (first, last):
                d.mkdir()
                with patch("prooftrace.read_linux", return_value=self.decode(self.raw)):
                    render(d, bound_exits=True)
                (d / "cores.json").write_text('[["Core",[0,1]]]')
                report = dict(arena="same", checker_sha256="image",
                              results=[dict(name="proof", outcome="accept")])
                (d / "arena.json").write_text(json.dumps(report))
            with redirect_stdout(StringIO()) as log:
                compare(first, last, bound_exits=True, html=page)
                with self.assertRaises(FileExistsError):
                    compare(first, last, bound_exits=True, html=page)
            text = page.read_text(encoding="utf8")
            self.assertIn("old%20%231/timeline.html", text)
            self.assertIn("[-0.200000498, +0.200000498]", text)
            self.assertIn("[0.000000000, 0.200000498]", log.getvalue())
            self.assertNotIn("Largest unfilled gaps", text)

            clean = self.raw.replace("77/78 [001]", "77/78 [002]")
            with patch("prooftrace.read_linux", return_value=self.decode(clean)):
                render(first)
            with redirect_stdout(StringIO()) as log:
                compare(first, last, bound_exits=True)
                compare(last, first, bound_exits=True)
            self.assertIn("[-0.000000498, +0.200000000]", log.getvalue())
            self.assertIn("[-0.200000000, +0.000000498]", log.getvalue())

            bad = root / "bad.html"
            report["results"][0]["outcome"] = "reject"
            (last / "arena.json").write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError, "different inputs"):
                compare(first, last, html=bad, bound_exits=True)
            self.assertFalse(bad.exists())
