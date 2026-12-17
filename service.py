# SPDX-License-Identifier: Apache-2.0
"""Align external measurements of a single checker process on a wall clock."""
import csv
import json
from pathlib import Path

from budget import stack_hits


def valid(value):
    return type(value) in (int, float) and 0 <= value < 2**64


def observations(path):
    """Yield start, end, CPU seconds, endpoint reads, endpoint and max working sets."""
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    start = float(row["start_s"])
                    yield (start, start + float(row["elapsed_s"]), float(row["cpu_s"]),
                           int(row["read_start"]), int(row["read_end"]),
                           int(row["working_set_start_bytes"]), int(row["working_set_end_bytes"]),
                           int(row["peak_working_set_bytes"]))
                except (KeyError, TypeError, OverflowError) as error:
                    raise ValueError("expected a service interval CSV") from error
        return
    samples = json.loads(path.read_bytes())
    if not isinstance(samples, list):
        raise ValueError("expected a JSON array of process samples")
    previous = None
    for point in samples:
        if (not isinstance(point, list) or len(point) != 4
                or not all(map(valid, point))):
            raise ValueError("expected timestamp, CPU seconds, read bytes and working set")
        t, cpu, count, size = point
        if previous is None:
            zero = t
        else:
            before, active, reads, memory = previous
            yield before - zero, t - zero, cpu - active, reads, count, memory, size, max(memory, size)
        previous = point


def intervals(path):
    result = []
    for a, b, cpu, r, s, m, n, high in observations(path):
        # Grouped CSVs round starts and durations separately. Accept at most
        # the precision lost there. Never bridge a missing group.
        if result:
            prev = result[-1]
            if abs(a - prev[1]) > 0.00011 or (r, m) != (prev[4], prev[6]):
                raise ValueError("discontinuous process observations")
        if (not all(map(valid, (a, b, cpu, r, s, m, n, high)))
                or not 0 <= a < b or cpu < 0 or not 0 <= r <= s
                or min(m, n) <= 0 or max(m, n) > high):
            raise ValueError("invalid interval or counter reset")
        result.append([a, b, cpu, r, s, m, n, high])
    if not result:
        raise ValueError("need at least one interval")
    return result


def largest_shortfall(rows, target):
    """Find a contiguous window with the largest net deficit in CPU seconds."""
    # Discard a prefix as soon as it would cancel a later shortfall.
    # A brief busy interval inside a quiet stretch can still be worth crossing.
    start, total, best, window = 0, 0, 0, None
    for end, row in enumerate(rows, 1):
        total += target * (row[1] - row[0]) - row[2]
        if total > best:
            best = total
            window = [start, end, best]
        elif total <= 0:
            start, total = end, 0
    return window


def profile_rows(captures, symbols, load, rows, cpus, output):
    """Keep only per-window totals. Start times use the process plot's clock."""
    if symbols and not captures:
        raise ValueError("--symbol needs at least one --capture")
    if captures and load is None:
        raise ValueError("provide a timeline reader for captures")
    if len(set(symbols)) != len(symbols) or not all(symbols):
        raise ValueError("choose distinct, nonempty stack fragments")
    result = []
    identity = None
    for start, path in sorted(captures):
        if path.resolve() == output.resolve():
            raise ValueError("choose an output separate from each capture")
        data = load(path)
        source, _, note = data["source"].partition(" · ")
        if source != "Windows ETW (live)" or len(data["cases"]) != 1:
            raise ValueError("expected a live ETW recording of a single checker")
        current = (data["binary"], data["cases"][0][1])
        if identity is not None and current != identity:
            raise ValueError("captures must have the same checker image and process ID")
        identity = current
        if sum(len(group) for _, group in data["cores"]) != cpus:
            raise ValueError("capture has a different logical CPU count")
        duration = data["duration"]
        end = start + duration / 1e6
        if not (duration > 0 and rows[0][0] <= start < end <= rows[-1][1]):
            raise ValueError("capture outside process timeline")
        if result and start < result[-1][1]:
            raise ValueError("overlapping captures")
        run = ready = 0
        for a, b, _, _, state, _ in data["spans"]:
            if state == "run":
                run += b - a
            elif state == "ready":
                ready += b - a
        samples = data["samples"]
        counts = dict.fromkeys(symbols, 0)
        if symbols:
            for hits in stack_hits(data, symbols):
                for symbol in hits:
                    counts[symbol] += 1
        callers = sum(len(point) > 6 and bool(point[6]) for point in samples)
        result.append([start, end, run / duration, ready / duration, len(samples),
                       callers, bool(note), *counts.values()])
    return result


def usage(rows, cpus, targets):
    """Keep totals only. Treat a grouped interval as one observation at its mean rate."""
    elapsed = cpu = peak = 0
    busy = dict.fromkeys(targets, 0)
    for a, b, used, *_, high in rows:
        duration = b - a
        elapsed += duration
        cpu += used
        peak = max(peak, high)
        for percent in busy:
            if used >= duration * cpus * percent / 100:
                busy[percent] += duration
    return dict(elapsed=elapsed, cpu=cpu, peak=peak, busy=busy)


def phase_rows(path, rows, cpus):
    """Charge complete observations once. Never divide CPU time across a boundary."""
    result = []
    cursor = 0
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if reader.fieldnames != ["start_s", "end_s", "label"]:
            raise ValueError("expected phase columns start_s,end_s,label")
        for phase in reader:
            try:
                start, end = float(phase["start_s"]), float(phase["end_s"])
                label = (phase["label"] or "").strip()
                if (None in phase or not label or not rows[0][0] <= start < end <= rows[-1][1]
                        or (result and start < result[-1][1])):
                    raise ValueError
            except (TypeError, ValueError) as error:
                raise ValueError(f"invalid, overlapping or out-of-order phase on line {reader.line_num}") from error
            while cursor < len(rows) and rows[cursor][0] < start:
                cursor += 1
            first = cursor
            elapsed = active = peak = 0
            while cursor < len(rows) and rows[cursor][1] <= end:
                a, b, cpu, *_, high = rows[cursor]
                elapsed += b - a
                active += cpu
                peak = max(peak, high)
                cursor += 1
            gap = max(0, elapsed * cpus - active) if elapsed else None
            result.append([start, end, label, first, cursor, elapsed, active, peak, gap])
    if not result:
        raise ValueError("no phases to rank")
    return result


def pause_rows(rows, cpus, mode):
    """Rank contiguous intervals with no change in the cumulative read counter."""
    if mode not in ("total", "from-end"):
        raise ValueError("expected total or from-end")
    result = []
    i = 0
    while i < len(rows):
        start, _, _, counter, end, *_ = rows[i]
        if counter != end:
            i += 1
            continue
        first = i
        elapsed = active = peak = 0
        while i < len(rows) and rows[i][4] == counter:
            a, b, cpu, _, _, _, _, high = rows[i]
            elapsed += b - a
            active += cpu
            peak = max(peak, high)
            i += 1
        label = (f"{counter:,} B read" if mode == "total"
                 else f"{rows[-1][4] - counter:,} B to last sample")
        gap = max(0, elapsed * cpus - active)
        result.append([start, rows[i-1][1], label, first, i, elapsed, active, peak, gap])
    return result


def write(path, cpus, output, *, captures=(), symbols=(), load=None, phases=None, compare=None,
          read_pauses=None):
    if cpus < 1:
        raise ValueError("provide a positive logical CPU count")
    if output.suffix.lower() != ".html" or output.resolve() == path.resolve():
        raise ValueError("choose a separate .html output")
    rows = intervals(path)
    if phases is not None and output.resolve() == phases.resolve():
        raise ValueError("choose an output separate from the phase file")
    try:
        ranked = phase_rows(phases, rows, cpus) if phases is not None else []
    except csv.Error as error:
        raise ValueError("invalid phase CSV") from error
    if read_pauses is not None:
        if phases is not None:
            raise ValueError("choose phases or read pauses")
        ranked = pause_rows(rows, cpus, read_pauses)
    page = Path(__file__).with_name("service.html").read_text(encoding="utf-8")
    page = page.replace("/*READ_PAUSES*/", json.dumps(read_pauses is not None))
    try:
        profiles = profile_rows(captures, symbols, load, rows, cpus, output)
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise ValueError("invalid live ETW timeline") from error
    def encode(data):
        return json.dumps(data, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")

    gaps = {n: largest_shortfall(rows, cpus * n / 100) for n in (25, 50, 75, 90)}
    comparison = []
    if compare is not None:
        if compare.resolve() == output.resolve():
            raise ValueError("choose an output separate from the comparison file")
        comparison = [usage(rows, cpus, gaps), usage(intervals(compare), cpus, gaps)]
    page = page.replace("/*COMPARISON*/", encode(comparison))
    page = page.replace("/*CPU_GAPS*/", encode(gaps))
    # Insert user strings last. Labels and symbols can contain template markers.
    before, after = page.split("/*PROCESS_DATA*/")
    middle, after = after.split("/*PHASE_DATA*/")
    output.write_text(before + encode([cpus, rows, profiles, symbols]) + middle + encode(ranked) + after,
                      encoding="utf-8")
    total = sum(row[1] - row[0] for row in rows)
    active = sum(row[2] for row in rows) / total
    print(f"{len(rows):,} intervals, {total:,.2f} seconds, {active:.3f} of {cpus} logical CPUs")
