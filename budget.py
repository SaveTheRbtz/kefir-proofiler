# SPDX-License-Identifier: Apache-2.0
"""Screen worker speedups against both whole-run capacity and late starts."""
from collections import Counter, defaultdict
import csv
from itertools import groupby
from math import isfinite

from account import check_worker_exits
from waves import lifetimes, overlapping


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


def _fraction_rows(stream, columns, *, calls=False):
    reader = csv.reader(stream, strict=True)
    try:
        header = ["export", *columns] + (["calls"] if calls else [])
        if next(reader, None) != header:
            raise ValueError("expected CSV header " + ",".join(header))
        seen = False
        for row in reader:
            if len(row) != len(header) or not row[0]:
                raise ValueError(f"expected an export and {len(header) - 1} values on line {reader.line_num}")
            parts = tuple(map(float, row[1:1 + len(columns)]))
            if not all(0 <= f <= 1 for f in parts) or sum(parts) > 1:
                raise ValueError(f"fractions must be nonnegative and sum to at most one on line {reader.line_num}")
            if calls:
                if not row[-1].isascii() or not row[-1].isdecimal():
                    raise ValueError(f"expected an unsigned 64-bit call count on line {reader.line_num}")
                parts += (int(row[-1]),)
            seen = True
            yield row[0], parts
    except csv.Error as error:
        raise ValueError(f"invalid CSV on line {reader.line_num}") from error
    if not seen:
        raise ValueError("supply at least one export")


def _fractions(stream, columns):
    result = {}
    for name, parts in _fraction_rows(stream, columns):
        if name in result:
            raise ValueError(f"expected one row for {name}")
        result[name] = parts
    return result


def read_remaining(stream):
    """Parse the modeled fractions of worker CPU left on named exports."""
    return {name: f for name, (f,) in _fractions(stream, ["remaining"]).items()}


def read_split(stream):
    """Both fractions refer to original service, before either change."""
    return _fractions(stream, ["fixed", "eligible"])


def read_worker_shares(stream):
    """Eligible service fractions from a run with unpaired worker identities."""
    shares = defaultdict(list)
    for name, (fraction,) in _fraction_rows(stream, ["eligible"]):
        shares[name].append(fraction)
    return dict(shares)


def read_worker_calls(stream):
    """Keep call volume paired with the fraction on that worker."""
    calls = defaultdict(list)
    for name, pair in _fraction_rows(stream, ["eligible"], calls=True):
        calls[name].append(pair)
    return dict(calls)


def _pairings(data, runs, workers, shares):
    # In a team all lanes have the same release delay in the model. Pairing
    # larger service times with larger eligible fractions minimizes both total
    # service and the slowest lane. Reversing the order maximizes both. This
    # holds simultaneously at every factor >= 1, including the target solve.
    teams = defaultdict(list)
    for i in workers:
        teams[data["cases"][data["threads"][i][0]][0]].append(i)
    favorable, unfavorable = {}, {}
    for name in shares:
        if name not in teams:
            raise ValueError(f"no worker service for {name}")
    for name, members in teams.items():
        if name in shares and len({data["threads"][i][0] for i in members}) > 1:
            raise ValueError(f"multiple teams named {name}")
        fractions = sorted(shares.get(name, [0.] * len(members)))
        if len(fractions) != len(members) or not all(0 <= f <= 1 for f in fractions):
            raise ValueError(f"expected {len(members)} fractions in [0, 1] for {name}")
        order = sorted(members, key=lambda i: (runs[i], i))
        favorable.update(zip(order, fractions, strict=True))
        unfavorable.update(zip(order, reversed(fractions), strict=True))
    return [("favorable", favorable), ("unfavorable", unfavorable)]


def _capacity_bounds(data, bound_exits, bound_workers):
    """Bound extra pool service and retain any individual worker cutoffs."""
    bounds = data.get("exit_bounds")
    if not bounds:
        return (("capacity", 0),), {}
    if not (bound_exits or bound_workers):
        raise ValueError("censored exits in timeline, use --bound-exits for non-worker exits")
    tails = check_worker_exits(data, bound_workers=bound_workers)
    # The raw gap accounts for overlap. Two missing threads can only add
    # one CPU-second each second that a single lane was available.
    gap = bounds.get("capacity_gap_ns")
    limit = bounds.get("censored_cpu_upper_ns")
    if (not isinstance(gap, list) or len(gap) != 2 or type(limit) is not int
            or any(type(x) is not int for x in gap) or not 0 <= gap[0] <= gap[1]
            or gap[1] - gap[0] > limit):
        raise ValueError("invalid capacity bounds for censored exits")
    # For the conservative upper time, allow every extra CPU second
    # to stay at the original speed, even if part belonged to a worker.
    return (("capacity lower", 0), ("capacity upper", (gap[1] - gap[0]) / 1000)), tails


def budget(data, target, factor, phases, stream, *, under=None, remaining=None, split=None,
           worker_shares=None, worker_calls=None, idle_cpu=None, bound_exits=False,
           waves=False, bound_workers=False):
    capacities, tails = _capacity_bounds(data, bound_exits, bound_workers)
    if tails and (phases or under or any(x is not None for x in
                 (worker_shares, worker_calls, remaining, split))):
        raise ValueError("incomplete worker exits need an all-worker speedup")
    if not (isfinite(target) and target > 0 and isfinite(factor) and factor >= 1):
        raise ValueError("use positive finite seconds and a finite speedup of at least one")
    n = sum(len(siblings) for _, siblings in data["cores"])
    if not n:
        raise ValueError("no logical CPUs in this timeline")

    if idle_cpu is not None and (worker_calls is None or not isfinite(idle_cpu) or idle_cpu < 0):
        raise ValueError("use --idle-cpu with --worker-calls and nonnegative finite CPU seconds")
    if waves and (worker_calls is not None or worker_shares is not None):
        raise ValueError("per-export counts and shares cannot identify individual waves")
    if worker_calls is not None and worker_shares is not None:
        raise ValueError("choose worker shares or worker calls")
    if ((worker_shares is not None or worker_calls is not None)
            and (phases or under or remaining is not None or split is not None)):
        raise ValueError("use worker shares on their own")

    # Keep thread *lifetimes* separate even when the OS recycles a TID.
    runs = Counter()
    first = {}
    for start, end, i, _, state, _ in data["spans"]:
        if state == "run" and (not waves or start < end):
            runs[i] += end - start
            first[i] = min(first.get(i, start), start)
    workers = {i for i in runs if data["threads"][i][2] == "Worker"}
    if not workers:
        raise ValueError("no dispatched workers in this timeline")

    if worker_calls is not None:
        return _costs(data, target, factor, stream, n, runs, workers, first, worker_calls,
                      idle_cpu or 0., capacities)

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
    assignments = [("", share)]
    if worker_shares is not None:
        assignments = _pairings(data, runs, workers, worker_shares)
    launches = _launches(data, workers, first, waves)
    limits = _worker_limits(data, launches, workers, tails) if tails else {}
    out.writerow(["constraint", "export", "thread", "delay_s", "fixed_s", "eligible_s",
                  "required_factor", "modeled_s", "unsampled_worker_cpu_s"]
                 + (["pairing"] if worker_shares is not None else []) + (["wave"] if waves else []))
    for pairing, fractions in assignments:
        _project(data, target, factor, out, runs, launches, fractions, n, measured,
                 missing / 1e6 if phases or under else "", pairing, capacities, waves, limits)


def _worker_limits(data, launches, workers, tails):
    """Check that possible extra runtime cannot change observed release groups."""
    times = lifetimes(data, workers)
    for thread, (cutoff, _) in tails.items():
        if thread not in times or times[thread][1] > cutoff:
            raise ValueError("missing or overlapping worker service before censored exit")
    ends = {t["thread"]: round(t["end_ns"] / 1000) for t in data["exit_bounds"]["intervals"]}
    later = {}
    for delay, case, _, members in launches:  # Latest release first, per export.
        if case in later and any(i in tails and ends[i] >= later[case] for i in members):
            raise ValueError("censored worker could merge release groups")
        later[case] = data["cases"][case][2] + delay
    return {i: ns / 1000 for i, (_, ns) in tails.items()}


def _project(data, target, factor, out, runs, launches, share, n, measured, missing,
             pairing, capacities, waves, limits):
    workers = share.keys()

    def row(kind, export, delay, fixed, eligible, thread="", wave="", extra=0):
        if extra:
            row(kind + " lower", export, delay, fixed, eligible, thread, wave)
            row(kind + " upper", export, delay, fixed, eligible + extra, thread, wave)
            return
        # All three inputs are wall microseconds. A pool divides service by n.
        slack = target * 1e6 - delay - fixed
        needed = "impossible" if slack <= 0 else round(max(1., eligible / slack), 4)
        seconds = [round(t / 1e6, 6) for t in (delay, fixed, eligible)]
        finish = (delay + fixed + eligible / factor) / 1e6
        out.writerow([kind, export, thread, *seconds, needed, round(finish, 6),
                      missing] + ([pairing] if pairing else []) + ([wave] if waves else []))

    total = sum(runs.values())
    eligible = sum(runs[i] * share[i] for i in workers)
    for label, extra in capacities:
        row(label, "", 0, (total + extra - eligible) / n, eligible / n)
    # Missing CPU service displaces an equal amount of unused capacity.
    # Only extra worker service can make this projection finish sooner.
    gap = data["duration"] - measured / n
    fixed = (total - eligible) / n
    if limits:
        extra = min(sum(limits.values()), capacities[-1][1]) / n
        row("same gaps lower", "", gap - extra, fixed, eligible / n + extra)
        row("same gaps upper", "", gap, fixed, eligible / n)
    else:
        row("same gaps", "", gap, fixed, eligible / n)

    # Work released at a given delay competes with every later group.
    pending = adjustable = uncertain = 0.
    for delay, group in groupby(launches, key=lambda g: g[0]):
        names, numbers = [], []
        for _, case, number, members in group:
            name = data["cases"][case][0]
            names.append(name)
            numbers.append(str(number))
            for i in sorted(members):
                work = runs[i] * share[i]
                pending += runs[i]
                adjustable += work
                extra = limits.get(i, 0)
                uncertain += extra
                row("fixed lane", name, delay, runs[i] - work, work, i, number, extra)
        row("late teams", " + ".join(names), delay, (pending - adjustable) / n, adjustable / n,
            wave=" + ".join(numbers), extra=uncertain / n)


def _launches(data, workers, first, waves):
    teams, delays = _teams(data, workers, first)
    groups = []
    if waves:
        # Group each export separately. A long worker on another proof
        # cannot bridge a gap between two releases of this one.
        times = lifetimes(data, workers)
        for case, team in teams.items():
            windows = overlapping({i: times[i] for i in team})
            for number, (start, _, members) in enumerate(windows, 1):
                groups.append((start - data["cases"][case][2], case, number, members))
    else:
        groups = [(delays[c], c, 1, team) for c, team in teams.items()]
    return sorted(groups, key=lambda g: (-g[0], g[1]))


def _teams(data, workers, first):
    teams = defaultdict(list)
    for i in workers:
        teams[data["threads"][i][0]].append(i)
    delays = {c: min(first[i] for i in team) - data["cases"][c][2] for c, team in teams.items()}
    return teams, delays


def _costs(data, target, factor, stream, n, runs, workers, first, counts, idle, capacities):
    """Bound one common incremental cost under every within-team assignment."""
    eligible = {name: [part for part, _ in pairs] for name, pairs in counts.items()}
    if any(type(k) is not int or not 0 <= k < 1 << 64 for pairs in counts.values() for _, k in pairs):
        raise ValueError("expected unsigned 64-bit call counts")
    # Counts add to the same total in any order. Only the baseline service
    # needs to be maximized for the pool and for late starts.
    _, worst = _pairings(data, runs, workers, eligible)[1]
    teams, delays = _teams(data, workers, first)
    out = csv.writer(stream, lineterminator="\n")
    out.writerow(["constraint", "export", "modeled_s", "calls", "ns_per_call"])

    def row(kind, name, elapsed, calls, lanes=1):
        slack = (target * 1e6 - elapsed) * lanes
        limit = "impossible" if slack < 0 else ""
        if slack >= 0 and calls:
            limit = round(slack * 1000 / calls, 3)
        out.writerow([kind, name, round(elapsed / 1e6, 6), calls, limit])

    discount = 1 - 1 / factor
    pending = total = 0
    order = sorted(teams, key=lambda c: (-delays[c], c))
    for delay, group in groupby(order, delays.get):
        names = []
        for case in group:
            name = data["cases"][case][0]
            names.append(name)
            team = teams[case]
            pending += sum(runs[i] * (1 - discount * worst[i]) for i in team)
            longest = max(runs[i] for i in team)
            # Any measured pair could belong to the longest recorded worker.
            # The slowest pairing at zero overhead need not stay slowest.
            for part, calls in counts.get(name, [(0., 0)]):
                row("fixed lane", name, delay + longest * (1 - discount * part), calls)
                total += calls
        row("late teams", " + ".join(names), delay + pending / n, total, n)
    other = sum(t for i, t in runs.items() if i not in workers)
    for label, extra in capacities:
        row(label, "", (pending + other + extra + idle * 1e6) / n, total, n)
