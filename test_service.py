# SPDX-License-Identifier: Apache-2.0
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import service


class ServiceTests(unittest.TestCase):
    def setUp(self):
        base = TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.path = Path(base.name) / "samples.json"
        self.data = [[40, 90.0, 70, 120], [41, 92.0, 70, 250], [44, 93.0, 120, 55]]
        self.path.write_text(json.dumps(self.data))

    def test_irregular_intervals_keep_their_real_weight(self):
        self.assertEqual(service.intervals(self.path),
                         [[0, 1, 2, 70, 70, 120, 250, 250], [1, 4, 1, 70, 120, 250, 55, 250]])
        html = self.path.with_suffix(".html")
        with redirect_stdout(io.StringIO()) as receipt:
            service.write(self.path, 4, html)
        self.assertIn("0.750 of 4 logical CPUs", receipt.getvalue())
        self.assertNotIn("/*PROCESS_DATA*/", html.read_text(encoding="utf-8"))
        self.assertIn("[4,[[0,1,2.0,70,70,120,250,250]", html.read_text(encoding="utf-8"))

    def test_comparison_weights_elapsed_time_and_includes_the_threshold(self):
        rows = service.intervals(self.path)
        self.assertEqual(service.usage(rows, 4, (25, 50, 75)),
                         dict(elapsed=4, cpu=3, peak=250, busy={25: 1, 50: 1, 75: 0}))
        other = self.path.with_name("reference.json")
        other.write_text(json.dumps([[0, 0, 0, 41], [3, 9, 275, 53]]))
        html = self.path.with_suffix(".html")
        with redirect_stdout(io.StringIO()):
            service.write(self.path, 4, html, compare=other)
        page = html.read_text(encoding="utf-8")
        raw = page.split("const comparison=", 1)[1].split(";", 1)[0]
        first, second = json.loads(raw)
        self.assertEqual(first["busy"]["50"], 1)
        self.assertEqual(second, dict(elapsed=3, cpu=9, peak=53,
                                      busy={"25": 3, "50": 3, "75": 3, "90": 0}))
        self.assertNotIn("reference.json", page)

    def test_invalid_comparison_leaves_output_untouched(self):
        html = self.path.with_suffix(".html")
        html.write_text("keep")
        malformed = self.path.with_name("bad.json")
        malformed.write_text("[]")
        for reference in (html, malformed):
            with self.assertRaises(ValueError):
                service.write(self.path, 4, html, compare=reference)
            self.assertEqual(html.read_text(), "keep")

    def test_shortfall_counts_time_and_deducts_busy_intervals(self):
        rows = [[0, 1, 12], [1, 4, 2], [4, 5, 5], [5, 7, 0], [7, 8, 8]]
        self.assertEqual(service.largest_shortfall(rows, 4), [1, 4, 17])
        self.assertEqual(service.largest_shortfall(rows, 1), [3, 4, 2])
        self.assertIsNone(service.largest_shortfall(rows[:3], 0.5))
        self.assertIsNone(service.largest_shortfall([[0, 2, 4]], 2))

    def test_shortfall_matches_every_window_on_short_traces(self):
        from itertools import product
        for usage in product((0, 1, 3), repeat=5):
            rows = [[i, i + 1, used] for i, used in enumerate(usage)]
            windows = [(j - i - sum(usage[i:j]), i, j)
                       for i in range(5) for j in range(i + 1, 6)]
            best = max(w[0] for w in windows)
            got = service.largest_shortfall(rows, 1)
            if best <= 0:
                self.assertIsNone(got)
            else:
                a, b, gap = got
                self.assertEqual(gap, best)
                self.assertIn((gap, a, b), windows)

    def test_no_partial_plot_on_reset_or_bad_data(self):
        for bad in ([39, 99, 80, 4], [40, 99, 80, 4], [41, 88, 80, 4], [41, 99, 66, 4],
                    [42, 99, 80, 0], [42, float("inf"), 80, 1], [1], "</script>"):
            with self.subTest(point=bad):
                self.path.write_text(json.dumps([self.data[0], bad]))
                with self.assertRaises(ValueError):
                    service.intervals(self.path)

    def test_grouped_data_preserves_peaks_and_checks_boundaries(self):
        p = self.path.with_suffix(".csv")
        rows = ("start_s,elapsed_s,cpu_s,read_start,read_end,working_set_start_bytes,"
                "working_set_end_bytes,peak_working_set_bytes\n"
                "0,1.00004,2,70,70,120,250,290\n1,3,1,70,120,250,55,250\n")
        p.write_text(rows)
        self.assertEqual(service.intervals(p)[0][-1], 290)
        for bad in ("1,3,1,71,120,250,55,250", "2,3,1,70,120,250,55,250", "1,3,1,70,120,250,55,110"):
            p.write_text(rows.replace("1,3,1,70,120,250,55,250", bad))
            with self.assertRaises(ValueError):
                service.intervals(p)

    def test_no_output_over_input(self):
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            service.write(self.path, 4, self.path)
        self.assertEqual(original, self.path.read_bytes())

    def test_pauses_do_not_bridge_even_a_one_byte_read(self):
        self.data += [[45, 94, 120, 90], [49, 96, 120, 60],
                      [50, 96, 121, 60], [52, 97, 121, 22]]
        self.path.write_text(json.dumps(self.data))
        rows = service.intervals(self.path)
        self.assertEqual(service.pause_rows(rows, 4, "total"), [
            [0, 1, "70 B read", 0, 1, 1, 2, 250, 2],
            [4, 9, "120 B read", 2, 4, 5, 3, 90, 17],
            [10, 12, "121 B read", 5, 6, 2, 1, 60, 7],
        ])
        ranked = service.pause_rows(rows, 4, "from-end")
        self.assertEqual([r[2] for r in ranked], ["51 B to last sample", "1 B to last sample",
                                                  "0 B to last sample"])
        self.assertEqual(service.pause_rows(rows[1:2], 4, "total"), [])

    def test_read_pause_report_keeps_the_grouped_peak(self):
        rows = [[1, 3, 1, 17, 17, 100, 150, 300]]
        self.assertEqual(service.pause_rows(rows, 4, "total")[0][7], 300)
        html = self.path.with_suffix(".html")
        with redirect_stdout(io.StringIO()):
            service.write(self.path, 4, html, read_pauses="from-end")
        page = html.read_text()
        self.assertIn("50 B to last sample", page)
        self.assertNotIn("/*READ_PAUSES*/", page)

    def test_phase_rows_count_only_complete_intervals(self):
        phases = self.path.with_suffix(".csv")
        phases.write_text('start_s,end_s,label\n0,1,"a,b"\n1,2,short\n2,4,tail\n')
        rows = service.intervals(self.path)
        self.assertEqual(service.phase_rows(phases, rows, 4), [
            [0, 1, "a,b", 0, 1, 1, 2, 250, 2],
            [1, 2, "short", 1, 1, 0, 0, 0, None],
            [2, 4, "tail", 2, 2, 0, 0, 0, None]])
        phases.write_text("start_s,end_s,label\n0,4,all\n")
        self.assertEqual(service.phase_rows(phases, rows, 4),
                         [[0, 4, "all", 0, 2, 4, 3, 250, 13]])
        phases.write_text("start_s,end_s,label\n0,1,first\n1,4,last\n")
        self.assertEqual(service.phase_rows(phases, rows, 1)[0][-1], 0)
        self.assertEqual(service.phase_rows(phases, rows, 1)[1][-1], 2)

    def test_phase_errors_preserve_output(self):
        path, html = self.path.with_suffix(".csv"), self.path.with_suffix(".html")
        html.write_text("keep")
        for value in ("", "0,0,label", "0,1", "1,nan,b", "-1,0,a", "0,2,a,b",
                      "0,2, ", "1,2,a\n0,1,b", "0,2,a\n1,3,b", "0,5,a", '0,2,"'):
            with self.subTest(value=value):
                path.write_text(f"start_s,end_s,label\n{value}\n")
                with self.assertRaises(ValueError):
                    service.write(self.path, 4, html, phases=path)
        path.write_text("start_s,elapsed_s,label\n0,2,a\n")
        for bad in [path, html]:
            with self.assertRaises(ValueError):
                service.write(self.path, 4, html, phases=bad)
        self.assertEqual(html.read_text(), "keep")

    def test_combined_capture_and_phase_strings_stay_data(self):
        path, html = self.path.with_suffix(".csv"), self.path.with_suffix(".html")
        path.write_text("start_s,end_s,label\n0,4,</script>/*PROCESS_DATA*/\n")
        with redirect_stdout(io.StringIO()):
            service.write(self.path, 4, html, phases=path, symbols=["/*PHASE_DATA*/"],
                          captures=[(1, Path("first"))], load=lambda _: self.profile())
        page = html.read_text()
        self.assertIn(r'"\u003c/script>/*PROCESS_DATA*/"', page)
        self.assertIn('"/*PHASE_DATA*/"', page)
        self.assertEqual(page.count("</script>"), 1)

    def profile(self, **replacement):
        return dict({"source": "Windows ETW (live)", "cases": [["Live", 51]],
                     "binary": "a" * 64, "cores": [["c", [0, 1, 2, 3]]],
                     "duration": 500_000,
                     "spans": [[0, 500_000, 0, 0, "run", 0], [0, 500_000, 1, 1, "run", 0],
                               [0, 50_000, 2, -1, "ready", 0]],
                     "details": ["f", "outer", "other"],
                     "samples": [[1, 0, 1, "", 0, "", [1, 0, 1]], [9, 1, 1, "", 2, ""]]},
                    **replacement)

    def test_visible_stack_coverage_and_scheduler_time(self):
        html = self.path.with_suffix(".html")
        captures = [(2, Path("later")), (0.5, Path("earlier"))]
        with redirect_stdout(io.StringIO()):
            service.write(self.path, 4, html, captures=captures,
                          symbols=["outer", "f", "</script>"],
                          load=lambda p: self.profile() if p.name == "earlier" else self.profile(
                              source="Windows ETW (live) · includes sample-bounded runs"))
        text = html.read_text()
        self.assertIn("[[0.5,1.0,2.0,0.1,2,1,false,1,1,0],[2,2.5,2.0,0.1,2,1,true,1,1,0]]", text)
        self.assertIn(r'"\u003c/script>"', text)
        self.assertNotIn("later", text)

    def test_mismatched_captures_and_offsets_are_rejected(self):
        html = self.path.with_suffix(".html")
        a, b = Path("a"), Path("b")
        for start, changes in [(0.99, {}), (3.51, {}), (-1, {}), (float("nan"), {}),
                               (2, dict(cores=[])), (2, dict(cases=[["Live", 56]])),
                               (2, dict(source="Linux")), (2, dict(binary="b" * 64))]:
            with self.subTest(start=start, changes=changes), self.assertRaises(ValueError):
                service.write(self.path, 4, html, captures=[(0.5, a), (start, b)],
                              load=lambda path: self.profile(**changes if path == b else {}))
        with self.assertRaises(ValueError):
            service.write(self.path, 4, html, captures=[(0, html)], load=lambda _: self.profile())
        with self.assertRaises(ValueError):
            service.write(self.path, 4, html, symbols=["f"])
        for read in (None, lambda _: {}, lambda _: self.profile(samples=[])):
            with self.assertRaises(ValueError):
                service.write(self.path, 4, html, captures=[(0, a)], symbols=["f"], load=read)
        self.assertFalse(html.exists())
