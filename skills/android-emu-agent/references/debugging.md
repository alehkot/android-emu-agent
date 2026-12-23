# Debugging Workflows

> **Read this file when** logs and exit reasons do not explain a crash or a wrong value and you need
> to stop a debuggable app in its own code.

`references/command-reference.md > Debug` lists all commands and options.

## Contents

- Choose an Approach
- Attach and Resume
- Breakpoints
- Logpoints
- Exception Breakpoints
- Events
- Read State at a Stop
- Step Through Code
- UI Commands While the Main Thread Is Stopped
- Obfuscated Builds
- Debugger Errors
- Startup and Crash Walkthrough

## Choose an Approach

| Situation                             | Approach                                                                                                                         |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| The app crashed or its process died   | Triage with `references/reliability.md` first. If the stack trace is not enough: exception breakpoint, see the walkthrough below |
| A value or a branch is wrong          | Attach, set a breakpoint, repeat the UI action, inspect                                                                          |
| The problem is in code run at startup | Launch with `--wait-debugger`, attach with `--keep-suspended`                                                                    |
| You need values over many hits        | Logpoint; the app keeps running                                                                                                  |

## Attach and Resume

`debug attach` needs a debuggable build and lets a running app go on. One app takes one debugger, so
Android Studio must not be attached.

To stop in code that runs at startup, hold the app until your breakpoints are set:

```bash
android-emu-agent app launch <session_id> com.example.app --wait-debugger
android-emu-agent debug attach --session <session_id> --package com.example.app --keep-suspended
```

Without `--keep-suspended` the app starts running as soon as you attach. `debug resume` continues
everything the debugger stopped; with `--thread <name>` only that thread. `debug detach` removes all
breakpoints and lets the app run.

## Breakpoints

```bash
android-emu-agent debug break set com.example.app.CartActivity 42 --session <session_id>
android-emu-agent debug break set 'com.example.app.CartActivity*' 57 --session <session_id>
android-emu-agent debug break set com.example.app.CartActivity 42 --session <session_id> --condition 'this.cart.total > 100 && user != null'
```

- **Class pattern.** Code in a lambda, an inner class, or a coroutine can be compiled into a class
  of its own. If the line has no code in the class itself, use `<class>*`. Avoid broad patterns such
  as `com.example.*`: they slow the app down.
- **`status=pending`** means that the class is not loaded yet. The breakpoint becomes active when
  the class loads.
- **A line with a listener or lambda** stops twice: when the line creates the lambda and when the
  lambda runs. `method` tells which: a name with `lambda` or `invoke` is the second one.
- **Conditions** use local variables, parameters, and `this`. A field needs `this.`: write
  `this.attempts > 3`, not `attempts > 3`. Allowed are `!`, `&&`, `||`, `==`, `!=`, `>`, `>=`, `<`,
  `<=`, parentheses, numbers, strings, `true`, `false`, and `null`, but no method calls.

## Logpoints

A breakpoint with `--log-message` records a message at each hit and does not stop the app:

```bash
android-emu-agent debug break set com.example.app.CartActivity 42 --session <session_id> --log-message 'hit {hitCount}: total={this.cart.total}' --capture-stack
android-emu-agent debug break hits --session <session_id>
```

`{hitCount}` counts the hits. Every other placeholder is a path as in `debug inspect`. Add
`--condition` to record only some hits. `debug break hits` keeps the newest 2,000 hits, also after
you have read them.

## Exception Breakpoints

```bash
android-emu-agent debug break-exception set --session <session_id> --class '*' --no-caught --uncaught
android-emu-agent debug break-exception set --session <session_id> --class java.lang.IllegalStateException
```

- The first form stops where an exception is thrown that the app itself does not catch. Android
  ignores a few of these, so the app can go on after `debug resume`.
- Code of the app or its libraries that only passes an exception on also counts as a catch:
  `finally`, `synchronized`, coroutines. If the app crashes without a stop, use the second form with
  the class from the crash log.
- A full class name also covers its subclasses. By default it stops whether or not the app catches
  the exception.
- A pattern with `*` is compared with the name of the thrown class itself. Combine `'*'` with
  `--no-caught`: Android throws and catches many exceptions at every start.

## Events

`debug events` returns the queued events (the newest 2,000 are kept) and removes them.
`debug observe` shows them and keeps them, unless you add `--drain-events`.

| Event                                                  | Meaning                                                                                                       |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `breakpoint_hit`, `exception_hit`                      | A thread is stopped: see `location`, `method`, `thread`, `locals`                                             |
| `logpoint_hit`                                         | A logpoint ran                                                                                                |
| `breakpoint_resolved`, `exception_breakpoint_resolved` | The class has loaded and the breakpoint is active                                                             |
| `breakpoint_invalid`                                   | The class has loaded, but the line has no code                                                                |
| `breakpoint_condition_error`                           | The condition could not be evaluated, so the app did not stop                                                 |
| `vm_disconnected`                                      | The app process ended (`reason`), or the device went away. A crashed app ends when its crash dialog is closed |
| `bridge_disconnected`                                  | The debugger process on this computer ended: attach again                                                     |

## Read State at a Stop

Start with `debug observe --session <session_id> --json`: it returns the app, the stopped threads,
the events, and the stack in one call.

```bash
android-emu-agent debug inspect this.cart --session <session_id> --depth 2
android-emu-agent debug inspect user --session <session_id> --frame 1
android-emu-agent debug eval 'this.cart.toString()' --session <session_id>
```

- A path starts with a local variable, a parameter, `this`, or the id of an object you have seen
  (`obj_3`). Ids are valid until the app continues.
- `--frame 1` looks in the caller. `--depth` goes from 1 to 3. `eval` calls no method but
  `toString()`.
- `truncated=true` means that something was left out. Ask for a longer path rather than more depth.
- Only the thread that reached the breakpoint stops. The commands use `main`; for another thread in
  `suspended_threads`, add `--thread <name>`.

## Step Through Code

`debug step-over`, `debug step-into`, and `debug step-out` wait for the next stop and return its
`location`, `method`, and `locals`.

- `stopped_by` in the result: a breakpoint or exception stopped the thread before the step ended.
- `status=timeout`: the thread is still running, for example in I/O or a loop. Check `debug events`,
  then set a breakpoint further ahead.
- Frames marked `coroutine_internal` are `kotlinx.coroutines` code. Step out until you reach the
  app's own code.

## UI Commands While the Main Thread Is Stopped

A stopped `main` thread cannot draw or handle input. A snapshot then takes about 15 seconds and
shows only the system bars. Run `debug resume` before you use `ui`, `action`, or `wait` commands.

Keep stops of `main` short. Android can report the app as not responding after about 5 seconds, and
results carry a `warning` after 8 seconds.

## Obfuscated Builds

Load the mapping file of the same build right after you attach, before you set breakpoints:

```bash
android-emu-agent debug mapping load app/build/outputs/mapping/release/mapping.txt --session <session_id>
```

Then use the original class and field names in patterns and paths. Results show them too.

## Debugger Errors

| Error                                      | What to do                                                                                          |
| ------------------------------------------ | --------------------------------------------------------------------------------------------------- |
| `ERR_JDK_NOT_FOUND`, `ERR_JDK_UNSUPPORTED` | Ask the user to install JDK 17 or newer and to set `JAVA_HOME` to it                                |
| `ERR_APP_NOT_DEBUGGABLE`                   | Use a debug build                                                                                   |
| `ERR_DEBUG_ATTACH_FAILED`                  | Another debugger is probably attached: close it, or restart the app                                 |
| `ERR_VARIABLE_NOT_FOUND`                   | The message lists the names in the frame. Try `this.<name>` or `--frame 1`                          |
| `ERR_BREAKPOINT_INVALID_LINE`              | Use a line with code, or the pattern `<class>*`                                                     |
| `ERR_NOT_SUSPENDED`                        | The thread is running. Values can be read only at a stop                                            |
| `ERR_VM_DISCONNECTED`                      | The app process ended. Find the reason with `reliability exit-info`, relaunch the app, attach again |
| `status=unresponsive`                      | Repeat `debug status` once, then detach and attach again                                            |

## Startup and Crash Walkthrough

```bash
# Hold the app at its start and set breakpoints
android-emu-agent app launch <session_id> com.example.app --wait-debugger
android-emu-agent debug attach --session <session_id> --package com.example.app --keep-suspended
android-emu-agent debug break set com.example.app.LoginActivity 42 --session <session_id>
android-emu-agent debug break-exception set --session <session_id> --class '*' --no-caught --uncaught
android-emu-agent debug resume --session <session_id>

# Repeat until events contains breakpoint_hit or exception_hit
android-emu-agent debug observe --session <session_id> --json

# Look around, then let the app go on before you use UI commands
android-emu-agent debug inspect this --session <session_id>
android-emu-agent debug step-over --session <session_id>
android-emu-agent debug resume --session <session_id>
android-emu-agent ui snapshot <session_id> --format text

android-emu-agent debug detach --session <session_id>
```
