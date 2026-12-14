# SPDX-License-Identifier: Apache-2.0
"""Resolve inlined LBR sites once per address, across all checker processes."""
from pathlib import Path
import re
import subprocess
import sys


MAPPING = re.compile(r"PERF_RECORD_MMAP2? \d+/\d+: \[(0x\w+)\((0x\w+)\) @ (0x\w+).*?\]: r-x. (.+)")
HASH = re.compile(r"::h[0-9a-f]{16}$")


def segments(image):
    """File offset, end and relocation for executable ELF LOAD segments."""
    result = subprocess.run(["readelf", "-lW", image], capture_output=True, text=True, check=True)
    for line in result.stdout.splitlines():
        fields = line.split()
        if fields[:1] == ["LOAD"] and "E" in fields[6:-1]:
            start, vma, _, size = (int(x, 16) for x in fields[1:5])
            yield start, start + size, vma - start


def symbolize(image, offsets):
    """Do not put full source paths from DWARF into the exported timeline."""
    command = ["llvm-symbolizer", "--addresses", "--no-demangle", "--inlines", "--obj=" + str(image)]
    result = subprocess.run(command, input="".join(f"{pc:#x}\n" for pc in offsets),
                            text=True, capture_output=True, check=True)
    stacks = {}
    symbols = {}
    for pc, block in zip(offsets, result.stdout.strip().split("\n\n"), strict=True):
        lines = block.splitlines()
        if len(lines) < 3 or len(lines) % 2 == 0 or int(lines[0], 16) != pc:
            raise ValueError("unexpected address or incomplete llvm-symbolizer output")
        stacks[pc] = lines[1::2]
        for name in stacks[pc]:
            symbols.setdefault(name, None)
    # Only demangle distinct symbols. A Rust image can mix legacy and v0 names.
    names = subprocess.run(["c++filt", "-s", "rust"], input="\n".join(symbols) + "\n", text=True,
                           capture_output=True, check=True)
    for key, name in zip(symbols, names.stdout.splitlines(), strict=True):
        symbols[key] = HASH.sub("", name)
    for pc, stack in stacks.items():
        yield pc, [symbols[key] for key in stack]


class Inlines:
    def __init__(self, image):
        self.image = image.resolve()
        self.loads = list(segments(self.image))
        self.maps = {}
        self.paths = []

    def mapping(self, pid, event):
        row = MAPPING.fullmatch(event)
        if not row or Path(row[4]) != self.image:
            return
        base, size, offset = (int(v, 16) for v in row.groups()[:3])
        # The mapping is page aligned. The ELF code segment need not be.
        for lo, hi, bias in self.loads:
            start = max(offset, lo)
            end = min(offset + size, hi)
            if start < end:
                self.maps.setdefault(pid, []).append((base + start - offset, base + end - offset,
                                                     offset + bias - base))

    def stack(self, pid, raw, names):
        regions = self.maps.get(pid, ())
        path = []
        for (ip, _), name in zip(raw, names, strict=True):
            address = int(ip, 16)
            pc = next((address + delta for a, b, delta in regions if a <= address < b), None)
            path.append((pc, sys.intern(name)))
        self.paths.append(path)

    def expand(self, trace):
        offsets = sorted({pc for path in self.paths for pc, _ in path if pc is not None})
        if not offsets:
            raise ValueError("no LBR addresses matched the checker mapping")
        sites = dict(symbolize(self.image, offsets))
        trace.functions, trace.samples = trace.samples, []
        count = 0
        for point, path in zip(trace.functions, self.paths, strict=True):
            key = tuple(point[:3])
            # The physical frame already has perf's name. Keep every
            # recorded caller even if its IP has no line information.
            names = []
            for pc, outer in path:
                names.extend(sites.get(pc, [])[:-1])
                names.append(outer)
            if path and len(sites.get(path[0][0], [])) > 1:
                count += 1
                t, thread, cpu = key
                trace.sample(thread, t, cpu, names[:1])
            else:
                trace.samples.append(point.copy())
            callers = [name for name in names[1:] if "kefir::" in name]
            if callers:
                trace.call_path(*key, callers)
        if not count:
            raise ValueError("no inline frames, check the image's debug information")
