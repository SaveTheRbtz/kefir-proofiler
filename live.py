# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's windows/live.py for standalone use. Use local trace helpers.
"""Symbolize a stable thread cohort after a short live ETW recording."""
from collections import defaultdict
import json
import subprocess

from prooftrace import digest, windows


def symbolize(image, offsets):
    """Resolve module-relative sample IPs, keeping the first Kefir inline frame."""
    names = {0: ("[outside checker image]", "[outside checker image]")}
    offsets = sorted(set(offsets) - {0})
    if not offsets:
        return names
    result = subprocess.run(
        ["llvm-symbolizer", "--relative-address", "--obj=" + str(image.resolve())],
        input="".join(f"0x{v:x}\n" for v in offsets),
        text=True, capture_output=True, check=True,
    )
    blocks = result.stdout.strip().split("\n\n")
    for offset, block in zip(offsets, blocks, strict=True):
        fields = block.splitlines()
        frames = list(zip(fields[::2], fields[1::2], strict=True))
        fn, line = next((f for f in frames if "kefir::" in f[0]), frames[0])
        location = line.replace("\\", "/").split("/")[-1]
        names[offset] = f"{fn} ({location})", frames[-1][0]
    if not any("kefir::" in fn for fn, _ in names.values()):
        raise ValueError("no Kefir symbols, check the image and matching PDB")
    return names


def continuous_runs(trace, pid, start, end, qpc, switches, dots):
    """Bound uninterrupted runs by samples when both switches lie outside the slice."""
    touched = set()
    occupied = set()
    for line in switches:
        if line.startswith(("I ", "O ", "R ")):
            kind, _, tid, cpu, *_ = line.split()
            touched.add(int(tid))
            if kind != "R":
                occupied.add(int(cpu))
    runs = {}
    for tick, tid, cpu, _ in dots:
        if not start <= tick < end:
            raise ValueError("sample outside live capture")
        if tid in touched:
            continue  # Only the scheduler can establish dispatch for this thread.
        first, last, lane = runs.get(tid, (tick, tick, cpu))
        if tick < last or cpu != lane:
            raise ValueError("sample without a matching dispatch")
        runs[tid] = first, tick, cpu
    for tid, (first, last, cpu) in runs.items():
        a, b = (round((tick - start) * 1e6 / qpc) for tick in (first, last))
        if cpu in occupied or a == b:
            raise ValueError("sample without a matching dispatch")
        occupied.add(cpu)
        i = trace.thread(pid, tid, "Thread")
        trace.span(i, a, b, cpu, detail="No switch · first to last CPU sample")
        del trace.live[pid, tid]
    if runs:
        trace.source += " · includes sample-bounded runs"


def decode(info, lines, resolve):
    """Match live samples to dispatches in a complete, fixed-cohort ETW slice."""
    switches, dots, walks = [], [], {}
    for line in lines:
        if line.startswith("S "):
            dots.append(tuple(map(int, line.split()[1:])))
        elif line.startswith("B "):
            tick, tid, ip, *returns = map(int, line.split()[1:])
            key = tick, tid, ip
            if key in walks:
                raise ValueError("ambiguous stack for one CPU sample")
            # A return address points after the call. Resolve its last byte.
            walks[key] = [address - 1 for address in returns if address > 1]
        else:
            switches.append(line)
    if not dots or not switches or switches[-1].strip() != "complete":
        raise ValueError("incomplete live ETW slice")
    _, qpc = switches[0].split()
    target = next(list(map(int, row.split()[1:])) for row in switches if row.startswith("P "))
    pid, start, end = target
    if pid != info["pid"] or start >= end:
        raise ValueError("wrong live target")
    trace = windows(dict(info, target=target), iter(switches), window=True)
    continuous_runs(trace, pid, start, end, int(qpc), switches, dots)
    indices = {tid: i for i, (_, tid, _) in enumerate(trace.threads)}
    runs = defaultdict(list)
    for a, b, i, cpu, state, _ in trace.spans:
        if state == "run":
            runs[i, cpu].append((a, b))
    offsets = {offset for _, _, _, offset in dots}
    for tick, tid, _, ip in dots:
        offsets.update(walks.get((tick, tid, ip), ()))
    names = resolve(offsets)
    positions = defaultdict(int)
    for tick, tid, cpu, offset in dots:
        t = round((tick - start) * 1e6 / int(qpc))
        i = indices.get(tid)
        key = i, cpu
        spans = runs[key]
        while positions[key] < len(spans) and spans[positions[key]][1] < t:
            positions[key] += 1
        if positions[key] == len(spans) or spans[positions[key]][0] > t:
            raise ValueError("sample without a matching dispatch, try a longer recording")
        leaf, outer = names[offset]
        trace.sample(i, t, cpu, [leaf], outer=outer)
        # Join on the original clock, thread and exact sample IP. A
        # kernel sample can have a separate user walk for the same tick.
        if offset and (path := walks.get((tick, tid, offset))):
            callers = []
            for address in path:
                site, function = names[address]
                if function.startswith("kefir::"):
                    callers.append(site if site.startswith(function + " (") else function + " → " + site)
            if callers:
                trace.call_path(t, i, cpu, callers)
    if info.get("stacks") and not trace.paths:
        raise ValueError("no matching checker call stacks")
    return trace


def read_slice(directory, image):
    info = json.loads((directory / "slice.json").read_text())
    if image is None or digest(image) != info["checker_sha256"]:
        raise ValueError("pass the exact recorded checker executable with --image")
    if digest(image.with_name("kefir.pdb")) != info["symbols"].lower():
        raise ValueError("expected the recorded kefir.pdb beside the checker")
    with (directory / "switches.txt").open() as file:
        return decode(info, file, lambda offsets: symbolize(image, offsets))
