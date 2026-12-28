# SPDX-License-Identifier: Apache-2.0
"""Join checker-local scheduler observations with sampled load data."""
from bisect import bisect_right
from collections import defaultdict
from itertools import accumulate


class Allocations:
    """Only classify samples inside the recorded allocation lifetime."""
    def __init__(self, lines):
        regions = defaultdict(list)
        for line in lines:
            tag, time, start, size, name = line.split(" ", 4)
            t, addr, length = int(time), int(start), int(size)
            if tag != "PROOF_RANGE" or length < 0 or t < 0 or addr <= 0:
                raise ValueError("invalid allocation marker")
            spans = regions[addr]
            if length:
                if spans and (spans[-1][1] is None or spans[-1][1] > t):
                    raise ValueError("overlapping allocation lifetime")
                spans.append([t, None, addr + length, name])
            elif spans and spans[-1][1] is None and t >= spans[-1][0]:
                spans[-1][1] = t
            else:
                raise ValueError("unpaired allocation release")
        # A retired base can sit inside a later, larger allocation. Keep
        # searching only while some earlier extent could cover the address.
        bases = sorted(regions)
        ends = [max(span[2] for span in regions[b]) for b in bases]
        self.bases, self.regions = bases, regions
        self.ends = list(accumulate(ends, max))
        self.counts = {}

    def sample(self, t, event):
        # perf_event.h, PERF_MEM_SNOOP_HITM and both remote cache encodings.
        hitm = 0x10 << 19
        remote = (1 << 37) | (0xc00 << 5)
        _, address, source, *_ = event.split()
        addr, bits = int(address, 16), int(source, 16)
        i = bisect_right(self.bases, addr)
        kind = "Unattributed"
        while i and addr < self.ends[i - 1]:
            i -= 1
            for begin, end, stop, name in reversed(self.regions[self.bases[i]]):
                if begin <= t and (end is None or t < end) and addr < stop:
                    kind = name
                    break
            if kind != "Unattributed":
                break
        row = self.counts.setdefault(kind, dict(loads=0, hitm=0, remote_hitm=0))
        row["loads"] += 1
        if bits & hitm:
            row["hitm"] += 1
            row["remote_hitm"] += bool(bits & remote)


def observations(cases, start, allocations):
    result = []
    for index, case in enumerate(cases):
        if "scheduler" not in case:
            continue
        s = dict(case["scheduler"])
        lanes = s["lanes"]
        if len({l["id"] for l in lanes}) != len(lanes):
            raise ValueError("duplicate scheduler lane")
        for lane in lanes:
            if not 0 <= lane["max_ready"] <= lane["max_pending"] <= lane["assigned"]:
                raise ValueError("invalid scheduler queue depths")
            if lane["consumed"] + lane["superseded"] + lane.get("discarded", 0) != lane["delivered"]:
                raise ValueError("incomplete lane deliveries")
        if s["consumed"] > s["snapshots"] or s["reused"] > s["snapshots"]:
            raise ValueError("inconsistent snapshot counts")
        for k in ("delivered", "superseded"):
            s[k] = sum(l[k] for l in lanes)
        if "storage_isolated" in s and not 0 <= s["storage_isolated"] <= s.get("storage_retries", -1):
            raise ValueError("inconsistent storage retry counts")
        if "storage_retries" not in s:
            s["discarded"] = sum(l.get("discarded", 0) for l in lanes)
        s["untouched"] = s["snapshots"] - s["consumed"]
        s["name"], s["case"] = case["name"], index
        published = s.pop("publication_mono_ns", None)
        if published is not None:
            s["published_us"] = round((published - round(start * 1e9)) / 1000)
        if case["pid"] in allocations:
            s["memory"] = allocations[case["pid"]].counts
        caches = case.get("cache_stats", {})
        for name, key in (("premises", "independent_stolen_branch"),
                          ("successors", "stolen_declaration_branch")):
            if key in caches:
                row = caches[key]
                s[name] = dict(stolen=row["hits"], inline=row["misses"])
        result.append(s)
    return result


def tail_service(rows, threads, spans):
    """Clip dispatches to each export's interval, with a single pass over the trace."""
    tails = {}
    for row in rows:
        duration = round((row["tail_ns"] or 0) / 1000)
        if "published_us" in row and duration:
            row["tail_cpu_us"] = row["tail_ready_us"] = 0
            tails[row["case"]] = row, row["published_us"], row["published_us"] + duration
    for a, b, i, _, state, _ in spans:
        tail = tails.get(threads[i][0])
        if tail and state in ("run", "ready"):
            row, start, end = tail
            key = "tail_cpu_us" if state == "run" else "tail_ready_us"
            row[key] += max(0, min(b, end) - max(a, start))
