# Core Loop Deep Dive

> **Read this file when** you need to understand the observe-act-verify loop, snapshot format, or
> the decision process between observing and acting.

## Observe

Request a UI snapshot to see interactive elements:

```bash
android-emu-agent ui snapshot <session_id> --format text
```

The first line shows the foreground app and activity. It adds `dialogs=` (`runtime_permission`,
`anr`, `crash`) while a system dialog is open and `keyboard=visible` while the keyboard is. Every
other line is one element:

```text
session=s-abc123 generation=1 elements=3 app=com.example.app/.LoginActivity keyboard=visible
^g1a1 textfield 'Email' id=com.example.app:id/email bounds=[40, 357, 1240, 493] focused
^g1a2 checkbox 'Remember me' id=- bounds=[40, 493, 1240, 629] checked
^g1a3 button 'Sign in' id=com.example.app:id/login bounds=[40, 629, 1240, 773] disabled
```

A ref has the form `^g<generation>a<element>`: `^g3a2` is element 2 of snapshot 3. The states
`checked`, `selected`, `focused` and `disabled` appear only when they apply.

Without `--format text` you get JSON: the app, dialogs and keyboard under `context`, and for each
element `ref`, `role`, `label`, `resource_id`, `bounds` and `state` (`checked`, `enabled`, …).

The default snapshot lists the elements you can act on, in XML layouts as well as in Compose and
Litho. Add `--full` when the target is not in it (labels, images, containers, text inside a
WebView). Use `--raw` for the XML hierarchy when you debug the UI tree itself.

## Decide

Quick decision checklist (work through in order):

1. **Blocker check** — Does the snapshot report a system dialog, or a system package (`android`,
   `com.google.android.permissioncontroller`, `com.android.systemui`) as the app? If yes, handle the
   dialog first (see
   `references/ui-automation-patterns.md > Handling Permission Dialogs / System Dialogs`).
2. **Task intent** — Is the user asking for information (inquiry) or requesting an action? If
   inquiry, use only read-only methods (snapshot, screenshot, scroll). If ambiguous, default to
   inquiry. (Full protocol: `references/behavioral-protocols.md > Inquiry vs. Action Tasks`.)
3. **Target identification** — Find the target element by `^ref`, label, or role. If the element is
   unlabeled or its purpose is unclear, do not tap without user confirmation. (Full protocol:
   `references/behavioral-protocols.md > Unknown and Unlabeled Elements`.)
4. **Risk classification** — Is this a write/destructive action (delete, submit, purchase, reset)?
   If the agent is choosing to do it autonomously (not explicitly requested by user), confirm first.
   (Full protocol: `references/behavioral-protocols.md > Write-Action Confirmation Protocol`.)
5. **Proceed** — If no blockers, task is an action, target is identified, and risk is acceptable,
   execute the action.

## Act

Execute one action at a time using the `^ref` from the current snapshot, for example one of these:

```bash
android-emu-agent action tap <session_id> ^g1a1
android-emu-agent action set-text <session_id> ^g1a2 "username"
android-emu-agent action back <session_id>
```

Before each action, the daemon looks for the ref's element on the current screen. It acts only if
exactly one element matches; otherwise it returns an error and presses nothing (see
`references/ui-automation-patterns.md > Dealing With Stale Refs`).

If an action fails, follow the Action Failure Recovery Protocol (`references/recovery.md`): Level 1
re-snapshots automatically, Level 2 uses screenshots for visual analysis, Level 3 asks the user for
guidance.

## Verify

Take a new snapshot to confirm the action had the expected effect:

```bash
android-emu-agent ui snapshot <session_id> --format text
```

Verify that the expected UI change occurred and no error dialogs appeared. If the expected state is
not present, treat this as a potential action failure and enter the recovery protocol at Level 1
(see `references/recovery.md`).
