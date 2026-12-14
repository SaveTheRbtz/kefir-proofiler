# SPDX-License-Identifier: Apache-2.0
"""Charge each worker sample to one visible operation."""
from collections import Counter, defaultdict
import csv
from itertools import chain


def account(data, symbols, stream):
    """Estimate CPU per operation separately for each worker lifetime."""
    if data.get("exit_bounds"):
        raise ValueError("account requires a timeline without censored exits")
    other, missing = "[unmatched]", "[unsampled]"
    if not symbols or len(set(symbols)) != len(symbols) or any(
            not s or s in (other, missing) for s in symbols):
        raise ValueError("use distinct, nonempty names other than [unmatched] and [unsampled]")
    runtime = Counter()
    for start, end, thread, _, state, _ in data["spans"]:
        if state == "run" and data["threads"][thread][2] == "Worker":
            runtime[thread] += end - start
    if not runtime:
        raise ValueError("no dispatched workers in this timeline")

    # LBR paths begin at the leaf. Resolve each symbol once per recording.
    region = [next((s for s in symbols if s in site), None) for site in data["details"]]
    counts = defaultdict(Counter)
    for point in data["samples"]:
        thread = point[1]
        if thread in runtime:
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
    out.writerow(["export", "region", "samples", "worker_cpu_s", "fraction"])
    for case in [None, *sorted(k for k in cpu if k is not None)]:
        export = data["cases"][case][0] if case is not None else ""
        total = cpu[case].total()
        for name in [*symbols, other, missing]:
            value = cpu[case][name]
            out.writerow([export, name, samples[case][name],
                          f"{value / 1e6:.6f}", f"{value / total if total else 0:.9f}"])
