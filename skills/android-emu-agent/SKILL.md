---
name: android-emu-agent
description: >
  Observe-act-verify Android emulators or rooted devices with UI snapshots, generation-scoped refs,
  selector escape hatches, waits, app/system/file commands, reliability forensics, trace artifacts,
  and debugger flows. Use when asked to inspect an Android screen, interact with an app, run
  emulator/device UI automation, handle dialogs/forms/navigation, troubleshoot stale or missing
  elements, capture screenshots/logs/traces, diagnose crashes/ANRs/performance, or use
  android-emu-agent commands. Do not use for generic Android source-code edits unless a
  device/emulator automation flow is involved.
---

# Android Emu Agent Skill

Use the `android-emu-agent` CLI + daemon to control Android UI with actionable snapshots and
generation-scoped element refs. Compact snapshots are designed to work well across classic XML
layouts and modern frameworks such as Compose and Litho.

## Operating Process

1. Classify the branch: readiness check, read-only inquiry, action flow, recovery, reliability,
   debugger, file transfer, or command lookup. Completion: the active branch is named and only the
   matching reference files from the Decision Guide are loaded.
2. Establish the target: ensure the daemon, device, and session state needed for that branch.
   Completion: a `session_id` or device serial is known, or the missing prerequisite is reported.
3. Run the observe-act-verify loop for UI work: fresh snapshot, one action, wait as needed, fresh
   snapshot or expectation. Completion: the requested state is observed, or the recovery protocol
   reaches its stated limit.
4. Report the outcome: current package/activity or device state, actions taken, relevant artifacts,
   diagnostic IDs, and any unresolved blocker.

## Quick Start

If `android-emu-agent` is not on `PATH`, install it first with `uv tool install android-emu-agent`
(or `pipx install android-emu-agent`). See
<https://alehkot.github.io/android-emu-agent/installation/>. It needs `adb`, and `emulator` for the
`emulator` commands: on `PATH`, or below `ANDROID_SDK_ROOT` / `ANDROID_HOME`.

1. Start the daemon.

```bash
android-emu-agent daemon start
android-emu-agent daemon status
```

1. Verify a device is connected.

```bash
android-emu-agent device list
```

1. If no emulator is running, boot one first.

```bash
android-emu-agent emulator list-avds
android-emu-agent emulator start <avd_name> --wait-boot
```

1. Start a session.

```bash
android-emu-agent session start --device <serial>
# Prints the session id, for example s-abc123
```

1. Run the observe-act-verify loop.

```bash
# Observe
android-emu-agent ui snapshot <session_id> --format text

# Act (one action)
android-emu-agent action tap <session_id> ^g1a1

# Verify
android-emu-agent ui snapshot <session_id> --format text
```

`--format text` prints one line per element. The default JSON output holds the same elements in
several times as many tokens; use it when a script reads the result.

Stop the daemon with `android-emu-agent daemon stop` when you are done. Sessions survive a restart
of the daemon.

## Core Rules

- **Prefer a source checkout over an installed release.** These commands call `android-emu-agent`
  directly, which uses the installed CLI. If you are working inside the android-emu-agent repository
  itself, run every command as `uv run android-emu-agent ...` from the checkout root instead: the
  checkout may contain unpublished changes, so an installed binary can be stale. After switching
  between the two, restart the daemon (`daemon stop`, then `daemon start`) so it does not keep
  serving the previous version.
- **Never act without a user request.** When the user starts a session (e.g. "I'm going to use my
  emulator"), only ensure readiness (daemon up, device connected, session active). Do not tap,
  swipe, type, launch apps, or take any UI action until the user explicitly asks. See
  `references/behavioral-protocols.md` > Session Readiness Check.
- Always copy the complete ref from the latest snapshot. In `^g3a2`, `g3` is the snapshot generation
  and `a2` is the element index; every snapshot numbers the elements anew.
- One action at a time. After an action that changes the screen, take a new snapshot to verify the
  result before you use another ref. Only the fields of one form can be filled from one snapshot.
- If blocked by dialogs or loading, handle the blocker first.
- An action on a ref runs only if exactly one element on the current screen still matches that ref.
  After a "Used stale ref" warning, take a new snapshot before the next action.
- When an action fails, follow the recovery protocol (re-snapshot, visual analysis, then ask user).
  Do not blindly retry. See `references/recovery.md`.
- Confirm before write/destructive actions unless the user explicitly requested them. See
  `references/behavioral-protocols.md` > Write-Action Confirmation Protocol.
- **Read-only first for informational tasks.** When the user asks a question about the UI (e.g. "is
  there a button for...", "what does this screen show", "check if..."), use only read-only methods
  (snapshots, screenshots, scrolling) to answer. Do not tap, type, or otherwise modify UI state to
  investigate. See `references/behavioral-protocols.md` > Inquiry vs. Action Tasks.
- **Missing-elements escalation is mandatory.** If the user reports missing, stale or filtered
  elements (e.g. "snapshot is stale", "components are missing"), follow
  `references/behavioral-protocols.md` > Read-Only Escalation Path to the end. Do not conclude from
  the compact snapshot that an element is absent.

## Decision Guide

Load only the branch files needed for the active task. Match your situation to the right file:

- **Asked to inspect a screen, answer what is visible, or confirm whether UI exists** →
  `references/behavioral-protocols.md` first, then `references/core-loop.md`
- **Asked to run an app flow, test scenario, or repeated automation** → `references/core-loop.md`,
  then `references/ui-automation-patterns.md` or `references/examples.md`
- **Starting a session or understanding the loop** → `references/core-loop.md`
- **Looking up a command or selector syntax** → `references/command-reference.md`
- **Handling a UI scenario** (permissions, dialogs, login, onboarding, navigation, forms, scrolling)
  → `references/ui-automation-patterns.md`
- **Deciding whether to act or confirm first** (inquiry vs. action, write-action confirmation,
  unknown elements) → `references/behavioral-protocols.md`
- **Action failed with an error** → `references/recovery.md`
- **Hit an error or unexpected behavior** → `references/troubleshooting.md`
- **Need a complete end-to-end walkthrough** → `references/examples.md`
- **Need targeted workflow examples** (visual grounding, trace archive, capabilities, intent
  preflight, evidence bundle) → `references/workflow-examples.md`
- **Diagnosing a crash, ANR, or process death** → `references/reliability.md`
- **Investigating runtime behavior with breakpoints/stack/inspect** → `references/debugging.md`
- **Pushing or pulling files to/from device** → `references/files.md`
