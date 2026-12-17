# SPDX-License-Identifier: Apache-2.0
"""Account for checker work on physical cores in each worker window."""
import csv

from waves import uncertain_intervals, worker_windows


def core_usage(data, export, stream):
    """One sweep. Stop the accounting clock while a final switch is uncertain."""
    topology = data["cores"]
    physical = {}
    for i, (_, siblings) in enumerate(topology):
        if not siblings:
            raise ValueError("empty physical core")
        for cpu in siblings:
            if cpu < 0:
                raise ValueError("invalid logical CPU in topology")
            if cpu in physical:
                raise ValueError("duplicate logical CPU in topology")
            physical[cpu] = i
    if not physical:
        raise ValueError("missing CPU topology")
    selected, parts = worker_windows(data, export)
    events = []
    for a, b, thread, cpu, state, _ in data["spans"]:
        if state != "run" or a == b:
            continue
        if cpu not in physical or not 0 <= a < b <= data["duration"]:
            raise ValueError("invalid logical CPU or run interval")
        # Process ends before starts, including handoffs on the same CPU.
        events.extend(((a, 1, cpu, thread), (b, -1, cpu, thread)))
    for a, b in uncertain_intervals(data):
        events.extend(((a, 1, -1, -1), (b, -1, -1, -1)))
    events.sort()
    out = csv.writer(stream, lineterminator="\n")
    out.writerow(["phase", "start_s", "end_s", "excluded_s", "core", "lanes", "empty_s",
                  "solo_s", "shared_s", "cpu_s", "selected_cpu_s", "spread_core_s", "window"])
    running = {}
    busy = [0] * len(topology)
    chosen = [0] * len(topology)
    event = occupied = uncertain = 0
    for start, end, phase, _ in parts:
        wall = start
        known = spread = 0
        last = [0] * len(topology)
        rows = [[0] * 5 for _ in topology]

        def accrue(i):
            dt = known - last[i]
            last[i] = known
            rows[i][min(2, busy[i])] += dt
            rows[i][3] += busy[i] * dt
            rows[i][4] += chosen[i] * dt

        while wall < end:
            t, delta, cpu, tid = events[event] if event < len(events) else (end, 0, 0, 0)
            stop = min(t, end)
            if not uncertain:
                known += stop - wall
                # Each extra sibling needs its own empty core. Never count
                # one free core twice, even on a machine with wider SMT.
                spread += (min(len(running), len(topology)) - occupied) * (stop - wall)
            wall = stop
            if wall == end:
                break
            event += 1
            if cpu == -1:
                uncertain += delta
                continue
            i = physical[cpu]
            accrue(i)
            if delta > 0:
                if cpu in running:
                    raise ValueError("overlapping runs on one logical CPU")
                running[cpu] = tid
                occupied += busy[i] == 0
            else:
                if running.pop(cpu, None) != tid:
                    raise ValueError("unmatched switch out")
                occupied -= busy[i] == 1
            busy[i] += delta
            if tid in selected:
                chosen[i] += delta

        prefix = [phase, *(f"{t / 1e6:.6f}" for t in (start, end, end - start - known))]
        window = f"#window={start},{end}"
        for i, (core, siblings) in enumerate(topology):
            accrue(i)
            out.writerow([*prefix, core, len(siblings), *(f"{v / 1e6:.6f}" for v in rows[i]), "", window])
        totals = [sum(column) for column in zip(*rows)]
        out.writerow([*prefix, "all", len(physical), *(f"{v / 1e6:.6f}" for v in totals),
                      f"{spread / 1e6:.6f}", window])
