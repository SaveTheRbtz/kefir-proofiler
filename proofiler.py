# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's timeline.py for standalone use. Recording stays with the checker.
"""Explore Kefir proof checking in a browser, offline."""
import argparse
import json
from pathlib import Path

from prooftrace import render


def compare(left, right, *, html=None):
    """Compare two diagnostic captures without treating samples as replicates."""
    def load(directory):
        def read(name):
            return json.loads((directory / name).read_text())
        if (directory / "slice.json").exists():
            raise ValueError("comparison requires two complete recordings")
        stats = read("summary.json")
        stats.setdefault("shortfall_s", stats["capacity_gap_s"] - stats["gap_with_ready_s"])
        if (directory / "windows.json").exists():
            report = read("windows.json")
            workload = report["input_sha256"], report["report"]["outcome"]
        else:
            report = read("arena.json")
            workload = (report["arena"], read("cores.json"),
                        sorted((r["name"], r["outcome"]) for r in report["results"]))
        if report["checker_sha256"] != stats["binary"]:
            raise ValueError("stale timeline summary")
        return stats, workload
    a, expected = load(left)
    b, actual = load(right)
    if expected != actual or a["by_cpu_s"].keys() != b["by_cpu_s"].keys():
        raise ValueError("different inputs, outcomes or CPUs")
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
    single.add_argument("--json", action="store_true", help="also print the full summary as JSON")
    pair = commands.add_parser("compare", help="compare two already rendered captures")
    pair.add_argument("left", type=Path, help="before folder")
    pair.add_argument("right", type=Path, help="after folder")
    pair.add_argument("--html", type=Path, help="write a new comparison page with links to both timelines")
    args = parser.parse_args()
    try:
        if args.action == "compare":
            compare(args.left, args.right, html=args.html)
            if args.html:
                print("Open", args.html.resolve().as_uri())
        else:
            stats = render(args.directory, image=args.image)
            if args.json:
                print(json.dumps(stats, indent=2))
            else:
                print(f'{stats["cases"]} {"export" if stats["cases"] == 1 else "exports"}, {stats["wall_s"]:.3f} seconds, '
                      f'{len(stats["by_cpu_s"])} logical CPUs')
                print("Open", (args.directory / "timeline.html").resolve().as_uri())
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
