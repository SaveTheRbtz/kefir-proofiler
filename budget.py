# SPDX-License-Identifier: Apache-2.0
"""Screen worker speedups against both whole-run capacity and late starts."""
from collections import Counter, defaultdict
import csv
from itertools import groupby
from math import isfinite


def stack_hits(data, symbols, *, require_matches=False):
    """Yield the set of fragments seen on each sample's visible call path."""
    if not symbols or len(set(symbols)) != len(symbols) or not all(symbols):
        raise ValueError("choose distinct, nonempty symbol fragments")
    if not data["samples"]:
        raise ValueError("this timeline has no CPU samples")
    matches = [{s for s in symbols if s in name} for name in data["details"]]
    unseen = set(symbols) if require_matches else set()
    for point in data["samples"]:
        hits = matches[point[4]].copy()
        if len(point) > 6:
            for site in point[6]:
                hits.update(matches[site])
        if unseen:
            unseen.difference_update(hits)
        yield hits
    if unseen:
        raise ValueError("no sampled symbol matches " + ", ".join(sorted(unseen)))


def budget(data, target, factor, phases, stream, *, under=None):
    if not (isfinite(target) and target > 0 and isfinite(factor) and factor >= 1):
        raise ValueError("use positive finite seconds and a finite speedup of at least one")
    n = sum(len(siblings) for _, siblings in data["cores"])
    if not n:
        raise ValueError("no logical CPUs in this timeline")

    # Keep thread *lifetimes* separate even when the OS recycles a TID.
    runs = Counter()
    first = {}
    for start, end, i, _, state, _ in data["spans"]:
        if state == "run":
            runs[i] += end - start
            first[i] = min(first.get(i, start), start)
    workers = {i for i in runs if data["threads"][i][2] == "Worker"}
    if not workers:
        raise ValueError("no dispatched workers in this timeline")

    # Count each sample once even for overlapping or recursive calls.
    # Give no saving to a worker without samples. Report its full service.
    share = dict.fromkeys(workers, 1.)
    missing = 0
    if phases or under:
        points = data["samples"]
        if under:
            if phases:
                raise ValueError("choose phases or call paths")
            selected = map(bool, stack_hits(data, under, require_matches=True))
        else:
            available = {point[3] for point in points}
            if not available:
                raise ValueError("no CPU samples for a phase estimate")
            if set(phases) - available:
                raise ValueError("choose phases from " + ", ".join(sorted(available)))
            selected = (point[3] in phases for point in points)
        hits, totals = Counter(), Counter()
        for point, hit in zip(points, selected, strict=True):
            i = point[1]
            hits[i] += hit
            totals[i] += 1
        for i in workers:
            share[i] = hits[i] / totals[i] if totals[i] else 0.
            if not totals[i]:
                missing += runs[i]

    out = csv.writer(stream, lineterminator="\n")
    out.writerow(["constraint", "export", "thread", "delay_s", "fixed_s", "eligible_s",
                  "required_factor", "modeled_s", "unsampled_worker_cpu_s"])

    def row(kind, export, delay, fixed, eligible, thread=""):
        # All three inputs are wall microseconds. A pool divides service by n.
        slack = target * 1e6 - delay - fixed
        needed = "impossible" if slack <= 0 else round(max(1., eligible / slack), 4)
        seconds = [round(t / 1e6, 6) for t in (delay, fixed, eligible)]
        finish = (delay + fixed + eligible / factor) / 1e6
        out.writerow([kind, export, thread, *seconds, needed, round(finish, 6),
                      missing / 1e6 if phases or under else ""])

    total = sum(runs.values())
    eligible = sum(runs[i] * share[i] for i in workers)
    row("capacity", "", 0, (total - eligible) / n, eligible / n)
    row("same gaps", "", data["duration"] - total / n, (total - eligible) / n, eligible / n)

    # Let every export start at time zero. Retain only its delay to the
    # first worker. After any such delay, *all* later teams must still fit.
    teams = defaultdict(list)
    for i in workers:
        teams[data["threads"][i][0]].append(i)
    delays = {c: min(first[i] for i in team) - data["cases"][c][2] for c, team in teams.items()}
    pending = adjustable = 0.
    order = sorted(teams, key=lambda c: (-delays[c], c))
    for delay, group in groupby(order, delays.get):
        names = []
        for c in group:
            name = data["cases"][c][0]
            names.append(name)
            for i in sorted(teams[c]):
                work = runs[i] * share[i]
                pending += runs[i]
                adjustable += work
                row("fixed lane", name, delay, runs[i] - work, work, i)
        row("late teams", " + ".join(names), delay, (pending - adjustable) / n, adjustable / n)
