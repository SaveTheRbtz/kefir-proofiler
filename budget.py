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


def _fractions(stream, columns):
    reader = csv.reader(stream, strict=True)
    try:
        header = ["export", *columns]
        if next(reader, None) != header:
            raise ValueError("expected CSV header " + ",".join(header))
        result = {}
        for row in reader:
            if len(row) != len(header) or not row[0] or row[0] in result:
                raise ValueError(f"expected a unique export and {len(columns)} fractions on line {reader.line_num}")
            parts = tuple(map(float, row[1:]))
            if not all(0 <= f <= 1 for f in parts) or sum(parts) > 1:
                raise ValueError(f"fractions must be nonnegative and sum to at most one on line {reader.line_num}")
            result[row[0]] = parts
    except csv.Error as error:
        raise ValueError(f"invalid CSV on line {reader.line_num}") from error
    if not result:
        raise ValueError("supply at least one export")
    return result


def read_remaining(stream):
    """Parse the modeled fractions of worker CPU left on named exports."""
    return {name: f for name, (f,) in _fractions(stream, ["remaining"]).items()}


def read_split(stream):
    """Both fractions refer to original service, before either change."""
    return _fractions(stream, ["fixed", "eligible"])


def budget(data, target, factor, phases, stream, *, under=None, remaining=None, split=None):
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

    # Preserve the measured gaps. Removing work changes CPU demand,
    # not the recorded amount of time without a running checker.
    measured = sum(runs.values())
    share = dict.fromkeys(workers, 1.)
    if remaining is not None or split is not None:
        if remaining is not None and split is not None:
            raise ValueError("choose remaining work or a split")
        if phases or under:
            raise ValueError("remaining work and sampled scope could overlap")
        exports = {i: data["cases"][data["threads"][i][0]][0] for i in workers}
        unknown = (split if split is not None else remaining).keys() - set(exports.values())
        if unknown:
            raise ValueError("no worker service for " + ", ".join(sorted(unknown)))
        for i, name in exports.items():
            if split is None:
                runs[i] *= remaining.get(name, 1.)
            else:
                fixed, eligible = split.get(name, (1., 0.))
                kept = fixed + eligible
                runs[i] *= kept
                share[i] = eligible / kept if kept else 0.

    # Count each sample once even for overlapping or recursive calls.
    # Give no saving to a worker without samples. Report its full service.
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
    row("same gaps", "", data["duration"] - measured / n, (total - eligible) / n, eligible / n)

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
