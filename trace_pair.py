# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's trace_pair.py for standalone use. Identify comparison pages as Proofiler.
"""Offline links into two verified recordings. No sampling or execution here."""
from html import escape
import os
from pathlib import Path
from urllib.parse import quote


def timeline_link(directory, output):
    page = (directory / "timeline.html").resolve(strict=True)
    try:
        relative = os.path.relpath(page, output.parent.resolve())
    except ValueError:  # Windows volumes can differ.
        return page.as_uri()
    return quote(Path(relative).as_posix())


def panel(label, href, stats, scale):
    def window(row, text):
        a, b = (round(row[k] * 1e6) for k in ("start_s", "end_s"))
        return f'<a href="{href}#window={a},{b}">{escape(text)}</a>'

    def bar(key, title):
        size = stats[key] / scale * 100
        return f'<i class="{key}" title="{title}" style="width:{size:.5f}%"></i>'

    n = len(stats["by_cpu_s"])
    active = stats["scheduled_s"] / stats["wall_s"]
    out = [f'<section><h2><a href="{href}">{label} ↗</a> · {stats["wall_s"]:.3f} s</h2>',
           f'{escape(stats["binary"][:12])} · {active:.2f} / {n} CPUs running',
           '<div class="bar">', bar("scheduled_s", "Scheduled"),
           bar("gap_with_ready_s", "Gap with ready work"), bar("shortfall_s", "Shortfall"),
           '</div><h3>Largest unfilled gaps</h3>']
    for row in stats["largest_shortfalls"][:4]:
        busy = row["busiest"]
        name = busy[0]["name"] if busy else "No checker"
        out.append(f'<p>{row["shortfall_s"]:.3f} CPU-s · ' +
                   window(row, f'{name} at {row["start_s"]:.3f} s') + '</p>')
    if not stats["largest_shortfalls"]:
        out.append("<p>No unfilled gap</p>")
    if stats.get("launches"):
        out.append("<h3>Longest starts to first worker</h3>")
        for row in stats["launches"][:3]:
            out.append(f'<p>{row["delay_s"]:.3f} s · ' + window(row, row["name"]) +
                       f'<br>Reader ran {row["run_s"]:.3f} s '
                       f'({row["shared_s"]:.3f} s sharing a core) · '
                       f'ready {row["ready_s"]:.3f} s</p>')
    tails = [t for t in stats.get("worker_tails", []) if t["shortfall_share_s"] > 0]
    if tails:
        out.append("<h3>Last workers by share of shortfall</h3>")
        for row in tails[:3]:
            out.append(f'<p>{row["shortfall_share_s"]:.3f} CPU-s · ' +
                       window(row, row["name"]) + '</p>')
    samples = stats.get("samples_by_occupancy", {}).get("samples", {})
    unit = "cycle samples" if stats.get("cycle_period") else "CPU samples"
    for key, title in [("full", "All CPUs running"), ("shortfall", "Unfilled gap")]:
        if key in samples:
            group = samples[key]
            out.append(f'<h3>{title} · {group["count"]:,} {unit}</h3>')
            for site, count in list(group["locations"].items())[:3]:
                out.append(f'<p title="{escape(site)}">{count:,} · {escape(site.split("::")[-1])}</p>')
    return "".join(out) + "</section>"


def write(output, left, right, a, b):
    """Decompose the change in elapsed seconds using the same capacity."""
    if a.get("exit_bounds") or b.get("exit_bounds"):
        raise ValueError("comparison requires two recordings without censored exits")
    n = len(a["by_cpu_s"])
    rows = []
    for key, title in (("scheduled_s", "Scheduled"), ("gap_with_ready_s", "Gap with ready work"),
                       ("shortfall_s", "Shortfall"), ("wall_s", "Elapsed")):
        x, y = (s[key] / (1 if key == "wall_s" else n) for s in (a, b))
        rows.append(f'<tr><th class="{key}">{title}</th><td>{x:.3f}</td><td>{y:.3f}</td>'
                    f'<td>{y-x:+.3f}</td></tr>')
    scale = n * max(a["wall_s"], b["wall_s"])
    cards = [panel(label, timeline_link(folder, output), stats, scale)
             for label, folder, stats in (("Before", left, a), ("After", right, b))]
    intro = (f"Seconds of elapsed time · Divide each component in CPU-seconds by {n} logical CPUs.")
    note = ("Bars use a common time scale. Gap links open all cores at that interval and name the busiest "
            "checker there. Sample counts can include inlined work and can be affected by throttling.")
    write_page(output, a["cases"], intro, rows, cards, note)


def capacity_ranges(stats):
    """Bounds on recorded totals, in CPU nanoseconds. No per-thread attribution."""
    if bounds := stats.get("exit_bounds"):
        gap = bounds["capacity_gap_ns"]
        short = bounds["shortfall_ns"]
        if not (0 <= short[0] <= short[1] <= gap[1] and short[0] <= gap[0] <= gap[1]):
            raise ValueError("invalid capacity bounds")
    else:
        # A complete Linux summary records integer microseconds as seconds.
        gap = [round(stats["capacity_gap_s"] * 1e6) * 1000] * 2
        short = [round(stats["shortfall_s"] * 1e6) * 1000] * 2
    # Gap and shortfall may move together. Independent endpoints give
    # a conservative enclosure even when the extrema cannot coincide.
    ready = (max(0, gap[0] - short[1]), gap[1] - short[0])
    return gap, short, ready


def compare_bounds(left, right, a, b, output):
    """Report only the quantities the two recordings can support."""
    def display(pair, signed=False):
        def seconds(x):
            sign = "-" if x < 0 else "+" if signed and x else ""
            whole, frac = divmod(abs(x), 10**9)
            return f"{sign}{whole}.{frac:09d}"
        lo, hi = pair
        return seconds(lo) if lo == hi else f"[{seconds(lo)}, {seconds(hi)}]"

    names = ["Outside the checker", "Too few running or ready threads", "Gap with ready work"]
    rows = []
    print("Recorded CPU-seconds · bounds for missing exits · after minus before")
    for name, x, y in zip(names, capacity_ranges(a), capacity_ranges(b), strict=True):
        delta = y[0] - x[1], y[1] - x[0]
        values = display(x), display(y), display(delta, signed=True)
        print(name, *values, sep="  ")
        rows.append(f"<tr><th>{name}</th>" + "".join(f"<td>{v}</td>" for v in values) + "</tr>")
    if output is None:
        return
    cards = []
    for label, directory, stats in (("Before", left, a), ("After", right, b)):
        href = timeline_link(directory, output)
        count = len(stats.get("exit_bounds", {}).get("intervals", []))
        cards.append(f'<section><h2><a href="{href}">{label} ↗</a> · {stats["wall_s"]:.3f} s</h2>'
                     f'{escape(stats["binary"][:12])} · {count} censored exits</section>')
    intro = ("CPU-seconds · Ranges cover missing exits in these recordings. "
             "A change spanning zero leaves the direction uncertain.")
    note = ("The smallest change subtracts the largest before value from the smallest after value. "
            "Gap with ready work subtracts shortfall from time outside the checker. "
            "Its range can be conservative. Open either timeline to inspect missing switches.")
    write_page(output, a["cases"], intro, rows, cards, note)


def write_page(output, cases, intro, rows, cards, note):
    with output.open("x", encoding="utf-8") as page:
        page.write(f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kefir Proofiler · Compare proof timelines</title>
<style>
*{{box-sizing:border-box}} body{{margin:34px auto;padding:0 18px;max-width:1100px;background:#0c141c;
color:#dbe7ef;font:14px/1.5 system-ui}} h1,h2{{margin:0}} h3{{font:600 14px system-ui;margin:20px 0 6px}}
header{{color:#4cdbc9;font-weight:bold;letter-spacing:2px}} a{{color:#8ddcfa}} p{{margin:5px 0;color:#b4c7d7}}
table{{width:100%;font-variant-numeric:tabular-nums;border-collapse:collapse;margin:22px 0;text-align:right}}
th,td{{border-bottom:1px solid #2e4254;padding:6px}} th:first-child{{text-align:left}}
main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:16px}}
section{{background:#12202c;border:1px solid #293847;border-radius:9px;padding:20px;overflow-wrap:anywhere}}
section p{{font:13px/1.5 monospace}} .bar{{display:flex;height:16px;margin-top:12px;background:#0c141c}}
.scheduled_s{{color:#43ccb6}} .gap_with_ready_s{{color:#f1b353}} .shortfall_s{{color:#ed8489}}
i{{background:currentColor}}
</style>
<header>KEFIR PROOFILER　/　{int(cases)} {"EXPORT" if cases == 1 else "EXPORTS"}</header><h1>Compare proof timelines</h1>
<p>{intro}
One recording per setting. Use separate timing pairs to estimate speedups.</p>
<div style="overflow-x:auto"><table><tr><th>Component</th><th>Before</th><th>After</th><th>Change</th></tr>{"".join(rows)}</table></div>
<main>{"".join(cards)}</main>
<p>{note}</p></html>""")
