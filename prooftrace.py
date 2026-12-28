# SPDX-License-Identifier: Apache-2.0
# Adapted from Kefir's prooftrace.py for standalone use. Local digest and UTF-8 HTML output.
"""Thread scheduling for one proof check or one concurrent Arena run.

Spans are [start_us, end_us, thread_index, cpu_or_minus_one, state, detail].
Dots are real CPU samples. Never extrapolate the sample to a whole timeslice.
"""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wait_reason(stack):
    # Describe what switched the task out. Linux SWITCH IN is dispatch,
    # so this interval can include wake-to-run latency as well.
    for state, pattern in (
        ("sync", r"futex|mutex_lock|down_(?:read|write)|rwsem|wait_for_completion"),
        ("io", r"io_schedule|folio_wait|filemap_get_pages|wait_on_page|blk_mq_|"
               r"pipe_(?:read|write)|wait_on_buffer|submit_bio_wait"),
        ("timer", r"nanosleep|hrtimer_sleep|schedule_hrtimeout"),
        ("wait", r"do_wait|poll_schedule_timeout|ep_poll"),
    ):
        for symbol in stack:
            if re.search(pattern, symbol):
                return state, symbol
    site = next((f for f in stack if f not in ("schedule", "__schedule", "[unknown]")), "")
    return "wait", site or "No wait site"


def phase(symbol):
    for key, name in (
        ("::defeq::", "Compare"), ("::positive::", "Compare"), ("::infer::", "Infer"),
        ("::reduce::", "Reduce"),
        ("::eval::", "Evaluate"), ("::parallel::", "Parts"), ("::frozen::", "Batch"),
        ("::decode::", "Decode"), ("::syntax::", "Syntax"), ("::kernel::", "Kernel"),
        ("::normalization::", "Normalize"), ("::validation::", "Validate"),
    ):
        if key in symbol:
            return name
    return "Other"


class Trace:
    def __init__(self, report, cores, source):
        self.cases = sorted(report["results"], key=lambda r: r["start_seconds"])
        self.allocations = {}
        self.duration = round(report["elapsed_seconds"] * 1e6)
        self.duration_ns = round(report["elapsed_seconds"] * 1e9)
        self.cpus = {cpu for _, siblings in cores for cpu in siblings}
        self.cores = cores
        self.source = source
        self.binary = report["checker_sha256"]
        self.cpu_seconds = report.get("child_cpu_seconds")
        self.index = {row["pid"]: i for i, row in enumerate(self.cases)}
        if len(self.index) != len(self.cases):
            raise ValueError("PID reuse within trace")
        self.threads = []
        self.spans = []
        self.samples = []
        self.functions = []
        self.paths = {}
        self.load_samples = []
        self.load_period = None
        self.cycle_period = None
        self.requested_load_period = None
        self.throttles = None
        self.attempts = []
        self.details = {"": 0}
        self.errors = Counter()
        self.live = {}
        self.exit_bounds = None

    def thread(self, pid, tid, role):
        if (pid, tid) in self.live:
            raise ValueError("overlapping thread lifetimes")
        index = len(self.threads)
        self.threads.append([self.index[pid], tid, role])
        self.live[pid, tid] = index
        return index

    def span(self, i, start, end, cpu, state="run", detail=""):
        if start < 0 or end > self.duration or start > end:
            raise ValueError("timestamps outside the recording or out of order")
        if state == "run" and cpu not in self.cpus:
            raise ValueError(f"CPU {cpu} absent from capture topology")
        if end > start:
            self.spans.append([start, end, i, cpu, state,
                               self.details.setdefault(detail, len(self.details))])

    def sample(self, i, when, cpu, stack, *, outer=None):
        site = next((f for f in stack if "kefir::" in f), stack[0] if stack else "[unknown]")
        self.samples.append([when, i, cpu, phase(site), self.details.setdefault(site, len(self.details))])
        if outer is not None:
            self.functions.append([when, i, cpu, phase(outer), self.details.setdefault(outer, len(self.details))])

    def call_path(self, t, thread, cpu, frames):
        if (t, thread, cpu) in self.paths:
            raise ValueError("multiple call paths at one display timestamp")
        self.paths[t, thread, cpu] = [self.details.setdefault(f, len(self.details)) for f in frames]

    def data(self):
        cases = [[r["name"], r["pid"], round(1e6 * r["start_seconds"]),
                  round(1e6 * (r["start_seconds"] + r["seconds"])), r.get("background", False)]
                 for r in self.cases]
        if set(range(len(cases))) != {t[0] for t in self.threads}:
            raise ValueError("missing checker processes")
        if self.errors or self.live:
            raise ValueError(f"incomplete trace, {len(self.live)} open threads, {dict(self.errors)}")
        return dict(cores=self.cores, duration=self.duration, source=self.source, binary=self.binary,
                    cases=cases, threads=self.threads, spans=sorted(self.spans),
                    samples=sorted(self.samples), details=list(self.details),
                    functions=sorted(self.functions),
                    load_samples=sorted(self.load_samples), load_period=self.load_period,
                    cycle_period=self.cycle_period,
                    requested_load_period=self.requested_load_period,
                    throttle_events=self.throttles,
                    attempts=sorted(self.attempts),
                    **({"exit_bounds": self.exit_bounds} if self.exit_bounds else {}))


def dispatches(spans, a, b):
    """Clip the thread's sorted on-CPU intervals to [a, b)."""
    start = max(0, bisect_left(spans, (a,)) - 1)
    for x, y in spans[start:bisect_left(spans, (b,))]:
        if y > a:
            yield max(a, x), min(b, y)


def attempts(trace, origin):
    """Join optional introspection events to scheduler lifetimes, including TID reuse."""
    runs = defaultdict(list)
    for a, b, i, _, state, _ in trace.spans:
        if state == "run":
            runs[i].append((a, b))
    ids = defaultdict(list)
    for i, (case, tid, _) in enumerate(trace.threads):
        if runs[i]:
            ids[case, tid].append(i)
    for case, row in enumerate(trace.cases):
        for line in row.get("attempts", ()):
            tag, tid, begin, end, mode, name, before, steps, ok, label = line.split(" ", 9)
            if (tag != "PROOF_SPAN" or mode not in ("Serial", "Frozen", "Part")
                    or ok not in ("true", "false")):
                raise ValueError("invalid proof marker")
            a, b = (round((int(t) - origin) / 1000) for t in (begin, end))
            matching = [i for i in ids[case, int(tid)]
                        if runs[i][0][0] <= a < b <= runs[i][-1][1]]
            if len(matching) != 1:
                raise ValueError("proof marker outside thread lifetime")
            i, = matching
            # Exclude preemption and sleeps from scheduled proof service.
            service = sum(y - x for x, y in dispatches(runs[i], a, b))
            trace.attempts.append([a, b, i, mode, int(name), int(before),
                                   int(steps), ok == "true", service, label])


HEADER = re.compile(r"^\s*(\d+)/\s*(\d+)\s+\[(\d+)\]\s+(\d+)\.(\d{9}):\s+(.*)")
FORK = re.compile(r"PERF_RECORD_FORK\((\d+):(\d+)\):\((\d+):(\d+)\)")
EXIT = re.compile(r"PERF_RECORD_EXIT\((\d+):(\d+)\)")
LOAD = re.compile(r"mem_load_retired\.l3_miss/period=(\d+),call-graph=no/upp:"
                  r"\s+[0-9a-fA-F]+(?:\s+(.+))?")
LBR = re.compile(r"cycles/period=(\d+),call-graph=lbr/uH?:")
OFFSET = re.compile(r"\+0x[0-9a-fA-F]+$")


def records(lines):
    """Group each sample with its own stack before filtering by checker PID."""
    event = None
    for line in lines:
        if "PERF_RECORD_LOST" in line or line.startswith("LOST "):
            raise ValueError("lost perf events")
        if line.startswith("\t"):
            frame = line.split(None, 1)
            if event and len(frame) == 2:
                event[-1].append((frame[0], frame[1].strip()))
            continue
        if match := HEADER.match(line):
            if event:
                yield event
            pid, tid, cpu, sec, ns, info = match.groups()
            event = (int(pid), int(tid), int(cpu), int(sec) * 10**9 + int(ns), info.strip(), [])
    if event:
        yield event


def occupancy_bounds(duration_ns, cpus, edges, intervals):
    """Bound missing checker service and runnable demand before display rounding."""
    for tail in intervals:
        edges.extend(((tail["start_ns"], 0, 0, 1), (tail["end_ns"], 0, 0, -1)))
    edges.append((duration_ns, 0, 0, 0))
    run = ready = unknown = last = 0
    gap_min = gap_max = short_min = short_max = 0
    for t, running_delta, ready_delta, tail_delta in sorted(edges):
        dt = t - last
        if dt < 0 or t > duration_ns or (dt and not 0 <= run <= cpus):
            raise ValueError("invalid scheduler interval for occupancy bounds")
        # One unfinished thread can fill at most one lane, and only during
        # its own interval. Spare runnable threads cover shortfall first.
        gap = cpus - run
        short = max(0, gap - ready)
        gap_min += dt * max(0, gap - unknown)
        gap_max += dt * gap
        short_min += dt * max(0, short - unknown)
        short_max += dt * short
        run += running_delta
        ready += ready_delta
        unknown += tail_delta
        last = t
    return dict(capacity_gap_ns=[gap_min, gap_max], shortfall_ns=[short_min, short_max])


def linux(trace, start, lines, *, inlines=None, bound_exits=False, parser_thread=None):
    origin = round(start * 1e9)
    # All lifecycle and switch events are on CLOCK_MONOTONIC. FORK runs
    # on the parent CPU, which need not be the child's first CPU.
    active, stopped, stack = {}, {}, {}
    owners, interrupted = {}, {}
    observed, censored, closed = Counter(), [], set()
    edges = []
    for pid, tid, cpu, stamp, event, raw in records(lines):
        key = pid, tid
        # A per-task EXIT records lifetime and can trail the last switch.
        # Keep the first contrary dispatch, even from a filtered-out task.
        # Compare at the raw clock's resolution before rounding for display.
        switch_in = event == "PERF_RECORD_SWITCH IN"
        # A single-threaded launcher (e.g. nice) can exec the checker
        # on the same dispatch. Include its CPU time in the process.
        # Check the dispatch before treating exec as a conflicting owner.
        if event.startswith("PERF_RECORD_COMM exec:") and key in trace.live:
            i = trace.live[key]
            if (tid != pid or i not in active or owners.get(cpu) != i
                    or active[i][0] > stamp or i in interrupted or i in stack
                    or any(p == pid and t != tid for p, t in trace.live)):
                raise ValueError(f"exec outside a single active leader for PID {pid}")
            continue
        if event.startswith(("PERF_RECORD_SWITCH IN", "PERF_RECORD_COMM exec:")):
            if cpu in owners:
                interrupted.setdefault(owners[cpu], (stamp, pid, tid, switch_in))
        if target := EXIT.match(event):
            subject = tuple(map(int, target.groups()))
            if subject != key and (subject in trace.live or key in trace.live):
                raise ValueError(f"ambiguous perf EXIT at {stamp - origin} ns: "
                                 f"header {pid}/{tid}, subject {subject[0]}/{subject[1]}")
        if pid not in trace.index:
            continue
        if inlines and event.startswith("PERF_RECORD_MMAP"):
            inlines.mapping(pid, event)
            continue
        t = round((stamp - origin) / 1000)
        if event.startswith("PERF_RECORD_COMM exec:"):
            i = trace.thread(pid, tid, "Process")
            active[i] = stamp, cpu, False
            owners[cpu] = i
            continue
        if bound_exits and trace.live.get(key) in interrupted and not event.startswith(
                ("PERF_RECORD_EXIT", "PERF_RECORD_SWITCH OUT")):
            raise ValueError(f"additional event for TID {tid} after conflicting dispatch")
        if fork := FORK.match(event):
            proc, child, _, parent = map(int, fork.groups())
            if proc == pid:
                i = trace.thread(pid, child, "Checker" if parent == proc else "Worker")
                closed.discard((pid, child))  # TID reuse starts a new lifetime
                stopped[i] = stamp, "new", "Fork to first dispatch"
            continue
        if key not in trace.live:
            if key in closed:
                raise ValueError(f"additional event for TID {tid} after censored exit")
            continue  # e.g. the Python child before exec
        i = trace.live[key]
        # A dedicated parser can run before any proof job is ready. Match
        # the recorded lifetime, including dispatches before it set its name.
        if (parser_thread is not None and trace.threads[i][2] == "Worker"
                and event == f"PERF_RECORD_COMM: {parser_thread}:{pid}/{tid}"):
            trace.threads[i][2] = "Parser"
        # perf script prints the effective sample period separately from
        # the requested event name. Switch and lifetime records have none.
        period = None
        if event[:1].isdigit():
            count, event = event.split(None, 1)
            period = int(count)
        if bound_exits and event.startswith(("cpu-clock", "cycles/", "mem_load_retired.l3_miss", "cpu/mem-loads")):
            if i not in active or stamp < active[i][0] or cpu != active[i][1]:
                raise ValueError(f"sample contradicts the dispatch of TID {tid}")
        if event.startswith("cpu/mem-loads") and pid in trace.allocations:
            trace.allocations[pid].sample(stamp, event)
        elif hit := LBR.fullmatch(event):
            if not period or period != int(hit[1]) or trace.cycle_period not in (None, period):
                raise ValueError("inconsistent cycle sampling period")
            trace.cycle_period = period
            # Keep an unresolved leaf in the denominator, even when perf
            # resolved one of the callers. Return sites are already adjusted.
            frames = [OFFSET.sub("", name) for _, name in raw]
            trace.sample(i, t, cpu, frames[:1])
            if inlines:
                inlines.stack(pid, raw, frames)
                continue
            callers = [f for f in frames[1:] if "kefir::" in f]
            if callers:
                trace.call_path(t, i, cpu, callers)
        elif event.startswith("cycles/"):
            raise ValueError(f"unrecognized cycle sample {event}")
        elif hit := LOAD.fullmatch(event):
            requested = int(hit[1])
            if (not requested or not period or trace.load_period not in (None, period)
                    or trace.requested_load_period not in (None, requested)):
                raise ValueError("inconsistent load sampling period")
            trace.load_period = period
            trace.requested_load_period = requested
            # Use the sampled IP, including its offset. A stack frame
            # could point at the next instruction or a caller in Kefir.
            site = hit[2] or "[unknown]"
            detail = trace.details.setdefault(site, len(trace.details))
            trace.load_samples.append([t, i, cpu, phase(site), detail])
        elif event.startswith("mem_load_retired.l3_miss"):
            raise ValueError(f"unrecognized load sample {event}")
        elif event.startswith("context-switches"):
            frames = [OFFSET.sub("", name) for _, name in raw]
            stack[i] = (cpu, frames)
        elif event.startswith("cpu-clock"):
            trace.sample(i, t, cpu, [OFFSET.sub("", name) for _, name in raw])
        elif event.startswith("PERF_RECORD_SWITCH IN"):
            if i not in stopped:
                trace.errors["unmatched switch in"] += 1
                continue
            off, reason, site = stopped.pop(i)
            trace.span(i, round((off - origin) / 1000), t, -1, reason, site)
            if bound_exits and reason == "ready":
                edges.extend(((off - origin, 0, 1, 0), (stamp - origin, 0, -1, 0)))
            active[i] = stamp, cpu, switch_in
            owners[cpu] = i
        elif event.startswith(("PERF_RECORD_SWITCH OUT", "PERF_RECORD_EXIT")):
            if i not in active:
                trace.errors["unmatched switch out"] += 1
                continue
            on, previous, dispatched = active.pop(i)
            if owners.get(previous) == i:
                del owners[previous]
            if stamp < on:
                raise ValueError("out-of-order scheduler timestamps")
            if previous != cpu:
                case, _, role = trace.threads[i]
                name = trace.cases[case]["name"]
                end = "EXIT" if event.startswith("PERF_RECORD_EXIT") else "SWITCH OUT"
                raise ValueError(
                    f"CPU changed without a switch for {name!r} {role} TID {tid}. "
                    f"Run started on logical CPU {previous} at {on - origin} ns. "
                    f"{end} was on CPU {cpu} at {stamp - origin} ns "
                    f"({stamp - on} ns later). Re-record the trace.")
            if conflict := interrupted.pop(i, None):
                at, other_pid, other_tid, other_dispatched = conflict
                if bound_exits and at > stamp:
                    raise ValueError("out-of-order scheduler timestamps")
                # Never clip the run to the next dispatch. The missing task
                # could leave earlier or return before EXIT. Its entire final
                # interval is one unknown thread, on no known CPU.
                if (bound_exits and dispatched and other_dispatched and target
                        and re.fullmatch(r":\(\d+:\d+\)", event[target.end():])
                        and previous == cpu and cpu in trace.cpus and i not in stack
                        and tid != other_tid and origin <= on < at < stamp):
                    trace.span(i, round((on - origin) / 1000), t, -1, "unknown",
                               "Final dispatch to exit · missing switch")
                    censored.append(dict(
                        thread=i, name=trace.cases[trace.index[pid]]["name"], pid=pid, tid=tid,
                        start_cpu=cpu, start_ns=on - origin, end_ns=stamp - origin,
                        conflict_ns=at - origin, conflict_pid=other_pid, conflict_tid=other_tid))
                    closed.add(key)
                    del trace.live[key]
                    continue
                if at < stamp:
                    case, _, role = trace.threads[i]
                    name = trace.cases[case]["name"]
                    other = (trace.cases[trace.index[other_pid]]["name"]
                             if other_pid in trace.index else "outside checker set")
                    end = "EXIT" if event.startswith("PERF_RECORD_EXIT") else "SWITCH OUT"
                    raise ValueError(
                        f"overlapping threads on one logical CPU {previous}: "
                        f"{name!r} {role} TID {tid} started at {on - origin} ns, "
                        f"but {other!r} TID {other_tid} dispatched at {at - origin} ns "
                        f"before {end} at {stamp - origin} ns for TID {tid}. "
                        "No intervening SWITCH OUT was recorded. Re-record the trace.")
            trace.span(i, round((on - origin) / 1000), t, cpu)
            if bound_exits:
                observed[cpu] += stamp - on
                edges.extend(((on - origin, 1, 0, 0), (stamp - origin, -1, 0, 0)))
            where, frames = stack.pop(i, (None, []))
            if event.startswith("PERF_RECORD_EXIT"):
                del trace.live[key]
            elif "preempt" in event:
                stopped[i] = stamp, "ready", "Preempted"
            else:
                stopped[i] = stamp, *wait_reason(frames if where == cpu else [])
    if censored:
        if any(r.get("attempts") for r in trace.cases):
            raise ValueError("proof marker analysis requires a trace without censored exits")
        # Use raw nanoseconds: rounding each endpoint separately can shrink
        # the bound. Sum even simultaneous tails, one possible CPU per TID.
        upper = sum(row["end_ns"] - row["start_ns"] for row in censored)
        trace.exit_bounds = dict(
            intervals=sorted(censored, key=lambda row: row["start_ns"]),
            censored_cpu_upper_ns=upper, observed_cpu_ns=observed.total(),
            observed_by_cpu_ns={str(c): observed[c] for c in sorted(trace.cpus)},
            **occupancy_bounds(trace.duration_ns, len(trace.cpus), edges, censored))
    if parser_thread is not None and not any(t[2] == "Parser" for t in trace.threads):
        raise ValueError(f"no helper with recorded thread name {parser_thread!r}")
    if inlines:
        inlines.expand(trace)
    if any(r.get("attempts") for r in trace.cases):
        attempts(trace, origin)
    return trace


def read_linux(directory, *, inline=False, bound_exits=False, parser_thread=None):
    report = json.loads((directory / "arena.json").read_text())
    if "checker_path" in report:
        if digest(Path(report["checker_path"])) != report["checker_sha256"]:
            raise ValueError("checker changed before symbolization")
    cores = json.loads((directory / "cores.json").read_text())
    trace = Trace(report, cores, "Linux perf")
    from scheduler import Allocations, observations, tail_service
    trace.allocations = {r["pid"]: Allocations(r["allocation_ranges"])
                         for r in trace.cases if "allocation_ranges" in r}
    fields = "pid,tid,cpu,time,period,event,ip,sym,symoff"
    # Keep the standard event stream and decode load addresses in the
    # same pass, after the checker exec and process filters.
    formats = ["-F", fields]
    if trace.allocations:
        formats = ["-F", "sw:" + fields, "-F", "raw:pid,tid,cpu,time,period,event,addr,data_src"]
    command = [
        "perf", "script", "--ns", "--show-switch-events", "--show-task-events",
        "--show-lost-events", "--no-inline",
        *formats,
        "-i", str(directory / "perf.data"),
    ]
    inlines = None
    if inline:
        from inline import Inlines
        if "checker_path" not in report:
            raise ValueError("--inline needs the original checker path")
        inlines = Inlines(Path(report["checker_path"]))
        command.append("--show-mmap-events")
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, errors="replace") as proc:
        linux(trace, report["monotonic_start"], proc.stdout, inlines=inlines,
              bound_exits=bound_exits, parser_thread=parser_thread)
    if proc.returncode:
        raise ValueError(f"perf script exited with {proc.returncode}")
    trace.scheduler = observations(trace.cases, report["monotonic_start"], trace.allocations)
    if trace.scheduler and not trace.exit_bounds:
        tail_service(trace.scheduler, trace.threads, trace.spans)
    requested = directory / "lbr-period.txt"
    if requested.exists() and (trace.cycle_period != int(requested.read_text()) or not trace.paths):
        raise ValueError("missing LBR caller samples or wrong cycle period")
    # perf script does not print throttling in its normal text output.
    # This aggregate includes all events and the runner, even when the
    # timeline itself is filtered to just one export.
    stats = subprocess.run(
        ["perf", "report", "--stdio", "--stats", "-i", str(directory / "perf.data")],
        env={**os.environ, "LC_ALL": "C"}, capture_output=True, text=True, errors="replace",
    )
    if not stats.returncode and "Aggregated stats:" in stats.stdout:
        count = re.search(r"^\s*THROTTLE events:\s*(\d+)", stats.stdout, re.M)
        trace.throttles = int(count[1]) if count else 0
    return trace


def export_stats(data):
    """Preserve phase boundaries without adding timers to the proof code."""
    by_case = defaultdict(dict)
    for a, b, i, _, state, _ in data["spans"]:
        if state == "run":
            case, _, _ = data["threads"][i]
            thread = by_case[case].setdefault(i, [a, b, 0])
            thread[1] = b
            thread[2] += b - a
    result, tails = [], []
    for case, threads in by_case.items():
        name, _, start, end, _ = data["cases"][case]
        workers = {i: v for i, v in threads.items() if data["threads"][i][2] == "Worker"}
        row = dict(name=name, start_s=start / 1e6, finish_s=end / 1e6,
                   scheduled_s=sum(v[2] for v in threads.values()) / 1e6)
        if workers:
            finishes = sorted((v[1], i) for i, v in workers.items())
            last, thread = finishes[-1]
            row.update(first_worker_s=min(v[0] for v in workers.values()) / 1e6,
                       last_worker_s=last / 1e6,
                       worker_service_s=sorted(v[2] / 1e6 for v in workers.values()))
            if len(workers) > 1:
                start = finishes[-2][0]
                row["last_two_finishes_apart_s"] = (last - start) / 1e6
                tails.append((start, last, thread))
        result.append(row)
    return sorted(result, key=lambda r: -r["scheduled_s"]), tails


def shortfalls(data, windows):
    """Find the work still running in the biggest gaps across all checkers."""
    spans = data["spans"]
    samples = data["samples"]
    # The selected gaps are disjoint. A long-running thread can span
    # more than one. Walk the sorted spans once and clip it to each gap
    # in turn, preserving first-seen order on ties.
    selected = sorted(windows, reverse=True)[:12]
    pending = sorted(selected, key=lambda row: row[1])
    services = {start: Counter() for _, start, _ in selected}
    first = 0
    for a, b, i, _, state, _ in spans:
        if state != "run":
            continue
        while first < len(pending) and pending[first][2] <= a:
            first += 1
        if first == len(pending):
            break
        j = first
        while j < len(pending) and pending[j][1] < b:
            _, start, end = pending[j]
            services[start][i] += min(b, end) - max(a, start)
            j += 1
    result = []
    for loss, start, end in selected:
        service = services[start]
        threads = []
        for i, dt in service.most_common(3):
            case, tid, role = data["threads"][i]
            threads.append(dict(name=data["cases"][case][0], tid=tid, role=role, run_s=dt / 1e6))
        dots = samples[bisect_left(samples, [start]):bisect_left(samples, [end])]
        sites = Counter(data["details"][site] for _, _, _, _, site in dots)
        result.append(dict(start_s=start / 1e6, end_s=end / 1e6, shortfall_s=loss / 1e6,
                           busiest=threads, samples=len(dots), sites=dict(sites.most_common(5))))
    return result


def shortfall_shares(data, curve, tails):
    """Attribute spare capacity equally to the threads running at that instant.

    Clip both named attempts and unnamed worker tails to actual dispatches.
    A tail may include sleeping, preemption or a later worker's startup.
    Leave intervals without a running thread unattributed.
    """
    if not curve:
        return [], []

    def at(t):
        i = bisect_left(curve, (t,)) - 1
        if i < 0:
            return 0
        start, total, rate = curve[i]
        return total + (t - start) * rate

    runs = defaultdict(list)
    for a, b, i, _, state, _ in data["spans"]:
        if state == "run":
            runs[i].append((a, b))

    def measure(a, b, i):
        service = amount = 0
        for x, y in dispatches(runs[i], a, b):
            service += y - x
            amount += at(y) - at(x)
        return service, round(amount)

    shares = [measure(a, b, i)[1] for a, b, i, *_ in data["attempts"]]
    ranked = []
    for a, b, i in tails:
        case, tid, _ = data["threads"][i]
        run, share = measure(a, b, i)
        ranked.append(dict(name=data["cases"][case][0], tid=tid, start_s=a / 1e6,
                           end_s=b / 1e6, run_s=run / 1e6, shortfall_share_s=share / 1e6))
    return shares, sorted(ranked, key=lambda r: -r["shortfall_share_s"])


def wait_overlap(data, gaps):
    """How many empty slots coincide with waits after accounting for ready work?

    Cap every group by the simultaneous shortfall. Compute the combined
    value independently because two groups can overlap the same empty slot.
    """
    events = []
    totals = Counter()
    groups = {}
    for index, (a, b, i, _, state, _) in enumerate(data["spans"]):
        if state in ("run", "ready", "new"):
            continue
        key = data["threads"][i][2], state
        groups[index] = key
        totals[key] += b - a
        events.extend(((a, 1, index), (b, -1, index)))
    for a, b, missing, _ in gaps:
        if missing:
            events.extend(((a, missing, -1), (b, -missing, -1)))

    active, overlap = Counter(), Counter()
    starts, best = {}, {}
    prev = missing = combined = exposed = 0
    for t, change, index in sorted(events):
        if t > prev and missing:
            # Integrate real time with any shortfall for each individual
            # span, and CPU time with a waiter for each group.
            dt = t - prev
            exposed += dt
            combined += dt * min(missing, active.total())
            for key, count in active.items():
                overlap[key] += dt * min(missing, count)
        prev = t
        if index == -1:
            missing += change
            continue
        key = groups[index]
        active[key] += change
        if change > 0:
            starts[index] = exposed
        else:
            duration = exposed - starts.pop(index)
            if duration and (key not in best or duration > best[key][0]):
                best[key] = duration, index

    rows = []
    for key in sorted(totals, key=lambda k: (-overlap[k], -totals[k], k)):
        role, state = key
        row = dict(role=role, state=state, thread_s=totals[key] / 1e6,
                   overlap_s=overlap[key] / 1e6)
        if key in best:
            duration, index = best[key]
            a, b, i, _, _, site = data["spans"][index]
            case, tid, _ = data["threads"][i]
            row["example"] = dict(name=data["cases"][case][0], tid=tid,
                                  site=data["details"][site], start_s=a / 1e6,
                                  end_s=b / 1e6, exposed_s=duration / 1e6)
        rows.append(row)
    return dict(combined_s=combined / 1e6, groups=rows)


def parser_overlap(physical, reader, runs):
    """Partition parser CPU, not wall time. Multiple helpers can run at once."""
    service = Counter()
    first = 0
    for a, b, cpu in runs:
        # Both lists are in start order. Only skip reader intervals
        # that cannot intersect this or any later parser run.
        while first < len(reader) and reader[first][1] <= a:
            first += 1
        i = first
        missing = b - a
        while i < len(reader) and reader[i][0] < b:
            x, y, other, state = reader[i]
            i += 1
            dt = min(b, y) - max(a, x)
            if dt <= 0:
                continue
            if state == "run":
                # summarize() already rejects two claims on the same CPU.
                state = "sibling" if physical[cpu] == physical[other] else "different_core"
            elif state not in ("new", "ready"):
                state = "waiting"
            service[state] += dt
            missing -= dt
        if missing < 0:
            raise ValueError("overlapping reader times during parser run")
        service["unseen"] += missing
    return dict(run_s=service.total() / 1e6, **{
        key + "_s": service[key] / 1e6
        for key in ("sibling", "different_core", "ready", "waiting", "new", "unseen")
    })


def launches(data, physical, shared, first, reader_spans):
    """Partition elapsed time up to the first worker dispatch, once per export."""
    clocks, readers = defaultdict(Counter), defaultdict(set)
    helpers = {case for case, _, role in data["threads"] if role == "Parser"}
    parser, reader = defaultdict(list), defaultdict(list)
    for a, b, i, cpu, state, _ in reader_spans:
        case = data["threads"][i][0]
        if case not in first:
            continue
        a, b = max(a, data["cases"][case][2]), min(b, first[case])
        if a >= b:
            continue
        if case in helpers:
            if data["threads"][i][2] == "Parser":
                if state == "run":
                    parser[case].append((a, b, cpu))
                continue
            reader[case].append((a, b, cpu, state))
        readers[case].add(i)
        clock = clocks[case]
        clock[state] += b - a
        if state == "run":
            # Core occupancy >= 2 already includes this thread. Even
            # on wider SMT, charge at most one sibling per running instant.
            for x, y in dispatches(shared[physical[cpu]], a, b):
                clock["shared"] += y - x

    rows = []
    for case, times in clocks.items():
        # A single timeline cannot partition concurrent reader lifetimes.
        if len(readers[case]) != 1:
            continue
        name, _, start, *_ = data["cases"][case]
        end = first[case]
        shared_us = times.pop("shared", 0)
        unseen = end - start - times.total()
        if unseen < 0 or shared_us > times["run"]:
            raise ValueError("overlapping reader times")
        rows.append(dict(name=name, start_s=start / 1e6, end_s=end / 1e6,
                         delay_s=(end - start) / 1e6, run_s=times["run"] / 1e6,
                         shared_s=shared_us / 1e6, ready_s=times["ready"] / 1e6,
                         io_s=times["io"] / 1e6, sync_s=times["sync"] / 1e6,
                         other_s=(times.total() - sum(times[k] for k in
                                  ("run", "ready", "io", "sync"))) / 1e6,
                         unseen_s=unseen / 1e6))
        if case in parser:
            rows[-1]["parser_cpu"] = parser_overlap(physical, reader[case], parser[case])
    return sorted(rows, key=lambda r: -r["delay_s"])


def cpu_conflict(data, cpu, when):
    """Identify the conflicting claims only on the error path."""
    claims = []
    until = data["duration"]
    for start, end, thread, lane, state, _ in data["spans"]:
        if lane != cpu or state != "run" or not start <= when < end:
            continue
        case, tid, role = data["threads"][thread]
        name = data["cases"][case][0]
        claims.append(f"{name!r} {role} TID {tid} [{start}, {end})")
        until = min(until, end)
        if len(claims) == 2:
            break
    return (f"overlapping threads on one logical CPU {cpu} at {when} us "
            f"({until - when} us in common) between " + " and ".join(claims))


def summarize(data, child_cpu=None, *, gap_slices=None):
    """Integrate switch edges, including time before/after all checkers.

    Missing checker time is a capacity bound. Even when ready threads exist,
    the OS can be running other programs, interrupts, or the tracer itself.
    """
    if bounds := data.get("exit_bounds"):
        if gap_slices is not None:
            raise ValueError("exact gap analysis requires a trace without censored exits")
        last = {}
        for a, b, _, cpu, state, _ in data["spans"]:
            if state == "run":
                if a < last.get(cpu, 0):
                    raise ValueError(cpu_conflict(data, cpu, a))
                last[cpu] = b
        return dict(source=data["source"], binary=data["binary"], cases=len(data["cases"]),
                    threads=len(data["threads"]), wall_s=data["duration"] / 1e6,
                    child_cpu_s=child_cpu, exit_bounds=bounds, cycle_period=data["cycle_period"],
                    load_period=data["load_period"], throttle_events=data["throttle_events"],
                    phase_samples=dict(Counter(point[3] for point in data["samples"])))
    if gap_slices is None:
        gap_slices = []
    physical = {c: name for name, cpus in data["cores"] for c in cpus}
    duration = data["duration"]
    service, by_role, slices = Counter(), defaultdict(Counter), []
    first, reader_spans = {}, []
    for span in data["spans"]:
        a, b, i, c, state, _ = span
        case, _, role = data["threads"][i]
        by_role[role][state] += b - a
        if role in ("Checker", "Parser") and case not in first:
            reader_spans.append(span)
        if state == "run":
            service[c] += b - a
            if role == "Worker" and case not in first and b > a:
                first[case] = a
        if state in ("run", "ready"):
            slices.extend(((a, 1, c), (b, -1, c)))

    # Relate gaps to visible teams. File lifetimes alone obscure the
    # difference between a reader with pending proofs and a worker tail.
    exports, tails = export_stats(data)
    locations = Counter(data["details"][site] for _, _, _, _, site in data["samples"])
    teams = defaultdict(list)
    for row in exports:
        if "first_worker_s" in row:
            for key in ("first_worker_s", "last_worker_s"):
                teams[round(row[key] * 1e6)].append(row["name"])
    active_teams = set()
    periods = []
    period_start = lost = ready_lost = 0
    busy, running, distribution = Counter(), set(), Counter()
    holes = []
    shared, since = defaultdict(list), {}
    deficits = []
    curve = []
    total = 0
    start = loss = 0
    last = dict.fromkeys(physical.values(), 0)
    ready = prev = missing_ready = 0
    slices.extend((t, 0, -1) for t in {*teams, duration})
    slices.sort()
    for t, change, c in slices:
        dt = t - prev
        distribution[len(running)] += dt
        gaps = len(physical) - len(running)
        covered = min(ready, gaps)
        lost += dt * gaps
        ready_lost += dt * covered
        # Integrate before binning for display. A queue surplus in the
        # second half of a pixel cannot fill a gap in the first half.
        if dt and gaps:
            if gap_slices and gap_slices[-1][1:] == [prev, gaps - covered, covered]:
                gap_slices[-1][1] = t
            else:
                gap_slices.append([prev, t, gaps - covered, covered])
        if dt and (data["attempts"] or tails):
            rate = max(0, gaps - ready) / len(running) if running else 0
            if not curve or rate != curve[-1][2]:
                curve.append((prev, total, rate))
            total += rate * dt
        # Join consecutive intervals until enough threads are visibly
        # running or ready. Simultaneous migrations take no elapsed time.
        if dt and gaps > ready:
            if not loss:
                start = prev
            loss += dt * (gaps - ready)
        elif dt and loss:
            deficits.append((loss, start, prev))
            loss = 0
        prev = t
        if not change:
            periods.append(dict(start_s=period_start / 1e6, end_s=t / 1e6,
                                teams=sorted(active_teams), gap_s=lost / 1e6,
                                gap_with_ready_s=ready_lost / 1e6))
            missing_ready += ready_lost
            for name in teams[t]:
                active_teams.symmetric_difference_update([name])
            period_start, lost, ready_lost = t, 0, 0
            continue
        if c < 0:
            ready += change
            continue
        core = physical[c]
        if change == 1:
            if c in running:
                raise ValueError(cpu_conflict(data, c, t))
            if busy[core] == 0 and t > last[core]:
                holes.append((t - last[core], last[core], core))
            running.add(c)
        else:
            running.remove(c)
            last[core] = t
        busy[core] += change
        if change == 1 and busy[core] == 2:
            since[core] = t
        elif change == -1 and busy[core] == 1 and t > since[core]:
            shared[core].append((since[core], t))
    del slices
    if loss:
        deficits.append((loss, start, duration))
    for core, t in last.items():
        if t < duration:
            holes.append((duration - t, t, core))

    def seconds(n):
        return round(n / 1e6, 6)

    def describe(index):
        a, b, i, mode, name, before, steps, ok, service, label = data["attempts"][index]
        case, tid, _ = data["threads"][i]
        return dict(name=data["cases"][case][0], tid=tid, declaration=label,
                    mode=mode, name_id=name, before=before, steps=steps, success=ok,
                    start_s=seconds(a), end_s=seconds(b), run_s=seconds(service),
                    shortfall_share_s=seconds(shares[index]))

    shares, ranked_tails = shortfall_shares(data, curve, tails)
    indices = range(len(data["attempts"]))
    busiest = sorted(indices, key=lambda i: -data["attempts"][i][8])
    exposed = sorted(busiest, key=lambda i: -shares[i])
    return dict(
        source=data["source"], binary=data["binary"], cases=len(data["cases"]),
        threads=len(data["threads"]), wall_s=seconds(duration), child_cpu_s=child_cpu,
        scheduled_s=seconds(sum(service.values())),
        capacity_gap_s=seconds(duration * len(physical) - sum(service.values())),
        gap_with_ready_s=seconds(missing_ready),
        shortfall_s=seconds(sum(v for v, _, _ in deficits)),
        wait_overlap=wait_overlap(data, gap_slices),
        largest_shortfalls=shortfalls(data, deficits),
        full_core_gap_s=seconds(sum(d for d, _, _ in holes)),
        by_cpu_s={c: seconds(service[c]) for c in sorted(physical)},
        time_at_concurrency_s={n: seconds(dt) for n, dt in sorted(distribution.items())},
        thread_seconds={k: {s: seconds(dt) for s, dt in sorted(v.items())}
                        for k, v in sorted(by_role.items())},
        phase_samples=dict(Counter(point[3] for point in data["samples"])),
        top_sample_locations=dict(locations.most_common(12)),
        top_functions=dict(Counter(data["details"][s[-1]] for s in data["functions"]).most_common(12)),
        load_period=data["load_period"],
        cycle_period=data["cycle_period"],
        requested_load_period=data["requested_load_period"],
        throttle_events=data["throttle_events"],
        load_samples=len(data["load_samples"]),
        top_load_locations=dict(Counter(data["details"][s[-1]]
                                        for s in data["load_samples"]).most_common(12)),
        launches=launches(data, physical, shared, first, reader_spans),
        largest_exports=exports[:12],
        worker_tails=ranked_tails,
        long_attempts=len(data["attempts"]),
        attempt_shares_us=shares,
        busiest_attempts=[describe(i) for i in busiest[:12]],
        most_exposed_attempts=[describe(i) for i in exposed[:12] if shares[i]],
        team_windows=periods,
        largest_core_gaps=[dict(core=core, start_s=seconds(a), duration_s=seconds(d))
                           for d, a, core in sorted(holes, reverse=True)[:12]],
    )


def windows_wait(state, reason):
    if state in (1, 3, 7):
        return "ready", "Ready at switch out"
    if state == 5:
        if reason in (4, 11):
            return "timer", "DelayExecution"
        if reason in (2, 9, 19):
            return "io", "PageOut" if reason == 19 else "PageIn"
        if reason in (14, 20, 21, 27, 28, 29, 34, 35, 36):
            return "sync", f"Windows wait reason {reason}"
    return "wait", f"Windows state {state}, reason {reason}"


def windows(info, lines, *, window=False):
    marker, qpc = next(lines).split()
    if marker != "QPC" or int(qpc) <= 0:
        raise ValueError("missing QPC frequency")
    pid, start, end = info["target"]
    cores = []
    for line in lines:
        kind, *fields = line.split()
        if kind == "P":
            if list(map(int, fields)) != [pid, start, end]:
                raise ValueError("wrong ETW target")
            break
        if kind != "C" or not fields:
            raise ValueError("invalid core mask")
        cores.append([f"Core {len(cores)}", list(map(int, fields))])
    duration = (end - start) / int(qpc)
    row = dict(name=info["name"], pid=pid, start_seconds=0, seconds=duration)
    trace = Trace(dict(results=[row], elapsed_seconds=duration, checker_sha256=info["checker_sha256"]),
                  cores, "Windows ETW (live)" if window else "Windows ETW")
    active, stopped = {}, {}
    switched = 0
    for line in lines:
        if line.strip() == "complete":
            break
        kind, *fields = line.split()
        tick, tid, cpu, state, reason = map(int, fields)
        t = round((tick - start) * 1e6 / int(qpc))
        key = pid, tid
        if kind == "I":
            if tid in active:
                raise ValueError("unmatched dispatch")
            if tid in stopped:
                off, why, site = stopped.pop(tid)
                i = trace.live[key]
                trace.span(i, off, t, -1, why, site)
            else:
                i = trace.thread(pid, tid, "Thread")
            active[tid] = t, cpu
        elif kind == "O":
            # A fixed window can begin during a dispatch. The first
            # switch-out establishes the CPU back to the window boundary.
            if window and key not in trace.live:
                trace.thread(pid, tid, "Thread")
                active[tid] = 0, cpu
            if tid not in active or active[tid][1] != cpu:
                raise ValueError("missing dispatch or CPU mismatch")
            switched += 1
            on, _ = active.pop(tid)
            trace.span(trace.live[key], on, t, cpu)
            if state == 4:
                del trace.live[key]
            else:
                stopped[tid] = t, *windows_wait(state, reason)
        elif kind == "R":
            if tid in stopped and stopped[tid][1] != "ready":
                off, why, site = stopped[tid]
                trace.span(trace.live[key], off, t, -1, why, site)
                stopped[tid] = t, "ready", "ReadyThread to dispatch"
        else:
            raise ValueError("unknown ETW event")
    else:
        raise ValueError("incomplete ETW stream")
    if window:
        for tid, (on, cpu) in active.items():
            trace.span(trace.live.pop((pid, tid)), on, trace.duration, cpu)
    elif active or switched != info["switches"]:
        raise ValueError("incomplete CPU slices")
    # No inferred wait beyond the last switch out. The matching checker
    # process has already exited when the collector closes the trace.
    for tid in stopped:
        del trace.live[pid, tid]
    return trace


def bounded_occupancy(data):
    """Samples remain real. Classify only outside every censored interval."""
    tails = data["exit_bounds"]["intervals"]
    starts = sorted(r["start_ns"] for r in tails)
    ends = sorted(r["end_ns"] for r in tails)
    n = sum(len(cpus) for _, cpus in data["cores"])
    edges = {s: ([], []) for s in ("run", "ready")}
    for a, b, _, _, state, _ in data["spans"]:
        if state in edges:
            edges[state][0].append(a)
            edges[state][1].append(b)
    for _, closing in edges.values():
        closing.sort()  # opening times already follow the sorted timeline

    def classify(t):
        # A displayed point can differ by half a microsecond on either side.
        if bisect_right(starts, t * 1000 + 500) > bisect_right(ends, t * 1000 - 500):
            return "unknown"
        run, ready = (bisect_right(a, t) - bisect_right(b, t) for a, b in edges.values())
        return "full" if run == n else "ready" if run + ready >= n else "shortfall"
    return classify


def classify_samples(data):
    """Tag each point with the global scheduler state before display binning."""
    bounded = bounded_occupancy(data) if data.get("exit_bounds") else None
    gaps = [] if bounded else data["gap_slices"]
    profiles = {}
    for event in ("samples", "functions", "load_samples"):
        if not data[event]:
            continue
        counts = defaultdict(Counter)
        index = 0
        for dot in data[event]:
            t, _, _, _, site = dot
            while index < len(gaps) and gaps[index][1] <= t:
                index += 1
            state = "full"
            if not 0 <= t < data["duration"]:
                state = "outside"
            elif bounded:
                state = bounded(t)
            elif index < len(gaps) and gaps[index][0] <= t:
                state = "shortfall" if gaps[index][2] else "ready"
            dot.append(state)
            counts[state][data["details"][site]] += 1
        profiles[event] = {
            state: dict(count=sites.total(), locations=dict(sites.most_common(12)))
            for state, sites in counts.items()
        }
    return profiles


def attach_paths(data, paths):
    """Filter either inline or enclosing locations by the same caller."""
    for points in (data["samples"], data["functions"]):
        if not points:
            continue
        attached = 0
        for point in points:
            if stack := paths.get(tuple(point[:3])):
                point.append(stack)
                attached += 1
        if attached != len(paths):
            raise ValueError("call paths do not identify unique samples")
    hits = Counter(data["details"][i] for stack in paths.values() for i in set(stack))
    return dict(matched=len(paths), samples=len(data["samples"]), callers=dict(hits.most_common()))


def render(directory, *, image=None, inline=False, bound_exits=False, parser_thread=None):
    if parser_thread is not None and (not parser_thread or any(
            (directory / name).exists() for name in ("slice.json", "windows.json"))):
        raise ValueError("--parser-thread requires a Linux perf capture and a thread name")
    if bound_exits and any((directory / name).exists() for name in ("slice.json", "windows.json")):
        raise ValueError("--bound-exits requires a Linux perf capture")
    if inline and not (directory / "lbr-period.txt").is_file():
        raise ValueError("--inline requires a Linux LBR capture")
    if (directory / "slice.json").exists():
        from live import read_slice
        trace = read_slice(directory, image)
    elif image is not None:
        raise ValueError("--image is for live ETW slices only")
    elif (directory / "windows.json").exists():
        with (directory / "switches.txt").open() as raw:
            trace = windows(json.loads((directory / "windows.json").read_text()), raw)
    else:
        trace = read_linux(directory, inline=inline, bound_exits=bound_exits,
                           parser_thread=parser_thread)
    data = trace.data()
    if trace.exit_bounds:
        summary = summarize(data, trace.cpu_seconds)
    else:
        data["gap_slices"] = []
        summary = summarize(data, trace.cpu_seconds, gap_slices=data["gap_slices"])
        for row, share in zip(data["attempts"], summary.pop("attempt_shares_us"), strict=True):
            row.append(share)
        data["windows"] = summary["team_windows"]
        data["shortfalls"] = summary["largest_shortfalls"]
        data["wait_overlap"] = summary["wait_overlap"]
        data["tails"] = summary["worker_tails"]
    if getattr(trace, "scheduler", None):
        summary["scheduler"] = data["scheduler"] = trace.scheduler
    summary["samples_by_occupancy"] = classify_samples(data)
    if trace.paths:
        summary["call_stacks"] = attach_paths(data, trace.paths)
    (directory / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    template = Path(__file__).with_name("prooftrace.html").read_text(encoding="utf-8")
    # Untrusted symbols and case names stay in a data blob and are only
    # rendered via textContent or canvas. No HTTP server or CDN required.
    raw = json.dumps(data, separators=(",", ":")).encode()
    payload = base64.b64encode(gzip.compress(raw, compresslevel=3, mtime=0)).decode()
    (directory / "timeline.html").write_text(template.replace("@TRACE@", payload), encoding="utf-8")
    return summary
