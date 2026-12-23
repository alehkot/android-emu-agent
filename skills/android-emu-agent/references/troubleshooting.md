# Troubleshooting

> **Read this file when** you hit an error code, unexpected behavior, or need debug tips.

Every error prints a `Hint:` with the next step (`error.remediation` in JSON). Follow it first.

## Contents

- Quick Triage
- Error Reference
- Daemon Won't Start
- Device Not Appearing
- SDK Tools Not Found
- Elements Not Appearing in Snapshot
- Actions Without Effect
- App Keeps Crashing
- Request Diagnostics

## Quick Triage

- **An action failed** → `references/recovery.md`, the 3-level recovery protocol
- **Another error code** → Error Reference below
- **App crashing, freezing, or dying** → `references/reliability.md`
- **Debugger problem** → `references/debugging.md > Debugger Errors`
- **No error but wrong behavior** → the matching section below

## Error Reference

| Error                                                                              | Cause and solution                                                                                              |
| ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `ERR_INVALID_SELECTOR`                                                             | Quote values that have a space, `:` or `\|\|` in them; see `references/command-reference.md > Target Selectors` |
| `ERR_EXPECTATION_FAILED`                                                           | The `expect` condition is not true. Compare it with a snapshot before you change the test                       |
| `ERR_SNAPSHOT_REQUIRED`, `ERR_VISUAL_REF_NOT_FOUND`, `ERR_VISUAL_SNAPSHOT_INVALID` | `ui ground` uses the refs of the latest snapshot. Take a new snapshot and repeat it with its refs               |
| `ERR_TASK_INVALID`, `ERR_TASK_SCRIPT_INVALID`, `ERR_TASK_UNSUPPORTED_STEP`         | Fix the script and check it with `task validate`                                                                |
| `ERR_TASK_STEP_FAILED`                                                             | A step stopped unexpectedly and may have run in part. The result lists the steps before it                      |
| `ERR_INVALID_PERMISSION`                                                           | Use the full name, for example `android.permission.CAMERA`                                                      |
| `ERR_PERMISSION_CHANGE_FAILED`                                                     | The app must declare the permission, and it must be a runtime permission                                        |
| `ERR_PERMISSION`                                                                   | The command needs root. Ask the user before you switch to a rooted emulator                                     |
| `ERR_ADB_COMMAND`, `ERR_SYSTEM_COMMAND_FAILED`                                     | Android refused the command; the message has its explanation                                                    |
| `ERR_ADB_NOT_FOUND`, `ERR_SDK_TOOL_NOT_FOUND`                                      | See SDK Tools Not Found                                                                                         |
| `ERR_DEVICE_OFFLINE`                                                               | See Device Not Appearing                                                                                        |
| `ERR_SESSION_EXPIRED`                                                              | The session no longer exists: `session start --device <serial>`                                                 |
| `ERR_DAEMON_START_FAILED`, `ERR_DAEMON_STOP_TIMEOUT`, `ERR_DAEMON_IDENTITY`        | See Daemon Won't Start                                                                                          |
| `ERR_DAEMON_OFFLINE`, `ERR_DAEMON_TIMEOUT`, `ERR_DAEMON_INTERNAL`                  | The command may have run all the same. Check its effect before you repeat it                                    |

## Daemon Won't Start

Every command starts the daemon if it is not running. If that fails:

```bash
android-emu-agent daemon status
tail -n 50 ~/.android-emu-agent/daemon.log
android-emu-agent daemon stop
android-emu-agent daemon start
```

## Device Not Appearing

```bash
android-emu-agent device list
adb devices
```

- **Only `adb devices` lists it** — the device does not respond. Restart it.
- **`unauthorized`** — the user has to accept the debugging prompt on the device.
- **Neither lists it** — start the emulator (`emulator list-avds`, `emulator start <avd_name>`) or
  reconnect the device.

Restart adb (`adb kill-server`, then `adb start-server`) only if nothing else helps, and ask the
user first. It breaks every adb connection on the computer: other devices, debuggers, and Android
Studio.

## SDK Tools Not Found

`adb` and `emulator` must be on `PATH` or below `ANDROID_SDK_ROOT`:

```bash
export ANDROID_SDK_ROOT="$HOME/Library/Android/sdk"
export PATH="$ANDROID_SDK_ROOT/platform-tools:$ANDROID_SDK_ROOT/emulator:$PATH"
android-emu-agent daemon stop
```

The daemon keeps the environment it was started with, so stop it after a change. The next command
starts it again.

## Elements Not Appearing in Snapshot

- The compact snapshot lists what you can act on. Add `--full` for labels, images, containers, and
  text inside a WebView.
- Only the system bars appear: the app is frozen, or the debugger stopped its main thread. Look for
  `dialogs=anr` and take a second snapshot.
- The element is still loading: `wait idle`, then take a new snapshot.
- The element is below the fold or behind a dialog or the keyboard: scroll, or close what covers it.

If the user reports a missing element, work through
`references/behavioral-protocols.md > Read-Only Escalation Path` before you say that it is absent.

## Actions Without Effect

- The element is `disabled`: something else has to be filled in first.
- A dialog covers it: look for `dialogs=` in the snapshot.
- An animation is running: `wait idle`, then repeat the action.
- The app expects another gesture: `long-tap` for a context menu, `swipe` for a carousel.

## App Keeps Crashing

Collect the evidence before you restart or reset anything:

```bash
android-emu-agent reliability exit-info com.example.app --session <session_id>
android-emu-agent artifact logs <session_id> --app com.example.app --type errors
```

`app reset` can help, but it deletes the app's data, and with it whatever causes the crash. Use it
only if the user agrees.

## Request Diagnostics

Every JSON response has a `diagnostic_id`. The daemon logs each request under this id in
`~/.android-emu-agent/diagnostics/requests.ndjson`. To hand a problem to a person, use
`artifact bundle <session_id>`.
