# SPDX-License-Identifier: Apache-2.0
"""Charge each worker sample to one visible operation."""
from collections import Counter, defaultdict
import csv
from itertools import chain


def check_worker_exits(data, *, bound_workers=False):
    """Return each incomplete worker's cutoff in µs and possible service in ns."""
    tails = {}
    seen = set()
    total = 0
    # The trace index names one thread lifetime. A raw TID can be reused.
    intervals = data["exit_bounds"].get("intervals")
    if not intervals:
        raise ValueError("missing censored exit records")
    for tail in intervals:
        thread = tail.get("thread")
        if type(thread) is not int or not 0 <= thread < len(data["threads"]):
            raise ValueError("invalid thread index for censored exit")
        case, tid, role = data["threads"][thread]
        if type(case) is not int or not 0 <= case < len(data["cases"]):
            raise ValueError("invalid export index for censored exit")
        name, pid = data["cases"][case][:2]
        if (pid, tid, name) != (tail.get("pid"), tail.get("tid"), tail.get("name")):
            raise ValueError("censored exit does not match the recorded thread")
        if role not in ("Checker", "Process", "Parser") and not (bound_workers and role == "Worker"):
            raise ValueError(f"cannot account for censored {role} thread in {name!r}")
        if bound_workers:
            start, end = tail.get("start_ns"), tail.get("end_ns")
            if (thread in seen or type(start) is not int or type(end) is not int
                    or not 0 <= start < end):
                raise ValueError("invalid or duplicate censored exit")
            seen.add(thread)
            total += end - start
            if role == "Worker":
                # Match the timestamp rounding in prooftrace.linux. Use raw
                # endpoints for the bound even for a sub-microsecond tail.
                tails[thread] = (round(start / 1000), end - start)
    if bound_workers and total != data["exit_bounds"].get("censored_cpu_upper_ns"):
        raise ValueError("inconsistent censored CPU bound")
    return tails


def account(data, symbols, stream, *, bound_exits=False, bound_workers=False):
    """Estimate CPU per operation separately for each worker lifetime."""
    tails = {}
    if data.get("exit_bounds"):
        if not (bound_exits or bound_workers):
            raise ValueError("censored exits in timeline, use --bound-exits or --bound-workers")
        tails = check_worker_exits(data, bound_workers=bound_workers)
    other, missing = "[unmatched]", "[unsampled]"
    if not symbols or len(set(symbols)) != len(symbols) or any(
            not s or s in (other, missing) for s in symbols):
        raise ValueError("use distinct, nonempty names other than [unmatched] and [unsampled]")
    runtime = Counter()
    for start, end, thread, _, state, _ in data["spans"]:
        if state == "run" and data["threads"][thread][2] == "Worker":
            if thread in tails and end > tails[thread][0]:
                raise ValueError("recorded service overlaps censored worker exit")
            runtime[thread] += end - start
    if not runtime and not tails:
        raise ValueError("no dispatched workers in this timeline")

    # LBR paths begin at the leaf. Resolve each symbol once per recording.
    region = [next((s for s in symbols if s in site), None) for site in data["details"]]
    counts = defaultdict(Counter)
    for point in data["samples"]:
        thread = point[1]
        if thread in runtime and (thread not in tails or point[0] < tails[thread][0]):
            callers = point[6] if len(point) > 6 else ()
            first = next((region[i] for i in chain((point[4],), callers) if region[i]), other)
            counts[thread][first] += 1

    samples = defaultdict(Counter)
    cpu = defaultdict(Counter)
    for thread, duration in runtime.items():
        case = data["threads"][thread][0]
        n = counts[thread].total()
        for key in (None, case):
            if not n:
                cpu[key][missing] += duration
            for name, hits in counts[thread].items():
                samples[key][name] += hits
                cpu[key][name] += duration * hits / n

    out = csv.writer(stream, lineterminator="\n")
    unknown = Counter()
    for thread, (_, upper) in tails.items():
        unknown[data["threads"][thread][0]] += upper
    unknown[None] = unknown.total()
    extra = ["unknown_worker_ns", "fraction_min", "fraction_max"] if bound_workers else []
    out.writerow(["export", "region", "samples", "worker_cpu_s", "fraction", *extra])
    for case in [None, *sorted((cpu.keys() | unknown.keys()) - {None})]:
        export = data["cases"][case][0] if case is not None else ""
        total = cpu[case].total()
        for name in [*symbols, other, missing]:
            value = cpu[case][name]
            row = [export, name, samples[case][name], f"{value / 1e6:.6f}",
                   f"{value / total:.9f}" if total else ""]
            if bound_workers:
                # Hold the observed estimates fixed. Give all possible
                # missing CPU first to other regions, then to this one.
                upper = unknown[case]
                denom = total * 1000 + upper
                row.extend([upper, f"{value * 1000 / denom:.9f}",
                            f"{(value * 1000 + upper) / denom:.9f}"])
            out.writerow(row)
