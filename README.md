# Kefir Proofiler

See where [Kefir](https://github.com/SaveTheRbtz/kefir) spends time checking Lean proofs.
Follow a proof across CPU cores, find the worker that finishes last, and see whether
a wait left any cores without work.

**Already have a `timeline.html`?** Open it in a recent browser. The data and viewer
are in the file. It works offline.

![Three proof exports share eight logical CPUs. The red gap grows near the end as Init and Reachability finish.](images/overview.png)

## Try it in a minute

You need Python 3.11 or newer to turn a recording into a timeline. The example
uses a simulated one-second recording. It runs on any platform with the Python
standard library.

```sh
git clone https://github.com/SaveTheRbtz/kefir-proofiler.git
cd kefir-proofiler
python3 proofiler.py render example
```

On Windows, use `py -3` in place of `python3`. Open **`example/timeline.html`**.

1. Expand **Waits across the full run**. The three threads spent 660 ms waiting
   for synchronization. Only 170 ms of those waits overlapped a shortage of work.
2. Click the **140.00 ms** example in the **Sync** row. Hover over the purple
   wait to see which thread slept and why.
3. Drag across a shorter interval to zoom. Double-click the plot or choose
   **Full run** to start over.

## Find the last busy worker

In the Linux recording above, look at **Global gap**. Red marks capacity that
visible runnable checker threads could not fill. Amber means there was a thread
ready to run. Other programs can use an empty lane.

The **Elapsed time** bar puts the gaps in seconds. Each part is CPU time
divided by the number of logical CPUs. Here the checker used 59.01 CPU-seconds
on eight CPUs. Even with every lane busy, the same amount of work would need
7.38 seconds. Some of the remaining 1.87 seconds may be unavoidable.

Drag to zoom. The bar follows the visible interval and always counts all exports,
even when you focus on one thread.

Under **Last worker in each export**, choose **std**. Select **Unfilled gap**
in the sample filter to see where the checker was working during the gap.

![The last 301 milliseconds of the Std worker show activity on CPU 3 while the other seven lanes are empty.](images/std-tail.png)

For about 301 ms, one logical CPU ran Std while the other seven had almost no
checker work. This is a useful place to look for a long proof. Hover over the
sample dots to see which functions ran. Use **Link to interval** to bookmark
this part of the recording.

| Question | Where to look |
| --- | --- |
| Did another export fill the gap? | Select an export. **Global gap** still covers every export. |
| Was a thread ready, asleep, or waiting for I/O? | Select the export and hover over its thread lanes. |
| What ran while the machine was busy? | Choose **All CPUs running** in the sample filter. |
| Did the wait delay the run? | Check **Gap overlap**. Several waits can cover the same gap. Measure a change separately to establish its effect. |

Controls appear when the recording contains the corresponding events.

## Open your own recording

Use [Kefir’s recording guide](https://github.com/SaveTheRbtz/kefir/blob/main/scripts/bench/README.md#proof-timelines)
to capture a run. Give Proofiler the **folder** containing the recording.

```sh
python3 proofiler.py render recordings/before
```

Open `recordings/before/timeline.html`. Keep `summary.json` if you want to
compare runs. Rendering again replaces both generated files.

- **Linux perf** requires `perf.data`, `arena.json`, `cores.json` and the
  `perf` command. Keep the original checker executable at its recorded path
  until rendering finishes.
- **Windows ETW** requires `windows.json` and `switches.txt`.
- **Live Windows samples** use `slice.json` and `switches.txt`. Install
  `llvm-symbolizer`, put the matching `kefir.pdb` beside the recorded executable
  and run `python3 proofiler.py render recordings/live --image path/to/kefir.exe`.

If a thread runs through the entire live recording without a context switch,
look for **sample-bounded runs** in the timeline header and the `source` field
of `summary.json`. Proofiler shows only the interval from the first to the last
sample on the same CPU. Blank edges can still contain work. One sample alone
cannot establish an interval. Try a longer recording in that case.

### Is one proof holding up the queue?

Open **Proof scheduler** in a Linux recording made with
[Kefir's diagnostic build](https://github.com/SaveTheRbtz/kefir/blob/main/scripts/bench/README.md#scheduler-observations).
Choose an export and click **Inspect final** to zoom from its last publication
to its last worker judgment. **Tail average** shows how many CPUs ran that
export and how many of its threads were visibly ready during that interval.
The tables cover the whole export even when you zoom. Older recordings
still open without the panel.

![Reachability used about three CPUs after the last publication. Lane 0 held its graph the longest.](images/scheduler.png)

- **Pending / ready** shows two peaks at lane pickup. A large queue with only
  one job eligible to run at a time points to the scheduler's dependency or
  cache ownership rules. Check the timeline for idle cores in the same run.
- **Publish** and **Pickup** show total time acquiring / holding the inbox
  lock. **Reclaim** shows the same measurements for cache eviction. Older
  captures also show **Owner** hold times, which include checking.
- A snapshot can reach several lanes. An **unread** snapshot reached none
  of its consumers before replacement or discard. A **replaced** update
  counts only one lane. Newer snapshots cover earlier work.
- A refused reservation can trigger reclamation and still succeed.
  The panel lists the first ten records in merge order. See `summary.json`
  for all requests. **Storage retries** counts attempts. **Scheduled alone**
  counts the subset with no other proof in that retry. A single proof can
  still use several CPUs. Completed judgments stay verified.

On supported Linux machines, the allocation table counts sampled slow loads.
**HITM** means another cache had a modified copy of the line. A **remote HITM**
also carries the processor's remote indicator. These samples can reflect
useful communication. Check the access pattern before attributing them to
false sharing. **Unattributed** includes memory outside the tracked allocations.
Keep raw captures private as they may contain process addresses and paths.

### Separate input parsing from proof checking

If Kefir starts a dedicated parser before the proof workers, use its
exact Linux thread name when you render the capture.

```sh
python3 proofiler.py render recordings/linux --parser-thread parse
```

The **Parser** lane still counts toward CPU usage and shows time asleep
or ready to run. The first proof worker now determines the launch time.
Worker groups, tails and speedup projections exclude the parser from
the proof team. Use this option only when the name identifies dedicated
parser threads for their entire lifetime. Proofiler uses the name in
the recorded thread event. A recycled thread ID gets a fresh role.

### Follow a long check on Windows

If an export runs for hours, open the process samples from Kefir’s
[Windows runner](https://github.com/SaveTheRbtz/kefir/blob/main/scripts/bench/README.md#zen-3-comparison).
Give the number of logical CPUs available **during the check**. You can also
try this [two-hour GRH recording](https://github.com/SaveTheRbtz/kefir/raw/14f619003d3acd6fb0941bcc42b148f36d93514f/scripts/bench/evidence/grh-service.csv).

```sh
python3 proofiler.py service grh-service.csv --cpus 24 --html grh.html
```

Open **`grh.html`**. Choose **Longest interval without reads** to see
how busy the checker was after it read the input. Then try **Largest
memory drop**. The working set fell from about 68 GiB to 0.23 GiB over
three seconds and the read counter started moving again.

![CPU use drops to about one logical CPU. The working set grows several times before cumulative reads resume.](images/process.png)

Use a raw `service/*.json` file in place of the CSV for finer detail.
Drag to zoom. Hover or use the arrow keys to inspect the counters.
The summary follows the selection. It weights CPU usage by elapsed
time and counts only bytes read during that interval. The reads plot
shows the cumulative total and rescales when you zoom in. A flat line
can include CPU-intensive work.
Use a short ETW recording to identify the thread or function.

### Find a stretch of low CPU use

Choose a **CPU target** under the plot, then **Show largest shortfall**.
Proofiler searches the whole recording and zooms in on the interval with
the most CPU time missing relative to that target. Start at 50% to find
long stalls. Try 90% to look for workers finishing at different times.

For example, 50% on a 24-thread machine gives a target of 12 logical CPUs.
Using two for five seconds leaves a shortfall of 50 CPU seconds. Using
14 for the next second would pay back two of those seconds. A brief burst
can therefore stay inside a longer quiet stretch. Check the working set,
reads and thread activity there before attributing the gap to a cause.
The shortfall measures unused capacity relative to your target. It cannot
predict how much sooner the check could finish.

### Where did reads stop advancing?

Use the read counter to find stretches worth inspecting, even without
phase labels.

```sh
python3 proofiler.py service samples.json --cpus 24 --read-pauses total --html pauses.html
```

Choose a row under **CPU capacity during read pauses** to zoom to it.
The first row shows the most unused CPU time. Check **Mean CPUs** to
distinguish a busy team from a single busy worker. A flat read counter
can also mean the checker is parsing buffered input or waiting. Use a
thread trace to identify the cause.

Use `--read-pauses from-end` for recordings that started at different
times and reached the same final read. Each row shows the byte difference
from the last sample. Matching offsets can help locate the same stretch
in both recordings. They include all process reads, so confirm the input
and the last read before comparing. A pause shorter than a sample interval
can go undetected.

### Compare CPU use across two runs

Use the same proof, CPU count and sampling interval for both checks.

```sh
python3 proofiler.py service after.json --compare before.json --cpus 24 --html pair.html
```

Open **pair.html** and change **CPU target**. The plot shows the first
recording. The two bars below it show time spent above or below the
target over each entire recording, even when you zoom in. They share
a time scale. Compare **Observed** with **CPU time**. If elapsed time
fell while CPU time grew, check for duplicated work and measure how
much parallel execution helped. Confirm both checks finished before
drawing a conclusion.

Try a target of 90% to see how long each run sustained near-full use.
Each sample represents the average over its interval. Use finer samples
if an interval can hide a burst or a wait.

### Find phases that leave CPUs unused

If you know when stages of a check started and ended, save their markers
as `phases.csv`. Use seconds on the process plot, measured from the first
sample. For example, these illustrative intervals fit the GRH plot above.

~~~csv
start_s,end_s,label
0,300,First five minutes
300,4500,Middle of the check
4500,5100,Memory drop and resumed reads
~~~

~~~sh
python3 proofiler.py service grh-service.csv --cpus 24 --phases phases.csv --html phases.html
~~~

Under **CPU capacity by phase**, select the first row to inspect the
largest gap. The table subtracts process CPU seconds from the number of
logical CPUs times the covered duration. Use **Order by** to compare
memory peaks or step through the stages in time order.

Keep phases in order, within the plot and disjoint. Only complete sample
intervals count toward a row. Compare **Covered** with **Duration** before
interpreting a short phase. A large gap can reflect a dependency, a wait
or another program using the CPU. Check the stacks before deciding what
to change.

### Compare short profiles during a long check

Give the start of each live ETW capture **in seconds on the process plot**.
For raw JSON, zero is the first process sample. Subtract that sample’s
time if your offsets start at process launch.

~~~sh
python3 proofiler.py service samples.json --cpus 24 --html activity.html \
    --capture 142.5 early/timeline.html --capture 861.2 late/timeline.html \
    --symbol env_at --symbol wide_evaluation_read_key
~~~

Select a time under **CPU samples by capture** to zoom to its amber band.
If the running count stays near one and ready stays near zero, compare
the stacks to see what that thread was doing. Each symbol column counts
samples containing that text on the visible stack. A sample can appear in
several columns. Check **With callers** before interpreting a low count.

Use disjoint captures from the same live process. Proofiler checks that
the captures agree on the executable, process ID and CPU count. The process
series has no ID, so verify its origin and offsets yourself. The page
includes the totals and search terms. It leaves the original timelines
on your computer.

### See through inlining on Linux

An optimized check can spend time in a helper without making a call to it.
For a Linux last branch record (LBR) capture, keep the original executable
with debug information, the recorded `lbr-period.txt` and the files above.
With `llvm-symbolizer`, `readelf` and GNU `c++filt` on your path, run

```sh
python3 proofiler.py render recordings/before --inline
```

Choose **CPU time** for the innermost recorded location and **Enclosing
function** for the containing machine code. Both views show the same samples.
Proofiler also expands recorded callers inside the checker. A helper can
appear in the caller filter even when it has no separate stack frame.
Unresolved addresses keep their original names. The branch history still
has a finite depth. Run `render` again without the flag to restore the
ordinary view.

## Choose a smaller proof for a quick test

Which exports exercise the code you want to speed up? Use a timeline with CPU
samples to count the functions you care about. You only need the saved HTML.

```sh
python3 proofiler.py coverage recordings/before/timeline.html small_application thunk_general > samples.csv
```

The first data row covers the whole recording. Each following row is one export,
ordered by matching samples. Compare **any** divided by **samples** with the same
fraction in the first row. A small proof with a similar share can be a useful
first test. Also try a proof where the share is different.

- **hit** counts samples whose location or visible callers contain the given
  text, matching case. A recursive call counts once per sample.
- **any** counts samples matching one or more searches. **overlap** counts
  those matching at least two. Adding the hit columns counts shared work twice.
- **with_callers** tells you how many samples have a recorded call path.
  Missing or truncated calls can hide matches. A sample count measures where
  work showed up. Use repeated full checks to measure time saved.

### Which operation should get the time?

When a function calls another function you plan to speed up, both appear in
`coverage`. Use `account` to divide the proof workers’ CPU time once.

```sh
python3 proofiler.py account recordings/before/timeline.html infer_miss defeq_with thunk > workers.csv
```

The first group of rows has an empty export name and covers all workers.
Read **worker_cpu_s** as estimated CPU seconds and **fraction** as the share
of worker CPU. For example, a sample in `thunk` called by `infer_miss` goes
to `thunk`. The nearest visible match wins, starting at the sampled location.
If one name matches multiple fragments, the first fragment you gave wins.
Put specific names first.

Each worker divides its running time among its own samples, even if another
worker received many more samples per second. **[unmatched]** contains
samples without a match. **[unsampled]** covers workers with no samples.
These rows keep the total visible when stacks are short or symbols are
missing. Inspect the callers before attributing time to a particular change.
These estimates exclude other threads, waits and idle cores. Use `budget`
below to see how those affect your deadline.

You can still account for worker CPU time when every
[missing final switch](#inspect-a-linux-capture-with-a-missing-final-switch)
belongs to a checker or its parent process. Ask Proofiler to check that
condition before it writes any CSV.

```sh
python3 proofiler.py account --bound-exits recordings/after/timeline.html infer_miss defeq_with thunk > workers.csv
```

If a worker lost its final switch too, check how much that gap could
change the ranking.

```sh
python3 proofiler.py account --bound-workers recordings/after/timeline.html infer_miss defeq_with thunk > ranges.csv
```

**worker_cpu_s** and **fraction** use observed service only. Proofiler
discards samples from each affected worker’s final dispatch onward.
A blank fraction means the export has no observed worker service.
**unknown_worker_ns** is an upper bound for the whole group, repeated
on each row. Count it once. A row with 3 seconds out of 10 observed and
up to 2 seconds missing has a **fraction_min** of 3/12 and a
**fraction_max** of 5/12. Each row gets its own worst case.

These bounds hold the sample estimates fixed. They cover missing exits
only. For deadline projections, `budget` still requires complete worker
histories.

## Could faster workers meet a deadline?

Start with a complete timeline that has proof workers. Try a fourfold speedup
and a 60-second target for the whole run.

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 4 > budget.csv
```

Read **modeled_s** for the time implied by each constraint. **required_factor**
is the break-even worker speedup at your target. A strict deadline needs a
margin. `impossible` means the time outside those workers already uses the
budget under that assumption. Read the largest applicable time. The rows
describe overlapping constraints, so adding them double-counts work.

| Constraint | What stays fixed? |
| --- | --- |
| capacity | All CPU work outside the workers. Let every logical CPU stay busy. |
| same gaps | Also keep the original total unused CPU time. |
| late teams | Start every export at zero. Keep the delay from its start to its first worker dispatch. This team and every team released later must fit after that delay, even with perfect balancing. |
| fixed lane | Keep that launch delay and the work assigned to one worker. The thread column is the recording’s thread index. |

If a reader releases more work while it parses, keep each group's own start delay.

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 2 --waves
```

Read the **wave** column from 1 within each export. For example, a last
group that starts 50 seconds into a check and needs 24 CPU-seconds
cannot finish before 53 seconds on eight CPUs at the original rate.
The **late teams** row includes work from all groups released at that
delay or later. For simultaneous releases, wave numbers follow the
order of export names on the row.

Proofiler groups touching or overlapping worker lifetimes, from first
to last recorded CPU use. A persistent worker can span several input
blocks. Scheduling can delay a first run. Use this estimate to test the
effect of keeping observed starts fixed. A change that also moves a
start needs another recording. Per-export worker counts and shares
lack the assignment to each group, so use them without `--waves`.

If Linux missed a final switch outside the proof workers, use a timeline
[rendered with exit bounds](#inspect-a-linux-capture-with-a-missing-final-switch) and opt in to the range.

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 4 --bound-exits
```

Read **capacity lower** and **capacity upper** as the times with zero
and the maximum possible missing checker work. The maximum counts
only free lanes during each incomplete interval. For example, on eight
logical CPUs, up to 80 ms of missing CPU time adds at most 10 ms to
the capacity estimate. With `--worker-calls`, the upper time leaves
less room per call. These limits cover missing switches in one trace.
They say nothing about variation between runs.

**Same gaps** appears once. Each missing CPU second added to fixed
work removes one second from the recorded gap. The row shows the
observed work and gap before that adjustment. Team delays and worker
times remain unchanged. A complete timeline keeps the usual output.

If a **worker** is missing its last switch, try an all-worker estimate.

~~~sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 2 --waves --bound-workers
~~~

Affected constraints have **lower** and **upper** rows. A lane can
gain at most the duration of its missing interval. The late teams
estimate allows every affected lane its full interval. The capacity
upper estimate counts only time that could fit on free CPUs and
conservatively keeps it at original speed. The same gaps estimate can
finish earlier if missing worker time also speeds up. These are outer
bounds. The extremes need not occur together.

Record again if a possible exit could join two waves or if you need
to select only part of a worker's time.

For example, if a team first ran after 38 seconds and a worker used 69 CPU-seconds,
that lane needs at least 55.25 seconds from the start at 4× speed. A change that
starts checking sooner or redistributes work can move this constraint.

For a partial rewrite, add `--phases Evaluate Infer Compare Reduce Kernel`.
This estimates the eligible fraction separately on each worker from the phase
of each sampled location. A sample counts once. Inlining, throttling and sparse
samples can distort the estimate. Workers without samples keep their full cost.
The last column repeats their total CPU-seconds across the run.

To model a change that replaces a function **and the work it calls**, try

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 4 --under check_expr defeq_with
```

This includes time in other functions while checking an expression or testing
equality. If one calls the other, the sample counts once. Names match the
same way as in `coverage`. Check **with_callers** there first. Truncated
stacks can hide work. Use `--phases` instead if the calls would still have
to run at their original speed.

Each row uses `delay_s + fixed_s + eligible_s / factor`. The pool rows divide
CPU work by the logical CPU count. The model keeps the cost of other work
constant and assumes no new overhead. Use it to choose a change to test.
Measure actual speedups in separate, repeated checks without tracing.

### Would removing repeated work be enough?

Suppose one change can eliminate a quarter of worker CPU time on Mathlib
and half on Std. A different change could run the remaining worker code
twice as fast. To check the combination, save this as `work.csv`.

```csv
export,remaining
mathlib,0.75
std,0.5
```

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 2 --remaining work.csv
```

Use exact export names from the timeline. Give each export with workers
at most one row. Zero removes all its worker service and one keeps it all.
Omitted exports keep all their work. The speedup applies to **every remaining
worker**. Try `--factor 1` to isolate the first change.

The model removes the same fraction from each worker on the named export.
It preserves the launch delays and the cost of reading the input. The
`same gaps` row preserves the original unused CPU time. A team that does
less work can still start too late. Use a separate run for `--phases` or
`--under` since the removed work could be in those samples too.

### How much faster must a second change be?

Suppose that 40% of a worker's time goes to applying functions, 50% to
comparing types and 10% to everything else. Count a comparison inside an
application **only under comparison**. If applications run four times faster,
they now cost 10% of the original time. Together with the unchanged work,
20% stays fixed. The 50% spent comparing types is still eligible.

Save these fractions of the **original** worker time in `split.csv`.

```csv
export,fixed,eligible
mathlib,0.20,0.50
```

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 5 --split split.csv
```

Read **required_factor** for the speedup needed in comparison alone.
At 5×, the example keeps `0.20 + 0.50 / 5 = 0.30` of Mathlib's worker time.
Leave out an export to keep all its work at the recorded speed. Give each
included export one row. Both fractions must be nonnegative and their sum
cannot exceed one. The model applies the same split to each worker on that
export. Check the slowest lane separately if the mix varies by worker.

### Could a single worker still miss the deadline?

If you measured the work mix in a different run, the busiest worker in
that run might have a different thread ID in the timeline. Save one
eligible fraction per worker in `shares.csv`. Here is a team of three.

```csv
export,eligible
mathlib,0.8
mathlib,0.4
mathlib,0.1
```

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 5 --worker-shares shares.csv
```

For each **pairing**, compare the largest **modeled_s** among the
`fixed lane` rows with your deadline. Also compare the `capacity` and
`same gaps` rows. The favorable pairing gives the longest recorded
workers the largest eligible fractions. The unfavorable pairing gives
them the smallest. These are the extremes for total CPU time and the
slowest lane across all assignments within each team. A single worker's
two rows can show a narrower range than its possible times.

If only the favorable pairing meets the deadline, measure the eligible
fraction on each worker in the same capture. The range describes uncertainty
in matching the workers. It does not account for sampling error, work moving
between workers or changes to launch times. Supply one row per worker with
recorded CPU time on each included export. Omitted exports keep their speed.

### How much overhead fits on each call?

A worker with more calls can become the slowest one after a change.
Measure the eligible fraction and call count **together** on each worker.
For example, a call might pass a term to another evaluator and return
with a result. Count that round trip once. Include calls that did no work.

```csv
export,eligible,calls
mathlib,0.8,250000
mathlib,0.4,12000
mathlib,0.1,3300
```

```sh
python3 proofiler.py budget recordings/before/timeline.html --target 60 --factor 5 --worker-calls calls.csv --idle-cpu 64
```

Read the smallest **ns_per_call**. It's the most **extra CPU time** each
call can take at a uniform price while still meeting all three bounds
for every possible assignment within each team. A blank means that
constraint has no calls. **impossible** means a possible assignment
already misses the deadline with free calls.

* **capacity** includes all work and your optional idle time allowance
  in CPU-seconds across the machine. On eight logical CPUs, 64 CPU-seconds
  consume eight seconds of wall time. The default is zero.
* **late teams** counts the work still to come when each team starts.
* **fixed lane** tries each measured pair on its team's longest worker
  after the common launch delay. These are alternative cases. Don't sum them.

The estimates assume unchanged call counts and no scheduling changes
beyond the idle allowance. They can rule out a design. Test a promising
change with a fresh recording to see whether the schedule actually fits.

## Compare two checks

Render both complete runs using the same version of Proofiler. Use the same
inputs, verdicts and CPU set. Choose a new filename for the comparison.

```sh
python3 proofiler.py render recordings/after
python3 proofiler.py compare recordings/before recordings/after --html comparison.html
```

Open **`comparison.html`** and follow a gap link to jump to that interval in
either recording. Keep the two recording folders in place so the links work.
Use repeated runs with recording turned off to measure a speedup.

### Why did a proof team start late?

On Linux, follow a link under **Longest starts to first worker**. Each window
runs from the start of an export to its first worker on CPU. Compare the same
export in both recordings. More **ready** time means the reader spent longer
waiting to run after preemption. A longer **run** with similar ready time calls
for a different check. Compare instructions and how long another recorded thread
ran on a sibling of the same physical core. Shared time is part of run time.
Overlap alone cannot establish contention.

In `summary.json`, `launches` lists every export with one visible reader
before its first worker. Run, ready, I/O, synchronization, other waits including
startup, and unseen time add up to the delay. Wait labels describe where the
thread switched out and may include the wait to run after waking. Unseen time
includes process startup before the reader appears. Recordings without these
thread roles omit the breakdown.

If a parser identified with `--parser-thread` ran before the first worker,
`launches[].parser_cpu` shows where its CPU time went. Compare
`different_core_s` with `sibling_s` to see how much of that time
overlapped the reader on separate physical cores or SMT siblings.
The rest falls into periods when the reader was ready, waiting,
starting up or unseen. The six parts add up to parser `run_s`.
Two helpers running for one second each contribute two CPU-seconds.
Keep these figures separate from the reader's elapsed delay.

### Did an earlier start leave a gap later?

A first worker can run briefly and finish before the main proof team is ready.
For a rendered Linux recording, run the following command with an export name
from the timeline. Omit `--export` to group all visible workers together.

```sh
python3 proofiler.py waves recording/timeline.html --export mathlib > windows.csv
```

Each worker contributes one interval from its first observed run through its
last. Overlapping or touching intervals form a group. A wait inside a worker's
lifetime stays inside that group. The rows cover the entire recording, including
time before and after the selected export. Append the `window` fragment to
the timeline URL to zoom in.

* Read `selected_cpu_s` as the time those workers actually ran.
  `other_cpu_s` includes readers and other exports.
* `gap` counts CPU-seconds outside the recorded checkers. `shortfall` counts
  the portion with too few running or ready checker threads to use every CPU.
  Both use all checkers even when you select one export.
* Min and max bound the effect of missing exit switches within each window,
  rounded out to displayed microseconds. They describe one recording.
  Group boundaries use observed runs only.

Recordings without worker labels, including the Windows example, cannot
identify these groups.

### Which proofs could run during a gap?

```sh
python3 proofiler.py waves recording/timeline.html --gaps
```

Start with the first row. It has the largest confirmed shortfall outside
the selected worker groups. Append its `window` to the timeline URL.
Use `--export mathlib` to set the boundaries from just that proof.

* `active_exports` lists checks that ran or were ready in that window,
  busiest first by combined run and ready time. `run_s` and `ready_s`
  sum those times across all recorded threads.
* `later_starts` counts checks whose recorded start is at or after the
  end of the window. `next_export` names the first. A later launch
  suggests a scheduling experiment. The trace cannot tell you whether
  the input was available or enough memory was free to start it earlier.

### Did the last worker also do the most work?

```sh
python3 proofiler.py waves recording/timeline.html --balance > workers.csv
```

Each row groups overlapping worker lifetimes **within one export**. You can
select one with `--export std`. Open the `window` link fragment to see
the workers together in the timeline.

1. Start with `worker_cpu_s`. A shorter check can still spend more CPU time.
   Divide the busiest worker’s CPU time by the group mean to get
   `max_over_mean`. A value of 1.25 means that worker ran 25% longer than
   the average member. A group of one always scores 1.
2. Compare `busiest_tid` with `last_tid`, the thread that last ran. If they
   differ, inspect `last_cpu_s` and `last_ready_s`. A worker may be ready
   but unable to get a CPU. Check its start time and waits in the timeline
   before changing the partition.
3. Use plain `waves` to see whether other proof checks filled those gaps.

Times cover the first through last observed run of each worker.
`exit_bound_s` bounds the extra CPU time in missing exit switches for
the listed workers. A missing switch can change the ranking and group
boundaries. A worker with no recorded run is absent. Thread IDs can be
reused, so identify a worker by its export and interval too.

## Are some physical cores empty while others share work?

```sh
python3 proofiler.py waves recordings/before/timeline.html --export mathlib --cores
```

Read the `all` row for each window first. `spread_core_s` counts how many
more physical cores could have run a checker thread if each extra sibling
had moved to a different empty core. Two extra threads with one empty core
for 100 ms contribute 0.1 core-seconds. The recording only covers checker
threads. Other programs may have been using those cores. Moving a thread
can also cost time or reduce cache reuse.

Then compare the individual cores. `empty_s`, `solo_s` and `shared_s` split
the window into time with zero, one, or two or more checker threads running
on that core. `cpu_s` counts each running thread separately.
`selected_cpu_s` counts only the selected proof workers. Use `window` to
inspect the same interval in the timeline.

If a final switch is missing, `excluded_s` gives the duration omitted from
**every** core in that window. Overlapping uncertain intervals count once.
All times except the window endpoints and `excluded_s` omit these intervals.

## Why did Proofiler reject an overlap?

Two threads cannot run simultaneously on the same logical CPU. A run can
end exactly when the next begins. If the intervals overlap, Proofiler skips
the utilization report and identifies the CPU and both thread IDs.

On Linux, a thread can disappear from the switch records before perf
reports its exit. If another task starts on the same CPU in between,
the exit time cannot tell us when the thread last ran. Even a task outside
the checker can reveal this gap. The Linux reader reports the original
dispatch, the first conflicting dispatch and the closing record in
nanoseconds from the start of the recording. Other timeline checks use
microseconds.

Record again if a switch is missing. Ending the first run at the second
thread’s dispatch would assign all the intervening time to the first
thread, even if another task ran in that interval.

### Inspect a Linux capture with a missing final switch

If you only need to explore the samples and observed runs, opt in when
rendering the capture. This replaces its `timeline.html` and `summary.json`.

```sh
python3 proofiler.py render /path/to/capture --bound-exits
```

Proofiler can omit a thread’s final run only when a different thread
dispatched on the same CPU between its last explicit switch in and its
matching exit. It drops the **entire** interval from observed CPU time.
Click an exit in the amber banner to inspect that thread. Amber bands
mark unknown occupancy across all lanes. The samples are still real,
including any recorded inside a band.

The banner and `summary.json` give an upper bound on omitted CPU time.
Each affected thread can run on at most one CPU at a time. Proofiler
sums the lengths of the omitted intervals in raw nanoseconds, counting
overlapping threads separately. See `exit_bounds.censored_cpu_upper_ns`
for the total, `observed_cpu_ns` for the retained runs and `intervals`
for each dispatch, conflict and exit.

Use the two ranges in the banner to judge whether those missing switches
could change your conclusion. **Time outside the checker** counts unused
checker capacity across all logical CPUs. Other programs may be running
then. **Too few running or ready threads** counts the part that even
immediate dispatch of every visibly ready thread could not fill.

For example, two unknown threads on a machine with one free lane could
fill at most that lane during their overlap. Proofiler applies that limit
between each pair of scheduler events. The ranges give worst-case bounds
for this recording. They do not measure run-to-run variation. Find both
endpoints in CPU nanoseconds in `exit_bounds.capacity_gap_ns` and
`exit_bounds.shortfall_ns`.

### Compare recordings with missing exits

When either recording has missing exits, request a range for each change.

```sh
python3 proofiler.py compare recordings/before recordings/after --bound-exits --html comparison.html
```

Each row gives the recorded CPU-seconds before and after, followed by
the change. A wholly negative range means the gap shrank even under
the least favorable placement of the missing work. If it includes zero,
these recordings alone leave the direction open. Use repeated timing
pairs to measure run-to-run variation.

The comparison uses the two endpoints above. For a complete recording
it uses the single total in the summary at microsecond precision. For
**Gap with ready work**, subtract the shortfall from time outside the
checker. The resulting range can include combinations of endpoints
that cannot occur together. Open either recording to inspect the
affected threads.

Without `--bound-exits`, comparison requires two complete recordings.
An omitted exit still prevents gap and tail rankings, proof marker
analysis and a single capacity estimate. If every worker has a complete
history, try `budget --bound-exits` for a range or
[`account --bound-exits`](#which-operation-should-get-the-time) for worker CPU.
Other missing switches, lost events and ambiguous thread identities still
require a fresh recording.

## Help and privacy

A timeline can contain export names, function names, thread IDs and sampled
locations. Review it before sharing. Raw recordings can also contain local
paths and addresses.

[Report a problem](https://github.com/SaveTheRbtz/kefir-proofiler/issues)
with your OS, browser, recording type and the error message.
[SaveTheRbtz](https://github.com/SaveTheRbtz) maintains Proofiler.

## License

[BSD 3-Clause](LICENSE). The viewer, trace readers, comparison tool and tests
adapted from [Kefir](https://github.com/SaveTheRbtz/kefir/tree/e140637966e51ede51ec9822cbbc7345a6244b21/scripts/bench)
retain the [Apache License 2.0](LICENSE-APACHE) as marked in the files.
