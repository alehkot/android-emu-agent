# Reliability & Forensics

> **Read this file when** the app crashed, froze (ANR), was killed in the background, or has a
> performance regression. Start with the Triage Decision Tree below.

All reliability commands accept **either** `--device <serial>` **or** `--session <session_id>`.
`✓ Done (no output)` means that nothing matched.

## Contents

- Triage Decision Tree
- Crash / Kill Triage (Non-Rooted)
- Performance Diagnostics
- Rooted Devices / Emulators
- Lifecycle and Scheduling Diagnostics
- Debuggable App Access (No Root Needed)

## Triage Decision Tree

Start here when something goes wrong. Follow the path that matches your symptom:

```text
What happened?
  │
  ├─ App crashed or was killed
  │    1. exit-info  → get the exit reason (Android 11+)
  │    2. artifact logs --app → stack trace of a recent crash
  │    3. dropbox    → stack traces of older crashes
  │    4. events     → see the timeline of process deaths
  │    5. bugreport  → full system capture (if above is insufficient)
  │
  ├─ App froze (ANR)
  │    1. last-anr   → quick ANR summary
  │    2. events     → confirm ANR in timeline
  │    3. dropbox    → cause and thread stacks (data_app_anr entries)
  │    4. sigquit, then pull anr → fresh thread dump of a hanging app (root)
  │
  ├─ App killed in background
  │    1. exit-info  → check for OOM or system-initiated kills
  │    2. background → check background restrictions
  │    3. process    → check the current OOM score and process state
  │
  ├─ Performance regression (jank, slow start)
  │    1. profile    → compact process/memory/gfx/event snapshot
  │    2. gfxinfo    → rendering frame stats
  │    3. meminfo    → memory usage breakdown
  │    4. perfetto   → bounded native system/app trace artifact
  │    5. simpleperf → bounded native CPU profile for one app process
  │    6. screenrecord → visual evidence synchronized with repro steps
  │    7. compile    → reset ART compilation to test cold-start (--mode reset)
  │
  └─ Need to stress-test resilience
       1. always-finish on → force activity destruction on background
       2. oom-adj / trim-memory → simulate memory pressure
       3. compile --mode reset → force unoptimized code paths
```

## Crash / Kill Triage (Non-Rooted)

Run these steps in order. Each step narrows the diagnosis.

### Step 1: Exit Info (Process Death Reasons)

Shows why the system killed the app. Available on Android 11+.

```bash
android-emu-agent reliability exit-info com.example.app --device emulator-5554
```

**Output interpretation:** The newest exit comes first. Look at `reason`:

| Reason                     | Meaning                                                      |
| -------------------------- | ------------------------------------------------------------ |
| `4 (APP CRASH(EXCEPTION))` | Unhandled exception; the stack trace is not here, see step 2 |
| `5 (APP CRASH(NATIVE))`    | Crash in native code                                         |
| `6 (ANR)`                  | The main thread was blocked; `description` has the cause     |
| `3 (LOW_MEMORY)`           | Killed to free memory                                        |
| `10 (USER REQUESTED)`      | Stopped, for example by `app force-stop`                     |

### Step 2: Stack Trace of a Recent Crash

```bash
android-emu-agent artifact logs <session_id> --app com.example.app --type errors
```

The command prints the path of the saved log. Look for `FATAL EXCEPTION`, the `Caused by:` lines,
and the first stack line in the app's own package.

### Step 3: DropBoxManager Crash Logs

Persistent crash and ANR stack traces that survive a restart of the app or the device.

```bash
android-emu-agent reliability dropbox list --device emulator-5554 --package com.example.app
android-emu-agent reliability dropbox print "2026-01-15 14:30:00" --device emulator-5554
```

`print` takes the time of one entry from the list. With a tag, it prints every entry of that kind,
also those of other apps: `data_app_crash` (exceptions), `data_app_native_crash`, `data_app_anr`
(cause and thread stacks).

### Step 4: ActivityManager Events

Timeline of process starts, deaths, and ANRs from the system events buffer.

```bash
android-emu-agent reliability events --device emulator-5554 --package com.example.app
android-emu-agent reliability events --device emulator-5554 --pattern "am_proc_died|am_anr"
```

Use `--since` to limit by time (timestamp in `MM-DD HH:MM:SS.mmm` format) or line count:

```bash
android-emu-agent reliability events --device emulator-5554 --since "01-15 14:30:00.000"
android-emu-agent reliability events --device emulator-5554 --since 100
```

**Output interpretation:** Look for `am_proc_died` entries (process killed), `am_anr` (ANR trigger),
`am_crash` (crash). Timestamps show the sequence of events.

### Step 5: System Bugreport

Full system capture including `/data/anr`, `/data/tombstones`, and all system logs. It takes
minutes, so use it only when the steps above do not provide enough context.

```bash
android-emu-agent reliability bugreport --device emulator-5554 --output checkout-crash.zip
```

`--output` is a file name without a folder. The file is saved in
`~/.android-emu-agent/artifacts/reliability`.

### Last ANR Summary

Quick check for the most recent ANR without pulling full traces.

```bash
android-emu-agent reliability last-anr --device emulator-5554
```

### Background and Process State

Check if the app is being restricted or killed by system policies.

```bash
# Background restrictions (battery optimization, app standby bucket)
android-emu-agent reliability background com.example.app --device emulator-5554

# Live process snapshot (exact pid, OOM score, selected /proc status fields)
android-emu-agent reliability process com.example.app --device emulator-5554
```

**Output interpretation for `process`:** `OOM_SCORE_ADJ` 0 = foreground (safe). 900 and more =
cached in the background (the system may kill it at any time).

## Performance Diagnostics

### App Health Profile

```bash
android-emu-agent reliability profile com.example.app --session s-abc123 --json
android-emu-agent reliability profile com.example.app --device emulator-5554 --since 100
```

**Output interpretation:** Start with the `sections` object. `process` exposes pid and
`oom_score_adj`, `memory.summary` exposes headline PSS/RSS counters when available,
`graphics.summary` exposes rendered/janky frame counts, `background` shows app standby/appops state,
`exit_info` reports whether recent exit records exist, and `events` counts matching ActivityManager
events for the package.

### Memory Usage

```bash
android-emu-agent reliability meminfo com.example.app --device emulator-5554
```

**Output interpretation:** Check `TOTAL PSS` for overall memory footprint. High `Native Heap` may
indicate native leaks. High `Java Heap` may indicate object retention.

### Rendering Performance

```bash
android-emu-agent reliability gfxinfo com.example.app --device emulator-5554
```

**Output interpretation:** Look at frame stats — frames exceeding 16ms indicate jank. `Janky frames`
percentage shows overall smoothness.

### Native Performance Artifacts

Use bounded captures when profile/gfxinfo identifies a regression but you need timeline or CPU
evidence. These commands save their files in `~/.android-emu-agent/artifacts/reliability` and print
the path; `--output` sets only the file name.

```bash
# System/app timeline trace
android-emu-agent reliability perfetto --session s-abc123 --duration 10

# App process CPU profile plus local text report
android-emu-agent reliability simpleperf com.example.app --session s-abc123 --duration 10

# Visual reproduction evidence
android-emu-agent reliability screenrecord --session s-abc123 --duration 10
```

Keep durations short and repeatable. Use `--categories` on `perfetto` only when you know which data
sources you need; the default captures common scheduling, graphics, input, and runtime categories.

With root, `simpleperf` profiles any app. Without root, the app must be debuggable or profileable.
On emulators it samples `cpu-clock`, because they have no hardware counters.

### ART Compilation Mode

Use `--mode reset` to clear compiled code (simulates cold-start / unoptimized path; needs root
before Android 14). Use `--mode speed` to force full ahead-of-time compilation (simulates optimized
path).

```bash
android-emu-agent reliability compile com.example.app --device emulator-5554 --mode reset
android-emu-agent reliability compile com.example.app --device emulator-5554 --mode speed
```

## Rooted Devices / Emulators

### Pull Protected Artifacts (Root Required)

Direct access to system-protected directories. Faster than bugreport for targeted analysis.

```bash
android-emu-agent reliability pull anr --device emulator-5554
android-emu-agent reliability pull tombstones --device emulator-5554
android-emu-agent reliability pull dropbox --device emulator-5554
```

### Force Thread Dump (SIGQUIT, Root Required)

Use when the app is frozen/hung to capture what all threads are doing. The app keeps running and
writes the stacks of its threads to `/data/anr`; fetch them with `pull anr`.

```bash
android-emu-agent reliability sigquit com.example.app --device emulator-5554
android-emu-agent reliability pull anr --device emulator-5554
```

### Memory Pressure Simulation

Use to test how the app handles low-memory conditions.

```bash
# Raise the OOM score to make the system more likely to kill the app (root)
android-emu-agent reliability oom-adj com.example.app --device emulator-5554 --score 1000

# Trigger the app's onTrimMemory callback at a specific level
android-emu-agent reliability trim-memory com.example.app --device emulator-5554 --level RUNNING_CRITICAL
```

## Lifecycle and Scheduling Diagnostics

### Always-Finish Activities (Lifecycle Stress Test)

Forces the system to destroy activities as soon as they leave the foreground. Use to find
`onSaveInstanceState`/`onRestoreInstanceState` bugs.

```bash
android-emu-agent reliability always-finish on --device emulator-5554
# ... run your test ...
android-emu-agent reliability always-finish off --device emulator-5554
```

### JobScheduler Constraints

Check pending and running jobs for the app.

```bash
android-emu-agent reliability jobscheduler com.example.app --device emulator-5554
```

The result is package-scoped and bounded. It includes registered job blocks and their required,
satisfied, and unsatisfied constraints; device-wide scheduler settings and unrelated packages are
omitted.

## Debuggable App Access (No Root Needed)

These commands work on debuggable apps without root, using `run-as`.

### List App-Private Files

```bash
android-emu-agent reliability run-as-ls com.example.app --device emulator-5554 --path files/
```

### Dump Heap Profile

Capture a heap dump for memory analysis.

```bash
android-emu-agent reliability dumpheap com.example.app --device emulator-5554
```

Use `--keep-remote` to preserve the heap file on-device after pulling:

```bash
android-emu-agent reliability dumpheap com.example.app --device emulator-5554 --keep-remote
```
