# SPDX-License-Identifier: Apache-2.0
"""Address rebasing and sample preservation across checker processes."""
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from inline import Inlines, segments, symbolize
from prooftrace import Trace, attach_paths, classify_samples, linux, render, summarize


class InlineTest(unittest.TestCase):
    def test_inline_requires_linux_lbr(self):
        with TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, "Linux LBR"):
            render(Path(folder), inline=True)

    @patch("inline.subprocess.run")
    def test_unaligned_program_header_and_no_paths(self, run):
        run.return_value.stdout = """
  LOAD 0x100 0x100 0x100 0xff 0xff R   0x1000
  LOAD 0x1230 0x2230 0x2230 0x200 0x400 R E 0x1000
"""
        self.assertEqual(list(segments("binary")), [(0x1230, 0x1430, 0x1000)])
        run.side_effect = [
            Mock(stdout="0x37\nname1\n/path/to/file:2\nname2\nfile:4\n\n"),
            Mock(stdout="kefir::read::h1234567890abcdef\nkefir::check\n"),
            Mock(stdout="0x51\nname1\n/path/to/file:2\n\n"),
        ]
        self.assertEqual(dict(symbolize("binary", [55])), {55: ["kefir::read", "kefir::check"]})
        self.assertEqual(run.call_args.kwargs["input"], "name1\nname2\n")
        with self.assertRaises(ValueError):
            dict(symbolize("binary", [55]))

    @patch("inline.symbolize")
    @patch("inline.segments", return_value=[(0x1230, 0x1430, 0x1000)])
    def test_two_slides_and_foreign_leaf(self, _, resolver):
        source = Path("checker").resolve()
        report = dict(elapsed_seconds=1, checker_sha256="image", results=[
            dict(pid=i, start_seconds=0, seconds=0.5, name=f"proof-{i}") for i in (9, 10)
        ])
        cores = [["core0", [0]], ["core1", [1]]]
        raw = ""
        for i, pid in enumerate((9, 10)):
            addr = 0x4000 * (1 + i)
            prefix = f"{pid}/{pid} [{i:03}]"
            raw += f"""{prefix} 1.000000000: PERF_RECORD_COMM exec: kefir:{pid}/{pid}
{prefix} 1.000001000: PERF_RECORD_MMAP2 {pid}/{pid}: [{addr:#x}(0x1000) @ 0x1000 <abc>]: r-xp {source}
{prefix} 1.000002000: PERF_RECORD_MMAP2 {pid}/{pid}: [0x10000(0x1000) @ 0x1000 <def>]: r-xp {source}.other
{prefix} 1.100000000: 13 cycles/period=13,call-graph=lbr/u:
\t{addr+0x230:x} kefir::check+0x10
\t{addr+0x256:x} kefir::caller+0x22
{prefix} 1.200000000: 13 cycles/period=13,call-graph=lbr/u:
\t10230 [unknown]
\t{addr+0x240:x} kefir::outside
{prefix} 1.500000000: PERF_RECORD_EXIT({pid}:{pid}):(7:7)
"""
        resolver.return_value = {0x2230: ["kefir::read", "kefir::check"],
                                 0x2240: ["??"], 0x2256: ["kefir::nested", "kefir::caller"]}
        trace = linux(Trace(report, cores, "Linux perf"), 1, StringIO(raw), inlines=Inlines(source))
        resolver.assert_called_once_with(source, [0x2230, 0x2240, 0x2256])
        data = trace.data()
        data["gap_slices"] = []
        stats = summarize(data, gap_slices=data["gap_slices"])
        self.assertEqual(stats["top_sample_locations"], {"kefir::read": 2, "[unknown]": 2})
        self.assertEqual(stats["top_functions"], {"kefir::check": 2, "[unknown]": 2})
        classify_samples(data)
        counts = attach_paths(data, trace.paths)
        self.assertEqual(counts["matched"], 4)
        self.assertEqual(counts["callers"], {"kefir::check": 2, "kefir::nested": 2,
                                           "kefir::caller": 2, "kefir::outside": 2})
        self.assertEqual(data["samples"][0][6], data["functions"][0][6])
        default = linux(Trace(report, cores, "Linux perf"), 1, StringIO(raw)).data()
        self.assertEqual(default["spans"], data["spans"])
        self.assertEqual([(*p[:4], data["details"][p[4]]) for p in data["functions"]],
                         [(*p[:4], default["details"][p[4]]) for p in default["samples"]])

    @patch("inline.segments", return_value=[])
    def test_foreign_ip_is_not_a_checker_address(self, _):
        frames = Inlines(Path("checker"))
        frames.stack(5, [("0", "[unknown]")], ["[unknown]"])
        with self.assertRaisesRegex(ValueError, "no LBR addresses"):
            frames.expand(None)
