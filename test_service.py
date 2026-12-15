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
