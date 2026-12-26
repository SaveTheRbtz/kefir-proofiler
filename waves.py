# SPDX-License-Identifier: Apache-2.0
"""Measure capacity before, between and during worker groups in a rendered trace."""
import csv
import json
from bisect import bisect_left, bisect_right
from collections import Counter
from itertools import pairwise

from account import check_worker_exits


def lifetimes(data, selected):
    periods = {}
    for start, end, thread, _, state, _ in data["spans"]:
        if thread in selected and state == "run" and start < end:
            first, last = periods.get(thread, (start, end))
            periods[thread] = min(first, start), max(last, end)
    if not periods:
        raise ValueError("no worker CPU time for this selection, use a Linux trace with Worker labels")
    return periods


def overlapping(periods):
    """Group touching or overlapping lifetimes, including waits between runs."""
    members = []
    for thread in sorted(periods, key=periods.get):
        start, end = periods[thread]
        if members and start > last:
            yield first, last, members
            members = []
        if not members:
            first, last = start, end
        members.append(thread)
        last = max(last, end)
    if members:
        yield first, last, members


def windows(data, selected):
    previous = 0
    for first, last, members in overlapping(lifetimes(data, selected)):
        if first > previous:
            yield previous, first, "between" if previous else "before", 0
        yield first, last, "workers", len(members)
        previous = last
    if previous < data["duration"]:
        yield previous, data["duration"], "after", 0


def worker_ids(data, export):
    return {i for i, (case, _, role) in enumerate(data["threads"])
            if role == "Worker" and (export is None or data["cases"][case][0] == export)}


def worker_windows(data, export):
    selected = worker_ids(data, export)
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


def _measure(data, export):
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
    return parts, rows


def waves(data, export, stream):
    parts, rows = _measure(data, export)
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["phase", "workers", "start_s", "end_s", "selected_cpu_s", "other_cpu_s",
                     "gap_min_s", "gap_max_s", "shortfall_min_s", "shortfall_max_s", "window"])
    for (a, b, kind, count), row in zip(parts, rows, strict=True):
        writer.writerow([kind, count, *(f"{t / 1e6:.6f}" for t in (a, b, *row)), f"#window={a},{b}"])


def gaps(data, export, stream):
    """Rank intervals outside the selected worker groups by confirmed shortfall."""
    parts, rows = _measure(data, export)
    windows = [(a, b, phase, row) for (a, b, phase, _), row in zip(parts, rows, strict=True)
               if phase != "workers"]
    ends = [b for _, b, _, _ in windows]
    if any(len(case) < 3 for case in data["cases"]):
        raise ValueError("missing export start times")
    starts = sorted((case[2], case[0]) for case in data["cases"])
    active = [Counter() for _ in windows]
    ready = [0] * len(windows)
    # A ready span can cross several groups. Charge only its intersections
    # with the reported half-open windows, including time on other exports.
    for start, end, thread, _, state, _ in data["spans"]:
        if state not in ("run", "ready") or start >= end:
            continue
        case = data["threads"][thread][0]
        for i in range(bisect_right(ends, start), len(windows)):
            a, b, *_ = windows[i]
            if a >= end:
                break
            duration = min(b, end) - max(a, start)
            active[i][case] += duration
            if state == "ready":
                ready[i] += duration

    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["phase", "start_s", "end_s", "shortfall_min_s", "shortfall_max_s",
                     "run_s", "ready_s", "active_exports", "later_starts", "next_export", "window"])
    for i in sorted(range(len(windows)), key=lambda i: windows[i][3][-2:], reverse=True):
        a, b, phase, row = windows[i]
        _, run, _, _, lower, upper = row
        names = [data["cases"][k][0] for k, _ in active[i].most_common()]
        later = bisect_left(starts, (b,))
        writer.writerow([phase, *(f"{v / 1e6:.6f}" for v in (a, b, lower, upper, run, ready[i])),
                         json.dumps(names, ensure_ascii=False), len(starts) - later,
                         starts[later][1] if later < len(starts) else "", f"#window={a},{b}"])


def balance(data, export, stream):
    """Distinguish CPU demand from the last observed finish within each export."""
    tails = check_worker_exits(data, bound_workers=True) if data.get("exit_bounds") else {}
    periods = lifetimes(data, worker_ids(data, export))
    cases = {}
    for thread, period in periods.items():
        case = data["threads"][thread][0]
        if thread in tails and period[1] > tails[thread][0]:
            raise ValueError("recorded service overlaps censored worker exit")
        cases.setdefault(case, {})[thread] = period
    cpu = dict.fromkeys(periods, 0)
    ready = dict.fromkeys(periods, 0)
    for start, end, thread, _, state, _ in data["spans"]:
        if thread in periods and state in ("run", "ready"):
            first, last = periods[thread]
            totals = cpu if state == "run" else ready
            totals[thread] += max(0, min(last, end) - max(first, start))

    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["export", "start_s", "end_s", "workers", "worker_cpu_s", "mean_cpu_s",
                     "max_cpu_s", "max_over_mean", "busiest_tid", "last_tid", "last_cpu_s",
                     "last_ready_s", "exit_bound_s", "window"])
    for case, workers in sorted(cases.items()):
        for a, b, members in overlapping(workers):
            total = sum(cpu[t] for t in members)
            mean = total / len(members)
            busiest = max(members, key=cpu.get)
            last = max(members, key=lambda t: workers[t][1])
            # This bound covers only the reported workers. An omitted final
            # dispatch can change the ranking or the group boundaries.
            extra_ns = sum(tails[t][1] for t in members if t in tails)
            writer.writerow([data["cases"][case][0], f"{a / 1e6:.6f}", f"{b / 1e6:.6f}", len(members),
                             *(f"{t / 1e6:.6f}" for t in (total, mean, cpu[busiest])),
                             f"{cpu[busiest] / mean:.4f}", data["threads"][busiest][1],
                             data["threads"][last][1], f"{cpu[last] / 1e6:.6f}",
                             f"{ready[last] / 1e6:.6f}", f"{extra_ns / 1e9:.9f}", f"#window={a},{b}"])
