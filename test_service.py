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
