# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's timeline.py for standalone use. Recording stays with the checker.
"""Explore Kefir proof checking in a browser, offline."""
import argparse
import base64
from collections import Counter
import csv
import gzip
import json
from pathlib import Path
import re
import subprocess
import sys

from account import account
from cores import core_usage
from budget import budget, read_remaining, read_split, read_worker_calls, read_worker_shares, stack_hits
from prooftrace import render
from waves import balance, gaps, waves


def read_timeline(timeline):
    """Read the embedded trace without running code from the page."""
    payload = re.search(rb'atob\("([A-Za-z0-9+/=]+)"\)', timeline.read_bytes())
    if not payload:
        raise ValueError("expected a rendered Proofiler timeline.html")
    return json.loads(gzip.decompress(base64.b64decode(payload[1])))


def coverage(timeline, symbols, stream):
    """Count CPU samples touching each requested region, once per sample."""
    data = read_timeline(timeline)
    cases = [Counter() for _ in data["cases"]]
    total = Counter()
    for point, hits in zip(data["samples"], stack_hits(data, symbols), strict=True):
        row = cases[data["threads"][point[1]][0]]
        row.update(f"hit:{s}" for s in hits)
        row["samples"] += 1
        row["with_callers"] += len(point) > 6 and bool(point[6])
        row["any"] += bool(hits)
        row["overlap"] += len(hits) > 1
    for row in cases:
        total.update(row)
    columns = ["samples", "with_callers", "any", "overlap"] + [f"hit:{s}" for s in symbols]
    out = csv.writer(stream, lineterminator="\n")
    out.writerow(["export", *columns])
    out.writerow(["", *(total[k] for k in columns)])
    for case, row in sorted(zip(data["cases"], cases), key=lambda pair: -pair[1]["any"]):
        out.writerow([case[0], *(row[k] for k in columns)])


def compare(left, right, *, html=None, bound_exits=False):
    """Compare two diagnostic captures without treating samples as replicates."""
    def load(directory):
        def read(name):
            return json.loads((directory / name).read_text())
        if (directory / "slice.json").exists():
            raise ValueError("comparison requires two complete recordings")
        stats = read("summary.json")
        if bounds := stats.get("exit_bounds"):
            if not bound_exits:
                raise ValueError("censored exits in comparison, use --bound-exits for ranges")
            cpus = bounds["observed_by_cpu_ns"].keys()
        else:
            stats.setdefault("shortfall_s", stats["capacity_gap_s"] - stats["gap_with_ready_s"])
            cpus = stats["by_cpu_s"].keys()
        if (directory / "windows.json").exists():
            report = read("windows.json")
            workload = report["input_sha256"], report["report"]["outcome"]
        else:
            report = read("arena.json")
            workload = (report["arena"], read("cores.json"),
                        sorted((r["name"], r["outcome"]) for r in report["results"]))
        if report["checker_sha256"] != stats["binary"]:
            raise ValueError("stale timeline summary")
        return stats, (workload, cpus)
    a, expected = load(left)
    b, actual = load(right)
    if expected != actual:
        raise ValueError("different inputs, outcomes or CPUs")
    if a.get("exit_bounds") or b.get("exit_bounds"):
        from trace_pair import compare_bounds
        compare_bounds(left, right, a, b, html)
        return
    if html is not None:
        import trace_pair
        trace_pair.write(html, left, right, a, b)
    print("Diagnostic seconds                   before       after       delta")

    def line(label, x, y):
        print(f"{label:<32} {x:10.3f}  {y:10.3f}  {y-x:+10.3f}")

    for key in ("wall_s", "scheduled_s", "capacity_gap_s", "gap_with_ready_s", "shortfall_s",
                "full_core_gap_s"):
        line(key, a[key], b[key])
    if a["source"] == "Linux perf":
        for active in (False, True):
            line("gap with teams" if active else "gap outside worker teams",
                 *(sum(r["gap_s"] for r in d["team_windows"] if bool(r["teams"]) == active)
                   for d in (a, b)))
        tails = [{r["name"]: r["last_two_finishes_apart_s"] for r in d["largest_exports"]
                  if "last_two_finishes_apart_s" in r} for d in (a, b)]
        for name in sorted(tails[0].keys() & tails[1].keys()):
            line("last finish gap · " + name, tails[0][name], tails[1][name])
    if "worker_tails" in a and "worker_tails" in b:
        shares = [{r["name"]: r["shortfall_share_s"] for r in d["worker_tails"]}
                  for d in (a, b)]
        common = shares[0].keys() & shares[1].keys()
        for name in sorted(common, key=lambda k: (-max(s[k] for s in shares), k)):
            line("tail share (CPU-s) · " + name, shares[0][name], shares[1][name])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    single = commands.add_parser("render", help="create timeline.html and summary.json in a capture folder")
    single.add_argument("directory", type=Path)
    single.add_argument("--image", type=Path, help="recorded kefir.exe for a live Windows slice")
    single.add_argument("--inline", action="store_true", help="expand inlined calls in a Linux LBR capture")
    single.add_argument("--parser-thread", metavar="NAME",
                        help="Linux only: treat helpers named NAME as dedicated parsers")
    single.add_argument("--bound-exits", action="store_true",
                        help="Linux only: omit ambiguous final dispatches and bound their CPU time")
    single.add_argument("--json", action="store_true", help="also print the full summary as JSON")
    groups = commands.add_parser("waves", help="measure unused CPUs before, between and during worker groups")
    groups.add_argument("timeline", type=Path, help="rendered timeline.html")
    groups.add_argument("--export", help="use workers of one exact export name to set the windows")
    groups.set_defaults(measure=waves)
    view = groups.add_mutually_exclusive_group()
    view.add_argument("--balance", dest="measure", action="store_const", const=balance,
                      help="compare CPU demand and last finish per export")
    view.add_argument("--gaps", dest="measure", action="store_const", const=gaps,
                      help="rank gaps and show active and later exports")
    view.add_argument("--cores", dest="measure", action="store_const", const=core_usage,
                      help="show occupancy per physical core and worker group")
    counts = commands.add_parser("coverage", help="count CPU samples by export and symbol as CSV")
    counts.add_argument("timeline", type=Path, help="rendered timeline.html")
    counts.add_argument("symbols", nargs="+", help="case-sensitive fragments of function names")
    costs = commands.add_parser("account", help="divide proof worker CPU time among visible calls")
    costs.add_argument("timeline", type=Path, help="rendered timeline.html")
    costs.add_argument("--bound-exits", action="store_true",
                       help="allow censored exits only outside proof workers")
    costs.add_argument("--bound-workers", action="store_true",
                       help="bound operation shares when a proof worker's final switch is missing")
    costs.add_argument("symbols", nargs="+", help="function name fragments, most specific first")
    model = commands.add_parser("budget", help="test whether faster workers could reach a time goal")
    model.add_argument("timeline", type=Path, help="rendered timeline.html")
    model.add_argument("--bound-exits", action="store_true",
                       help="bound capacity when only non-worker exits are incomplete")
    model.add_argument("--bound-workers", action="store_true",
                       help="bound missing worker exits when speeding up all worker service")
    model.add_argument("--waves", action="store_true",
                       help="keep the observed start delay of each disjoint group of workers per export")
    model.add_argument("--target", type=float, required=True, help="target seconds for the full recording")
    model.add_argument("--factor", type=float, required=True, help="proposed worker speedup")
    scope = model.add_mutually_exclusive_group()
    scope.add_argument("--phases", nargs="+", help="estimate eligible work from these sampled phases")
    scope.add_argument("--under", nargs="+", help="match functions or their callers by name fragment")
    scope.add_argument("--remaining", type=Path, metavar="CSV",
                       help="model work removal by export before applying the worker speedup")
    scope.add_argument("--split", type=Path, metavar="CSV",
                       help="apply the factor only to the eligible part of each export's remaining work")
    scope.add_argument("--worker-shares", type=Path, metavar="CSV",
                       help="bound team service and the slowest lane using per-worker eligible fractions")
    scope.add_argument("--worker-calls", type=Path, metavar="CSV",
                       help="bound extra nanoseconds per call across unknown worker assignments")
    model.add_argument("--idle-cpu", type=float, metavar="SECONDS",
                       help="reserve idle CPU seconds in the --worker-calls capacity calculation")
    pair = commands.add_parser("compare", help="compare two already rendered captures")
    pair.add_argument("left", type=Path, help="before folder")
    pair.add_argument("right", type=Path, help="after folder")
    pair.add_argument("--bound-exits", action="store_true",
                      help="allow ranges for recordings rendered with missing exit switches")
    pair.add_argument("--html", type=Path, help="write a new comparison page with links to both timelines")
    service = commands.add_parser("service", help="plot CPU, working set and reads for a single process")
    service.add_argument("samples", type=Path, help="Windows process samples or an interval CSV")
    service.add_argument("--cpus", type=int, required=True, help="logical CPUs available to the checker")
    service.add_argument("--html", type=Path, required=True, help="write an offline process timeline")
    service.add_argument("--compare", type=Path, help="compare full-run CPU use to another process recording")
    ranking = service.add_mutually_exclusive_group()
    ranking.add_argument("--phases", type=Path, help="rank disjoint phases from a start_s,end_s,label CSV")
    ranking.add_argument("--read-pauses", choices=("total", "from-end"),
                         help="rank pauses by unused CPU time and label by bytes read or bytes to the last sample")
    service.add_argument("--capture", nargs=2, metavar=("START", "TIMELINE"), action="append",
                         default=[], help="add a live ETW capture at START seconds on the plot")
    service.add_argument("--symbol", action="append", default=[],
                         help="show the share of CPU samples matching this stack fragment per capture")
    args = parser.parse_args()
    try:
        if args.action == "service":
            from service import write
            captures = [(float(t), Path(path)) for t, path in args.capture]
            write(args.samples, args.cpus, args.html, captures=captures,
                  symbols=args.symbol, load=read_timeline, phases=args.phases, compare=args.compare,
                  read_pauses=args.read_pauses)
            print("Open", args.html.resolve().as_uri())
        elif args.action == "waves":
            args.measure(read_timeline(args.timeline), args.export, sys.stdout)
        elif args.action == "coverage":
            coverage(args.timeline, args.symbols, sys.stdout)
        elif args.action == "account":
            account(read_timeline(args.timeline), args.symbols, sys.stdout,
                    bound_exits=args.bound_exits, bound_workers=args.bound_workers)
        elif args.action == "budget":
            costs = {}
            for name, path, parse in [("remaining", args.remaining, read_remaining),
                                      ("split", args.split, read_split),
                                      ("worker_calls", args.worker_calls, read_worker_calls),
                                      ("worker_shares", args.worker_shares, read_worker_shares)]:
                if path:
                    with path.open(encoding="utf-8", newline="") as f:
                        costs[name] = parse(f)
            budget(read_timeline(args.timeline), args.target, args.factor, args.phases, sys.stdout,
                   under=args.under, idle_cpu=args.idle_cpu, bound_exits=args.bound_exits,
                   waves=args.waves, bound_workers=args.bound_workers, **costs)
        elif args.action == "compare":
            compare(args.left, args.right, html=args.html, bound_exits=args.bound_exits)
            if args.html:
                print("Open", args.html.resolve().as_uri())
        else:
            stats = render(args.directory, image=args.image, inline=args.inline,
                           bound_exits=args.bound_exits, parser_thread=args.parser_thread)
            if args.json:
                print(json.dumps(stats, indent=2))
            else:
                bounds = stats.get("exit_bounds")
                cpus = bounds["observed_by_cpu_ns"] if bounds else stats["by_cpu_s"]
                print(f'{stats["cases"]} {"export" if stats["cases"] == 1 else "exports"}, {stats["wall_s"]:.3f} seconds, '
                      f'{len(cpus)} logical CPUs')
                if bounds:
                    print(f'{len(bounds["intervals"])} censored exits, '
                          f'at most {bounds["censored_cpu_upper_ns"]:,} ns of unobserved CPU time')
                    for key, label in (("capacity_gap_ns", "Outside the checker"),
                                       ("shortfall_ns", "Too few running or ready threads")):
                        low, high = bounds[key]
                        print(f"{label} · {low:,}–{high:,} CPU-ns")
                print("Open", (args.directory / "timeline.html").resolve().as_uri())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
