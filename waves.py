# SPDX-License-Identifier: Apache-2.0
"""Measure capacity before, between and during worker groups in a rendered trace."""
import csv
from itertools import pairwise


def windows(data, selected):
    """Group overlapping worker lifetimes, including waits between runs."""
    lifetimes = {}
    for start, end, thread, _, state, _ in data["spans"]:
        if thread in selected and state == "run" and start < end:
            first, last = lifetimes.get(thread, (start, end))
            lifetimes[thread] = min(first, start), max(last, end)
    if not lifetimes:
        raise ValueError("no worker CPU time for this selection, use a Linux trace with Worker labels")

    groups = []
    for first, last in sorted(lifetimes.values()):
        if groups and first <= groups[-1][1]:
            a, b, count = groups.pop()
            groups.append((a, max(last, b), count + 1))
        else:
            groups.append((first, last, 1))

    previous = 0
    for first, last, count in groups:
        if first > previous:
            yield previous, first, "between" if previous else "before", 0
        yield first, last, "workers", count
        previous = last
    if previous < data["duration"]:
        yield previous, data["duration"], "after", 0


def worker_windows(data, export):
    selected = {i for i, (case, _, role) in enumerate(data["threads"])
                if role == "Worker" and (export is None or data["cases"][case][0] == export)}
    parts = list(windows(data, selected))
    return selected, parts


def uncertain_intervals(data):
    for tail in (data.get("exit_bounds") or {}).get("intervals", []):
        # Round outwards. An omitted exit can supply at most one CPU
        # during its interval, never during a different gap.
        a = tail["start_ns"] // 1000
        b = min(data["duration"], (tail["end_ns"] + 999) // 1000)
        if a < b:
            yield a, b


def waves(data, export, stream):
    """Sweep the complete recording once, at the displayed microsecond resolution."""
    cpus = sum(len(lanes) for _, lanes in data["cores"])
    if not cpus:
        raise ValueError("missing CPU topology")
    selected, parts = worker_windows(data, export)
    # Same-timestamp changes have zero duration. Insert every window end
    # so a ready thread spanning two windows contributes to both.
    edges = [(b, 0, 0, 0, 0) for _, b, _, _ in parts]
    for a, b, thread, _, state, _ in data["spans"]:
        if state not in ("run", "ready"):
            continue
        run = int(state == "run")
        chosen = run if thread in selected else 0
        edges.extend(((a, run, 1 - run, chosen, 0), (b, -run, run - 1, -chosen, 0)))
    for a, b in uncertain_intervals(data):
        edges.extend(((a, 0, 0, 0, 1), (b, 0, 0, 0, -1)))

    rows = [[0] * 6 for _ in parts]
    index = running = ready = chosen = unknown = 0
    edges.sort()
    edges.insert(0, (0, 0, 0, 0, 0))
    for (start, dr, dq, dc, du), (end, *_) in pairwise(edges):
        running += dr
        ready += dq
        chosen += dc
        unknown += du
        if end == start:
            continue
        if not (0 <= start < end <= data["duration"] and 0 <= chosen <= running <= cpus
                and ready >= 0 and unknown >= 0):
            raise ValueError("invalid scheduler spans for worker windows")
        if start == parts[index][1]:
            index += 1
        elapsed = end - start
        free = cpus - running
        short = max(0, free - ready)
        values = chosen, running - chosen, max(0, free - unknown), free, max(0, short - unknown), short
        for i, n in enumerate(values):
            rows[index][i] += elapsed * n
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["phase", "workers", "start_s", "end_s", "selected_cpu_s", "other_cpu_s",
                     "gap_min_s", "gap_max_s", "shortfall_min_s", "shortfall_max_s", "window"])
    for (a, b, kind, count), row in zip(parts, rows, strict=True):
        writer.writerow([kind, count, *(f"{t / 1e6:.6f}" for t in (a, b, *row)), f"#window={a},{b}"])
