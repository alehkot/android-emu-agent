# Command Reference

> **Read this file when** you need to look up a command, its arguments, or selector syntax.

Commands below call `android-emu-agent` directly. Inside an android-emu-agent source checkout,
prefix every command with `uv run` (see SKILL.md, Core Rules).

This is a planning cheat sheet. For all options of a command, add `--help` or read the generated
reference at <https://alehkot.github.io/android-emu-agent/reference/>.

- Most commands accept `--json`.
- A command that fails exits `1` and prints an error code, the reason, and a hint. With `--json`,
  they are in the `error` object. Wrong arguments can also exit `2`.
- The `app`, `system`, `reliability` and `file` commands that take `--device <serial>` also accept
  `--session <session_id>`.
- Local paths can start with `~` and are relative to your current directory.

## Contents

- Commands
- Target Selectors
- Swipe and Scroll Directions
- Wait Options

## Commands

### CLI

- `version` Show version information.

### Skills

Install this skill into a coding agent's skill directory. Use when the user asks to set up, install,
or refresh the Android Emu Agent skill for their agent.

- `skills install` Install the bundled skill (default agent: `claude`).
- `skills list` Show where the skill is installed and which version.
- `skills path` Print the bundled skill's source directory.

```bash
# Install for Claude Code (global) or Codex
android-emu-agent skills install --agent claude
android-emu-agent skills install --agent codex

# Project-scoped install (committed with the repo)
android-emu-agent skills install --agent claude --project

# Any other agent: install into an explicit directory
android-emu-agent skills install --dir ~/.config/some-agent/skills

# Replace a directory the CLI did not create
android-emu-agent skills install --force
```

Output interpretation: `mode` is `symlink` when installed from a source checkout (edits apply
immediately) and `copy` otherwise. After upgrading the CLI, re-run `skills install` to refresh a
copied skill. `npx skills add alehkot/android-emu-agent` is an equivalent path for agents supported
by that installer.

### Daemon

- `daemon start` Start the background daemon.
- `daemon stop` Stop the daemon.
- `daemon status` Show the daemon's process, socket, and health.

If `daemon start` times out, the process may still be running: read `daemon status` and
`~/.android-emu-agent/daemon.log` before you retry.

### Device

- `device list` List connected devices.
- `device capabilities --device <serial>` (or `--session <session_id>`) Show the selector forms and
  features that work on a target.
- `device set animations <on_or_off> -d <serial>` Toggle animations. Turn them off for repeated
  flows: screens settle faster.
- `device set stay_awake <on_or_off> -d <serial>` Keep screen awake.
- `device set rotation <orientation> -d <serial>` Set rotation (`portrait`, `landscape`,
  `reverse-portrait`, `reverse-landscape`, `auto`).
- `device set wifi <on_or_off> -d <serial>` Toggle WiFi.
- `device set mobile <on_or_off> -d <serial>` Toggle mobile data.
- `device set doze <on_or_off> -d <serial>` Toggle doze mode. `ERR_DOZE_CHANGE_FAILED` means that
  the device refused, so nothing was tested in doze.

### System

- `system notifications open --device <serial>` Open the notification shade.
- `system notifications close --device <serial>` Close the notification shade.
- `system quick-settings open --device <serial>` Open Quick Settings.
- `system permissions list <package> --device <serial>` List requested and granted permissions.
- `system permissions grant <package> <permission> --device <serial>` Grant a runtime permission.
- `system permissions revoke <package> <permission> --device <serial>` Revoke a runtime permission.

`ERR_PERMISSION_CHANGE_FAILED` means that Android refused the change. Check that the app declares
the permission and that it is a runtime permission.

### Session

- `session start -d <serial>` Create a new session and print its id.
- `session stop <session_id>` End a session, archive any active trace, and detach its debugger.
- `session list` List active sessions.
- `session info <session_id>` Session details.

### Trace

- `trace start <session_id> [--label <label>]` Start recording a session trace.
- `trace stop <session_id> [--output <path_or_dir>]` Stop recording and write a `.aea-trace.zip`
  archive.
- `trace status [--session <session_id>]` List active traces.
- `trace replay <path> [--until-failure]` Print the recorded requests as a plan; nothing is
  executed. `--until-failure` ends the plan at the first failed request or task.
- `trace export <path> [--output <path>]` Export a trace archive to Markdown. Without `--output`,
  use `--json` to read the Markdown from the response.

An archive holds the requests and responses of the session, including screen content. Text typed
with `set-text` is redacted in the command, but later snapshots show what the field contains. Review
an archive before you share it.

### Task

- `task validate <task.json|task.aea>` Check a JSON task spec or an `.aea` script without a device.
- `task run <task.json|task.aea> [--session <session_id>] [--continue-on-failure]` Run ordered steps
  and verifiers.

Use a task for a sequence that you will repeat. An `.aea` script has one command per line:

```text
name "login smoke"
session s-abc123
launch com.example.app
wait exists text:"Sign in" timeout_ms=10000
tap text:"Sign in" || id:com.example:id/login
verify exists text:"Email"
expect activity MainActivity
```

| Kind        | Operations                                                                 |
| ----------- | -------------------------------------------------------------------------- |
| Action      | `tap`, `long_tap`, `set_text`, `clear`, `back`, `home`, `recents`, `swipe` |
| Wait/verify | `idle`, `activity`, `text`, `exists`, `gone`                               |
| App         | `launch`, `force_stop`, `deeplink`                                         |
| UI          | `snapshot`                                                                 |

- `verify` checks the step above it; `expect` lines (`verifiers` in JSON) run after all steps.
- Both commands check the whole task before the first step runs. A misspelled key or option, a wrong
  type or an invalid selector is reported with its location (`ERR_TASK_INVALID`,
  `ERR_TASK_SCRIPT_INVALID`). Whether an element exists shows only at run time.
- A failed step or verifier ends the run with exit `1` and a report of every step that ran. With
  `--continue-on-failure`, the remaining steps and verifiers still run.
- `task run` waits up to 300 seconds for the result; `--http-timeout-seconds` changes that. After
  `ERR_DAEMON_TIMEOUT` the task may still be running: check the device before you run it again.
- `exists` and `gone` accept a ref or one selector, without coordinates or `||`.
- Quote text that contains `=` or `#`: `wait text "Total=5" timeout_ms=1000`,
  `deeplink "https://example.com/search?q=android&sort=date"`. In `set-text` targets and
  `container=`, quote a selector that contains spaces as a whole:
  `set-text 'text:"Email address" enabled:true' "agent@example.com"`.

Script syntax: <https://alehkot.github.io/android-emu-agent/aea-spec/>. JSON format:
<https://alehkot.github.io/android-emu-agent/tasks/>. Scripts to copy:
<https://github.com/alehkot/android-emu-agent/tree/main/examples/tasks>.

### UI

- `ui snapshot <session_id> --format text` List the elements you can act on, one per line. Use this
  when you read the result yourself.
- `ui snapshot <session_id>` The same elements as JSON.
- `ui snapshot <session_id> --full` All elements: also labels, images, containers, and text inside a
  WebView. Combines with `--format text`.
- `ui snapshot <session_id> --raw` The XML hierarchy, without refs.
- `ui screenshot <session_id> [--pull] [--output <path>]` Capture the screen. The output names the
  file; `--pull` copies it to `--output` or the current directory. Takes `--device <serial>` instead
  of a session too.
- `ui ground <session_id> [--ref <ref>] [--no-screenshot] [--pull]` Write the bounds and centers of
  the latest snapshot's refs in screenshot coordinates. It does no vision or OCR.

### Action

- `action tap <session_id> <target>` Tap an element.
- `action long-tap <session_id> <target>` Long press.
- `action set-text <session_id> <target> <text>` Focus a text field and replace its text.
- `action clear <session_id> <target>` Empty a text field.
- `action back <session_id>` Press back button.
- `action home <session_id>` Press home button.
- `action recents <session_id>` Open recent apps.
- `action swipe <dir> -s <session_id>` Swipe gesture; `<dir>` is where the finger moves.
- `action scroll <dir> -s <session_id>` Scroll gesture; `<dir>` is where the view moves.

For `<target>`, see Target Selectors. `set-text` and `clear` return `ERR_NOT_EDITABLE` if the target
is not a text field.

### Wait

- `wait idle <session_id>` Wait for UI idle.
- `wait activity <session_id> <name>` Wait for activity.
- `wait text <session_id> <text>` Wait for text to appear.
- `wait exists <session_id> --text <text>` Wait for element.
- `wait gone <session_id> --text <text>` Wait for element to disappear.

`exists` and `gone` also accept `--ref`, `--text-contains`, `--id`, `--id-matches`, `--desc`,
`--desc-contains`, and `--class`. `--timeout-ms` limits the whole wait (default 10000); after it,
the command returns `ERR_TIMEOUT`.

### Expect

- `expect idle <session_id>` Assert that UI becomes idle.
- `expect text <session_id> <text>` Assert text appears.
- `expect activity <session_id> <name>` Assert activity appears.
- `expect exists <session_id> --text <text>` Assert an element exists.
- `expect gone <session_id> --text <text>` Assert an element disappears.
- `expect current-app <session_id> [--package <package>] [--activity <activity>]` Assert foreground
  app/activity.

Expect commands wait like the `wait` commands and take the same selector flags. Use them to check
the result of an action: a failure returns `ERR_EXPECTATION_FAILED` and exits `1`.

### App

- `app list --device <serial> [--scope all|system|third-party]` List installed packages.
- `app install <apk_path> --device <serial>` Install an APK, replacing the installed version. Add
  `--grant-permissions` to grant all runtime permissions, `--allow-downgrade` for an older version.
- `app uninstall <package> --device <serial> [--keep-data]` Uninstall a package.
- `app launch <session_id> <package> [--activity <activity>]` Launch an app, or one of its
  activities (`MainActivity`, `.ui.MainActivity`, or the full class name).
- `app intent <session_id> [--action <action>] [--data <uri>] [--component <package/.Activity>]`
  `[--package <package>]` Launch an intent.
- `app deeplink <session_id> <uri>` Open a deep link (`https:`, `mailto:`, `tel:`, `myapp:`, …).
- `app resolve-intent --session <session_id> [--action <action>] [--data <uri>]` Show which activity
  would handle an intent, without launching it.
- `app current --session <session_id>` Show current foreground app/activity.
- `app task-stack --session <session_id>` Show activity task stack.
- `app force-stop <session_id> <package>` Force stop app.
- `app reset <session_id> <package>` Clear app data.

`ERR_LAUNCH_FAILED` means that Android refused the start: check that the activity exists, is
exported, and handles the intent. After a successful start, wait before you interact with the app.

Add `--wait-debugger` to `launch`, `intent` or `deeplink` to hold the app at startup until a
debugger attaches.

### Debug

See `references/debugging.md` for class patterns, conditions, stops, events, and limits.

- `debug ping <session_id>` Check that the debugger bridge starts.
- `debug attach --session <session_id> --package <package> [--process <process_name>] [--keep-suspended]`
  Attach to a debuggable app. Name the process if several are running, for example
  `com.example.app:remote`.
- `debug status --session <session_id>` Show the connection and the stopped threads.
- `debug observe --session <session_id> [--thread <name>] [--max-frames <n>] [--no-stack]`
  `[--drain-events]` Show app, latest snapshot, debugger status, events, logpoints, and stack at
  once.
- `debug break set <class_pattern> <line> --session <session_id> [--condition <expr>]`
  `[--log-message <template>] [--capture-stack] [--stack-max-frames <n>]` Set a breakpoint, a
  conditional breakpoint, or a logpoint.
- `debug break list --session <session_id>` List breakpoints and their IDs/status.
- `debug break hits --session <session_id> [--breakpoint-id <id>] [--limit <n>] [--since <time>]`
  List logpoint hits; they stay available after you read them.
- `debug break remove <breakpoint_id> --session <session_id>` Remove a breakpoint.
- `debug break-exception set --session <session_id> [--class <pattern>] [--caught/--no-caught]`
  `[--uncaught/--no-uncaught]` Stop when an exception is thrown (`--class '*'` for all types).
- `debug break-exception list --session <session_id>` List exception breakpoints and IDs/status.
- `debug break-exception remove <breakpoint_id> --session <session_id>` Remove an exception
  breakpoint.
- `debug events --session <session_id>` Read and remove the queued events.
- `debug threads --session <session_id> [--all]` List threads; `--all` adds daemon threads.
- `debug stack --session <session_id> [--thread <name>] [--max-frames <n>]` Show the stack of a
  stopped thread.
- `debug inspect <variable_path> --session <session_id> [--thread <name>] [--frame <idx>] [--depth <n>]`
  Inspect a local variable or a field path.
- `debug eval <expression> --session <session_id> [--thread <name>] [--frame <idx>]` Evaluate a path
  or its `toString()`.
- `debug step-over --session <session_id> [--thread <name>] [--timeout-seconds <sec>]` Step to the
  next line.
- `debug step-into --session <session_id> [--thread <name>] [--timeout-seconds <sec>]` Step into the
  next call.
- `debug step-out --session <session_id> [--thread <name>] [--timeout-seconds <sec>]` Step out of
  the current method.
- `debug resume --session <session_id> [--thread <name>]` Resume one thread or all threads.
- `debug mapping load <path> --session <session_id>` Load a ProGuard/R8 mapping file.
- `debug mapping clear --session <session_id>` Forget the mapping.
- `debug detach --session <session_id>` Detach the debugger.

### Artifact

- `artifact save-snapshot <session_id>` Save last snapshot.
- `artifact screenshot <session_id> [--pull] [--output <path>]` Same as `ui screenshot`.
- `artifact logs <session_id> [--app <package>] [--type <kind>] [--since <time>]` Save the logcat
  buffer to a file.
- `artifact bundle <session_id>` Save debug bundle.

`artifact logs` options:

- `--app` keeps the lines of the app's processes, also of one that has crashed, and system lines
  that name the package.
- `--type` sets the lowest level to keep: `errors`, `warnings`, `info`, `debug`, `verbose`, `fatal`.
- `--since` takes a relative time (`"10m ago"`), an ISO 8601 time (UTC unless it has an offset), a
  logcat time in the device's time zone (`"01-15 14:30:00.000"`), or a number of lines.

For a live stream, use `adb -s <serial> logcat`.

### Emulator

- `emulator list-avds` List the available AVDs.
- `emulator start <avd_name>` Start an AVD and wait for boot. Options: `--snapshot <name>`,
  `--cold-boot`, `--no-snapshot-save`, `--read-only`, `--no-window`, `--wipe-data`,
  `--no-wait-boot`.
- `emulator start <avd_name> --port <port>` Use a fixed even console port from 5554 through 5584.
  Not needed otherwise: a free port is chosen automatically.
- `emulator stop <serial>` Shut an emulator down. Before you start another one on the same fixed
  port, check that its [console and ADB ports][emulator-ports] are free.
- `emulator snapshot save <serial> <name>` Save emulator snapshot.
- `emulator snapshot restore <serial> <name>` Restore a snapshot by restarting the emulator from it.
  `--no-restart` loads it into the running emulator.

[emulator-ports]: https://developer.android.com/studio/run/emulator-commandline

These commands need `adb` and `emulator` on `PATH` or below `ANDROID_SDK_ROOT` / `ANDROID_HOME`.
Snapshot names have 1-128 letters, digits, dots, underscores, or hyphens. After a timeout, check the
emulator before you repeat a save or restore: it may still have happened.

### Reliability

See `references/reliability.md` for triage order and output interpretation.

- `reliability profile <package> --device <serial>` Process, memory, rendering, background,
  exit-info, and ActivityManager events in one summary.
- `reliability exit-info <package> --device <serial>` App exit reasons (Android 11+).
- `reliability events --device <serial> [--package <package>] [--pattern <regex>] [--since <time>]`
  ActivityManager events. `--since` takes a logcat time (`"01-15 14:30:00.000"`) or a line count.
- `reliability last-anr --device <serial>` Last ANR summary.
- `reliability dropbox list --device <serial> [--package <package>]` List DropBoxManager entries.
- `reliability dropbox print <tag> --device <serial>` Print a DropBoxManager entry.
- `reliability bugreport --device <serial>` Capture system bugreport.
- `reliability process <package> --device <serial>` Pid, OOM score, and process state.
- `reliability background <package> --device <serial>` Background restrictions.
- `reliability jobscheduler <package> --device <serial>` The app's jobs and their constraints.
- `reliability meminfo <package> --device <serial>` Memory diagnostics (`dumpsys meminfo`).
- `reliability gfxinfo <package> --device <serial>` Rendering diagnostics (`dumpsys gfxinfo`).
- `reliability perfetto --device <serial> --duration <seconds>` Record a system trace.
- `reliability simpleperf <package> --device <serial> --duration <seconds>` Record a CPU profile and
  a text report.
- `reliability screenrecord --device <serial> --duration <seconds>` Record the screen (180 seconds
  at most).
- `reliability compile <package> --mode reset|speed --device <serial>` Reset or force ART
  compilation.
- `reliability always-finish <on_or_off> --device <serial>` Destroy activities as soon as they leave
  the foreground.
- `reliability trim-memory <package> --device <serial> [--level <level>]` Send trim memory.
- `reliability dumpheap <package> --device <serial> [--keep-remote]` Dump the heap of a debuggable
  app.
- `reliability run-as-ls <package> --device <serial> [--path <path>]` List a debuggable app's files.

Root required:

- `reliability sigquit <package> --device <serial>` Write a thread dump to `/data/anr`.
- `reliability oom-adj <package> --device <serial> [--score <n>]` Adjust `oom_score_adj`.
- `reliability pull anr --device <serial>` Pull `/data/anr`.
- `reliability pull tombstones --device <serial>` Pull `/data/tombstones`.
- `reliability pull dropbox --device <serial>` Pull `/data/system/dropbox`.

`--output` (`bugreport`, `perfetto`, `simpleperf`, `screenrecord`) takes a file name, not a path.
The file is saved in `~/.android-emu-agent/artifacts/reliability`.

### File

See `references/files.md` for destinations, names, and access rules.

- `file push <local> --device <serial> [--remote <path>]` Push to shared storage (default
  `/sdcard/Download/<name>`).
- `file pull <remote> --device <serial> [--local <path>]` Pull from shared storage.
- `file app push <package> <local> --device <serial> [--remote <path>]` Push to app-private storage.
- `file app pull <package> <remote> --device <serial> [--local <path>]` Pull from app-private
  storage.
- `file find <path> --name <pattern> --device <serial> [--type file|dir] [--max-depth <n>]` Find
  files and folders.
- `file list <path> --device <serial> [--type file|dir]` List a folder.

## Target Selectors

`tap`, `long-tap`, `set-text`, `clear` and the swipe `--in` option accept:

- `^g1a1`: ref from the latest snapshot (preferred).
- `text:"Sign in"`: exact visible text. Also `text-contains:` and `text-matches:<regex>`.
- `id:com.example:id/btn`: resource ID. Also `id-matches:<regex>`.
- `desc:"Open menu"` (or `label:`): content description. Also `desc-contains:` and
  `desc-matches:<regex>`.
- `class:android.widget.Button`: widget class.
- `text:"Sign in" enabled:true clickable:true`: add filters (`enabled`, `clickable`, `selected`,
  `checked`, `focused`, `scrollable`).
- `text:"Sign in" || id:com.example:id/login`: try alternatives in order.
- `coords:540,1200`: absolute coordinates (not for `--in`).

Selectors other than refs see only the window that has the focus. While a dialog or menu is open,
that is the dialog or menu.

A selector must match exactly one element. If it matches several, the command returns
`ERR_AMBIGUOUS_SELECTOR` and does nothing: add filters or use a ref. `||` does not skip an ambiguous
alternative.

Quote the whole selector for the shell. Apostrophes and colons in a value need nothing special:
`"text:Don't stop"`, `'text:Total: 5'`. Keep inner double quotes around a value that contains `||`
or a word that looks like another key, for example `'text:"Order id: 5"'`.

## Swipe and Scroll Directions

```bash
android-emu-agent action swipe <direction> -s <session_id> [--in <target>] [--distance <0-1>]
android-emu-agent action scroll <direction> -s <session_id> [--in <target>] [--distance <0-1>]
```

Directions: `up`, `down`, `left`, `right`

`swipe` names where the finger moves and `scroll` names where the view moves, so they are opposites:
`scroll down` and `swipe up` both reveal the content below.

Options:

- `--in <target>`: Constrain the gesture to a container `^ref` or selector
- `--distance <0-1>`: Gesture distance as a fraction (default 0.8); see
  `references/ui-automation-patterns.md > Scrolling to Find Elements`
- `--duration <ms>`: Swipe duration in milliseconds (swipe only)

## Wait Options

```bash
# Wait for UI to become idle (animations complete)
android-emu-agent wait idle <session_id> --timeout-ms 5000

# Wait for specific activity
android-emu-agent wait activity <session_id> "MainActivity" --timeout-ms 10000

# Wait for text to appear
android-emu-agent wait text <session_id> "Welcome" --timeout-ms 5000

# Wait for element to exist
android-emu-agent wait exists <session_id> --text "Submit" --timeout-ms 5000
android-emu-agent wait exists <session_id> --id "com.example:id/btn" --timeout-ms 5000

# Wait for element to disappear
android-emu-agent wait gone <session_id> --text "Loading..." --timeout-ms 10000
```
