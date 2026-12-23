# UI Automation Patterns

> **Read this file when** you need to handle a specific UI scenario: permissions, system dialogs,
> stale refs, waiting, login, onboarding, navigation, forms, or scrolling.

For when to confirm an action first, see `references/behavioral-protocols.md`.

Comments in the examples show the lines of the text snapshot that matter.

## Contents

- Handling Permission Dialogs
- Handling System Dialogs
- Handling System Surfaces
- Dealing With Stale Refs
- Waiting for UI Stability
- Login and Authentication Flows
- Skipping Onboarding and Tutorials
- Navigation Patterns
- Form Filling
- Scrolling to Find Elements

## Handling Permission Dialogs

The first line of the snapshot has `dialogs=runtime_permission`. The labels of the buttons depend on
the Android version and the language. Their ids do not (Android 10 and newer); all of them have the
prefix `com.android.permissioncontroller:id/`:

| Button                | Id                                        |
| --------------------- | ----------------------------------------- |
| "Allow"               | `permission_allow_button`                 |
| "While using the app" | `permission_allow_foreground_only_button` |
| "Only this time"      | `permission_allow_one_time_button`        |
| "Don’t allow"         | `permission_deny_button`                  |

Android writes "Don’t allow" with a curly apostrophe, so `text:"Don't allow"` with a straight one
finds nothing. Use the ref or the id.

```bash
android-emu-agent ui snapshot s-abc123 --format text
# app=com.google.android.permissioncontroller/… dialogs=runtime_permission
# ^g1a8 button 'While using the app'

# Grant the permission
android-emu-agent action tap s-abc123 ^g1a8

# Or deny it, without a snapshot
android-emu-agent action tap s-abc123 id:com.android.permissioncontroller:id/permission_deny_button

# An app can ask for several permissions in a row
android-emu-agent ui snapshot s-abc123 --format text
# app=com.example.app/.MainActivity
```

If the dialog itself is not part of the task, grant the permission before the app starts:

```bash
android-emu-agent system permissions grant com.example.app android.permission.CAMERA --session s-abc123
android-emu-agent app launch s-abc123 com.example.app
```

## Handling System Dialogs

`dialogs=anr` means "… isn't responding", `dialogs=crash` means "… keeps stopping". `app=` still
names the app behind the dialog, so look at `dialogs=` after each action.

| Button      | Id                         | Effect                            |
| ----------- | -------------------------- | --------------------------------- |
| "Wait"      | `android:id/aerr_wait`     | Give the frozen app more time     |
| "Close app" | `android:id/aerr_close`    | End the app                       |
| "App info"  | `android:id/aerr_app_info` | Open the settings page of the app |

```bash
android-emu-agent ui snapshot s-abc123 --format text
# app=com.example.app/.MainActivity dialogs=anr
# ^g1a1 text 'MyApp isn't responding'
# ^g1a2 button 'Close app'
# ^g1a3 button 'Wait'

android-emu-agent action tap s-abc123 ^g1a2
android-emu-agent app launch s-abc123 com.example.app
```

A snapshot of a frozen app takes about 15 seconds, and the first one can show only the system bars.
Take a second one to see the dialog. If the user did not expect the crash or ANR, find the cause
with `references/reliability.md` before you go on.

## Handling System Surfaces

Open the notification shade or Quick Settings only when the task needs it:

```bash
android-emu-agent system notifications open --session s-abc123
android-emu-agent ui snapshot s-abc123 --format text
android-emu-agent system notifications close --session s-abc123

android-emu-agent system quick-settings open --session s-abc123
```

## Dealing With Stale Refs

A ref stands for one element of one snapshot. Before each action, the daemon looks for that element
on the current screen: its class, id, text and description all have to match, or its place on the
screen if it has no id, text or description. What was typed into a text field does not count. The
action then happens where the element is now, so a ref keeps working after a scroll or when the
layout moves.

Unless exactly one element matches, nothing is pressed:

| Result                               | Meaning                                                        |
| ------------------------------------ | -------------------------------------------------------------- |
| `done` with "Used stale ref" warning | The ref is from an older snapshot; its element is still there  |
| `ERR_STALE_REF`                      | The ref is from an older snapshot; its element cannot be found |
| `ERR_NOT_FOUND`                      | The ref is from the latest snapshot; the screen has changed    |
| `ERR_AMBIGUOUS_SELECTOR`             | Several elements now look like it                              |

In all three error cases, take a new snapshot and find the element again.

An element whose text changes by itself, such as a countdown, no longer matches its ref a moment
later. Target it with an `id:` or `text-matches:` selector instead.

To avoid stale refs, use the refs of the latest snapshot, take a new snapshot after an action that
changes the screen, and run `wait idle` before the snapshot while something is moving.

## Waiting for UI Stability

| Scenario              | Wait Command                                       |
| --------------------- | -------------------------------------------------- |
| App launch            | `wait activity` or `wait idle`                     |
| Navigation/transition | `wait activity` or `wait idle`                     |
| Form submission       | `wait text` for success/error or `wait activity`   |
| Loading indicator     | `wait gone` for spinner, `wait exists` for content |
| Dialog appearance     | `wait exists` with expected text                   |
| Animation             | `wait idle`                                        |

```bash
android-emu-agent wait idle s-abc123 --timeout-ms 5000
android-emu-agent wait activity s-abc123 "HomeActivity" --timeout-ms 10000
android-emu-agent wait text s-abc123 "Welcome back" --timeout-ms 5000
android-emu-agent wait gone s-abc123 --text "Loading..." --timeout-ms 15000

# Richer conditions when the exact text is not known
android-emu-agent wait exists s-abc123 --text-contains "Continue" --timeout-ms 5000
android-emu-agent wait exists s-abc123 --id-matches ".*checkout.*" --timeout-ms 5000
```

Wait for the thing you need next rather than for `idle` when you know it: an app that loads data can
be idle before the data is there.

## Login and Authentication Flows

| Element        | What to look for in the snapshot                                  |
| -------------- | ----------------------------------------------------------------- |
| Username field | id with `username`, `email` or `login`; label with the same words |
| Password field | id or label with `password`                                       |
| Submit button  | label "Sign in", "Log in" or "Submit"                             |
| Error message  | text with "incorrect", "invalid" or "failed"                      |

```bash
# 1. Launch app and wait for login screen
android-emu-agent app launch s-abc123 com.example.app
android-emu-agent wait idle s-abc123 --timeout-ms 5000
android-emu-agent ui snapshot s-abc123 --format text
# ^g1a1 textfield 'Email'
# ^g1a2 textfield 'Password'
# ^g1a3 button 'Sign in'

# 2. Fill in both fields; set-text focuses a field and replaces its text
android-emu-agent action set-text s-abc123 ^g1a1 "user@example.com"
android-emu-agent action set-text s-abc123 ^g1a2 "secretpassword"

# 3. Check the fields and submit
android-emu-agent ui snapshot s-abc123 --format text
# ^g2a3 button 'Sign in'
android-emu-agent action tap s-abc123 ^g2a3

# 4. Wait and verify success, or look for an error message
android-emu-agent wait activity s-abc123 "HomeActivity" --timeout-ms 15000
android-emu-agent ui snapshot s-abc123 --format text
```

If the keyboard hides the button, the snapshot does not list it and its first line has
`keyboard=visible`. Run `action back` once to close the keyboard, then take a new snapshot. While no
keyboard is visible, `action back` leaves the screen.

Social login can open a WebView, a browser, or `com.google.android.gms`. Ask the user to choose an
account or to complete a second factor.

## Skipping Onboarding and Tutorials

Onboarding screens have activity names like `*Onboarding*`, `*Welcome*` or `*Intro*` and buttons
like "Skip", "Next" or "Get started". Prefer "Skip". Without it, tap through the pages with a
selector, so that you need no snapshot in between:

```bash
android-emu-agent action tap s-abc123 'text:Skip || text:Next || text:"Get started"'
android-emu-agent wait idle s-abc123
```

If the pages have no button, use `action swipe left -s s-abc123`.

For repeated tests, save the state after onboarding once and restore it before each run:

```bash
android-emu-agent emulator snapshot save emulator-5554 post-onboarding
android-emu-agent emulator snapshot restore emulator-5554 post-onboarding
```

## Navigation Patterns

- **Tabs and bottom navigation:** the current tab has `selected` at the end of its line.
- **Navigation drawer:** the button is often labeled "Open navigation drawer". The items appear only
  in the snapshot after the tap.
- **Overflow menu:** the button is labeled "More options".
- **Back:** `action back` is the system button. The arrow in the toolbar is labeled "Navigate up"
  and can lead to another screen.

```bash
android-emu-agent ui snapshot s-abc123 --format text
# ^g1a3 button 'More options'
android-emu-agent action tap s-abc123 ^g1a3
android-emu-agent wait idle s-abc123
android-emu-agent ui snapshot s-abc123 --format text
# ^g2a1 clickable 'Settings'
android-emu-agent action tap s-abc123 ^g2a1
```

## Form Filling

```bash
android-emu-agent ui snapshot s-abc123 --format text
# ^g1a1 textfield 'Name'
# ^g1a2 textfield 'Comment'
# ^g1a5 checkbox 'I agree'

# Focus the field and replace its text
android-emu-agent action set-text s-abc123 ^g1a1 "My text input"

# Empty a field
android-emu-agent action clear s-abc123 ^g1a2

# A tap switches a checkbox or toggle
android-emu-agent action tap s-abc123 ^g1a5

android-emu-agent ui snapshot s-abc123 --format text
# ^g2a5 checkbox 'I agree' checked
```

- **`ERR_NOT_EDITABLE`:** the target is not a text field, for example the label next to it.
- **Dropdowns and date pickers:** tap the field, take a new snapshot, and tap the option there. A
  date picker needs a last tap on "OK".
- **Validation errors:** look in a new snapshot for text such as "required", "invalid" or "must be".

## Scrolling to Find Elements

```bash
android-emu-agent action scroll down -s s-abc123
android-emu-agent wait idle s-abc123
android-emu-agent ui snapshot s-abc123 --format text
# Repeat until the target appears
```

- Stop when a new snapshot shows the same elements as the one before: that is the end of the list.
  Set a limit, for example 10 scrolls.
- If the screen has several lists, scroll the right one: `--in ^g1a5`, with the ref of the list.
- `--distance` is a fraction of the `--in` container. Without `--in`, it is a fraction of the middle
  70% of the screen, which keeps the gesture off the system bars. The default is 0.8; use 0.3 near
  the target.
- `scroll left` and `scroll right` move through horizontal lists.
