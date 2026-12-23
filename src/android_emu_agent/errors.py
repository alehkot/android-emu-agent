"""Error model - Actionable errors with remediation hints."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentError(Exception):
    """
    Base error with context and remediation guidance.

    All errors should be actionable - tell the caller what went wrong
    and what they can do about it.
    """

    code: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)
    remediation: str = ""

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"

    def to_dict(self) -> dict[str, Any]:
        """Convert to JSON-serializable dict."""
        return {
            "code": self.code,
            "message": self.message,
            "context": self.context,
            "remediation": self.remediation,
        }


# Specific error constructors for common cases


def stale_ref_error(ref: str, ref_generation: int, current_generation: int) -> AgentError:
    """Create error for stale ref usage."""
    return AgentError(
        code="ERR_STALE_REF",
        message=f"Ref {ref} is from generation {ref_generation}, current is {current_generation}",
        context={
            "ref": ref,
            "ref_generation": ref_generation,
            "current_generation": current_generation,
        },
        remediation="Take a new snapshot with 'ui snapshot' and use fresh ^refs",
    )


def not_found_error(ref_or_selector: str, locator: dict[str, Any] | None = None) -> AgentError:
    """Create error for a selector that matches nothing, or a ref whose element is not there."""
    if locator is None:
        return AgentError(
            code="ERR_NOT_FOUND",
            message=f"Element not found: {ref_or_selector}",
            context={"target": ref_or_selector, "locator": None},
            remediation=(
                "Take a new snapshot with 'ui snapshot' and verify element exists. Selectors see "
                "only the focused window: use a ^ref for popups such as search suggestions."
            ),
        )
    label = f' ("{locator["label"]}")' if locator.get("label") else ""
    return AgentError(
        code="ERR_NOT_FOUND",
        message=f"Element is not on screen as it was in the snapshot: {ref_or_selector}{label}",
        context={"target": ref_or_selector, "locator": locator},
        remediation=(
            "It is gone, or its id, text or description changed. Take a new snapshot with "
            "'ui snapshot' and use a fresh ^ref. If its text never stops changing, as in a "
            "timer, use an id: or text-matches: selector."
        ),
    )


def not_editable_error(target: str, class_name: str) -> AgentError:
    """Create error for typing into something that is not a text field."""
    return AgentError(
        code="ERR_NOT_EDITABLE",
        message=f"Not a text field: {target} ({class_name})",
        context={"target": target, "class": class_name},
        remediation=(
            "Take a snapshot and target an element with role 'textfield'. "
            "For a custom editor that does not report one, use coords:x,y."
        ),
    )


def timeout_error(
    operation: str, timeout_ms: float, last_context: dict[str, Any] | None = None
) -> AgentError:
    """Create error for timeout."""
    return AgentError(
        code="ERR_TIMEOUT",
        message=f"Operation timed out: {operation}",
        context={"operation": operation, "timeout_ms": timeout_ms, "last_context": last_context},
        remediation="Increase timeout or check if condition can be met",
    )


def device_offline_error(serial: str) -> AgentError:
    """Create error for offline device."""
    return AgentError(
        code="ERR_DEVICE_OFFLINE",
        message=f"Device offline: {serial}",
        context={"serial": serial},
        remediation=(
            "Compare 'device list' with 'adb devices'. If only adb lists the device, it is not "
            "responding: restart it. Otherwise reconnect it."
        ),
    )


def permission_error(operation: str) -> AgentError:
    """Create error for permission denied."""
    return AgentError(
        code="ERR_PERMISSION",
        message=f"Permission denied: {operation}",
        context={"operation": operation},
        remediation="Check device is rooted or emulator has required permissions",
    )


def session_expired_error(session_id: str) -> AgentError:
    """Create error for expired session."""
    return AgentError(
        code="ERR_SESSION_EXPIRED",
        message=f"Session expired: {session_id}",
        context={"session_id": session_id},
        remediation="Start a new session with 'session start --device <serial>'",
    )


def not_emulator_error(serial: str) -> AgentError:
    """Create error for non-emulator device."""
    return AgentError(
        code="ERR_NOT_EMULATOR",
        message=f"Not an emulator: {serial}",
        context={"serial": serial},
        remediation="Snapshots only work on emulators. Use a serial like 'emulator-5554'.",
    )


def console_connect_error(port: int) -> AgentError:
    """Create error for emulator console connection failure."""
    return AgentError(
        code="ERR_CONSOLE_CONNECT",
        message=f"Cannot connect to emulator console on port {port}",
        context={"port": port},
        remediation="Ensure emulator is running and console port is accessible.",
    )


def console_auth_error(reason: str) -> AgentError:
    """Create error for emulator console authentication failures."""
    return AgentError(
        code="ERR_CONSOLE_AUTH",
        message="Emulator console authentication failed",
        context={"reason": reason},
        remediation=(
            "Ensure ~/.emulator_console_auth_token exists, is readable, and contains one "
            "non-whitespace token."
        ),
    )


def log_follow_unsupported_error() -> AgentError:
    """Create error for the non-streaming artifact log follow mode."""
    return AgentError(
        code="ERR_LOG_FOLLOW_UNSUPPORTED",
        message="Artifact log capture does not support live streaming",
        context={"follow": True},
        remediation=(
            "Omit --follow for a bounded artifact, or run "
            "'adb -s <emulator-serial> logcat' for a live stream."
        ),
    )


def invalid_artifact_name_error(filename: str) -> AgentError:
    """Create error for an unsafe managed artifact filename."""
    return AgentError(
        code="ERR_INVALID_ARTIFACT_NAME",
        message=f"Invalid artifact filename: {filename!r}",
        context={"filename": filename},
        remediation=(
            "Use a plain filename of at most 200 UTF-8 bytes without directories, path separators, "
            "or control characters."
        ),
    )


def ambiguous_selector_error(selector: str, match_count: int) -> AgentError:
    """Create error when a single-target selector matches multiple elements."""
    return AgentError(
        code="ERR_AMBIGUOUS_SELECTOR",
        message=f"Selector matched {match_count} elements: {selector}",
        context={"selector": selector, "match_count": match_count},
        remediation=(
            "Use a fresh ^ref or add id, class, text, description, or state filters until exactly "
            "one element matches."
        ),
    )


def snapshot_failed_error(name: str, reason: str) -> AgentError:
    """Create error for snapshot operation failure."""
    return AgentError(
        code="ERR_SNAPSHOT_FAILED",
        message=f"Snapshot '{name}' failed: {reason}",
        context={"name": name, "reason": reason},
        remediation="Check snapshot name exists with 'emulator -avd <name> -snapshot-list'.",
    )


def sdk_tool_not_found_error(tool: str) -> AgentError:
    """Create error for missing Android SDK command-line tools."""
    return AgentError(
        code="ERR_SDK_TOOL_NOT_FOUND",
        message=f"Android SDK tool not found: {tool}",
        context={"tool": tool},
        remediation=(
            "Ensure ANDROID_SDK_ROOT or ANDROID_HOME is set and add the Android SDK tool directories "
            "to PATH: platform-tools for adb, emulator for emulator, and cmdline-tools/latest/bin "
            "for avdmanager."
        ),
    )


def emulator_command_error(command: str, reason: str) -> AgentError:
    """Create error for emulator CLI failures."""
    return AgentError(
        code="ERR_EMULATOR_COMMAND",
        message=f"Emulator command failed: {command}",
        context={"command": command, "reason": reason},
        remediation=(
            "Verify the emulator binary is installed, the AVD exists, and the provided flags are "
            "valid for your Android SDK version."
        ),
    )


def avd_not_found_error(avd_name: str) -> AgentError:
    """Create error for unknown AVD names."""
    return AgentError(
        code="ERR_AVD_NOT_FOUND",
        message=f"AVD not found: {avd_name}",
        context={"avd_name": avd_name},
        remediation=(
            "List available AVDs with 'android-emu-agent emulator list-avds' or create one with "
            "'avdmanager'."
        ),
    )


def emulator_launch_failed_error(avd_name: str, reason: str) -> AgentError:
    """Create error for emulator process launch failures."""
    return AgentError(
        code="ERR_EMULATOR_LAUNCH_FAILED",
        message=f"Failed to start emulator for AVD '{avd_name}': {reason}",
        context={"avd_name": avd_name, "reason": reason},
        remediation=(
            "Check the AVD configuration, confirm required SDK system images are installed, and "
            "retry with fewer emulator flags if needed."
        ),
    )


def invalid_snapshot_name_error(name: str) -> AgentError:
    """Create error for an unsafe or unsupported emulator snapshot name."""
    return AgentError(
        code="ERR_INVALID_SNAPSHOT_NAME",
        message=f"Invalid emulator snapshot name: {name!r}",
        context={"name": name},
        remediation=(
            "Use 1-128 letters, digits, dots, underscores, or hyphens with no spaces or newlines."
        ),
    )


def invalid_emulator_port_error(port: int) -> AgentError:
    """Create error for an unsupported emulator console port."""
    return AgentError(
        code="ERR_INVALID_EMULATOR_PORT",
        message=f"Invalid emulator console port: {port}",
        context={"port": port},
        remediation="Use an even console port from 5554 through 5584.",
    )


def daemon_start_error(pid: int, reason: str) -> AgentError:
    """Create an actionable error when a spawned daemon is not ready."""
    return AgentError(
        code="ERR_DAEMON_START_FAILED",
        message=f"Daemon startup failed (pid {pid}): {reason}",
        context={"pid": pid, "reason": reason},
        remediation=(
            "Inspect ~/.android-emu-agent/daemon.log and run 'daemon status' before retrying. "
            "A process that has not become healthy may still be starting; it was not terminated."
        ),
    )


def daemon_offline_error(reason: str) -> AgentError:
    """Create error for a lost connection, after which nobody knows if the command ran."""
    return AgentError(
        code="ERR_DAEMON_OFFLINE",
        message=f"No connection to the daemon: {reason}",
        context={"reason": reason},
        remediation=(
            "Run 'daemon status' and inspect ~/.android-emu-agent/daemon.log. The command may "
            "have run, so check its effect before repeating it."
        ),
    )


def daemon_timeout_error(request: str, timeout_seconds: float | None) -> AgentError:
    """Create error for a request that the daemon did not answer in time."""
    return AgentError(
        code="ERR_DAEMON_TIMEOUT",
        message=f"No answer from the daemon within {timeout_seconds} seconds: {request}",
        context={"request": request, "timeout_seconds": timeout_seconds},
        remediation=(
            "The command may still be running, so check its effect before repeating it. "
            "A frozen app or a busy device can cause this."
        ),
    )


def daemon_internal_error(reason: str) -> AgentError:
    """Create error for a failure in the daemon that no handler expected."""
    return AgentError(
        code="ERR_DAEMON_INTERNAL",
        message=f"Unexpected error in the daemon: {reason}",
        context={"reason": reason},
        remediation=(
            "Inspect ~/.android-emu-agent/daemon.log. The command may have run in part, so "
            "check its effect before repeating it."
        ),
    )


def daemon_identity_error(pid: int) -> AgentError:
    """Create error when a PID file cannot be tied to the live daemon socket."""
    return AgentError(
        code="ERR_DAEMON_IDENTITY",
        message=f"PID {pid} is running but does not own the daemon socket",
        context={"pid": pid},
        remediation=(
            "Inspect ~/.android-emu-agent/daemon.log and the process before removing daemon.pid "
            "or terminating it manually."
        ),
    )


def daemon_stop_timeout_error(pid: int, timeout_seconds: float) -> AgentError:
    """Create error when a signalled daemon is still running after the stop wait."""
    return AgentError(
        code="ERR_DAEMON_STOP_TIMEOUT",
        message=f"Daemon (pid {pid}) is still running {timeout_seconds:g} seconds after SIGTERM",
        context={"pid": pid, "timeout_seconds": timeout_seconds},
        remediation=(
            "It may still be finishing requests, traces or debugger sessions. Run 'daemon status' "
            "before retrying, and inspect ~/.android-emu-agent/daemon.log if it does not exit."
        ),
    )


def invalid_package_error(package: str) -> AgentError:
    """Create error for invalid package name."""
    return AgentError(
        code="ERR_INVALID_PACKAGE",
        message=f"Invalid package name: {package}",
        context={"package": package},
        remediation="Package names must be like 'com.example.app'.",
    )


def package_not_found_error(package: str) -> AgentError:
    """Create error for package not installed."""
    return AgentError(
        code="ERR_PACKAGE_NOT_FOUND",
        message=f"Package not found: {package}",
        context={"package": package},
        remediation="Check package is installed with 'adb shell pm list packages'.",
    )


def invalid_uri_error(uri: str) -> AgentError:
    """Create error for invalid URI."""
    return AgentError(
        code="ERR_INVALID_URI",
        message=f"Invalid URI: {uri}",
        context={"uri": uri},
        remediation="URI must include a scheme and value (e.g., https://, myapp://, or mailto:).",
    )


def invalid_selector_error(selector: str) -> AgentError:
    """Create error for invalid selector syntax."""
    return AgentError(
        code="ERR_INVALID_SELECTOR",
        message=f"Invalid selector: {selector}",
        context={"selector": selector},
        remediation=(
            "Use ^ref, text:..., id:..., desc:..., or coords:x,y. For the shell, put single quotes "
            "around a selector that needs its own quotes: 'text:\"Order id: 5\"'."
        ),
    )


def adb_not_found_error() -> AgentError:
    """Create error for missing adb binary."""
    return AgentError(
        code="ERR_ADB_NOT_FOUND",
        message="adb command not found",
        context={},
        remediation="Install Android platform-tools and ensure adb is in PATH.",
    )


def adb_command_error(command: str, reason: str) -> AgentError:
    """Create error for adb command failure."""
    # Text output prints only the message, so add the first line of adb's explanation;
    # context keeps all of it.
    lines = [line.strip() for line in reason.splitlines()]
    # Android puts "Exception occurred while executing 'put':" above the exception itself.
    summary = next((line for line in lines if line and not line.endswith(":")), "")
    return AgentError(
        code="ERR_ADB_COMMAND",
        message=f"adb command failed: {command}" + (f" ({summary})" if summary else ""),
        context={"command": command, "reason": reason},
        remediation="Check adb connection and command arguments, then retry.",
    )


def process_not_found_error(package: str) -> AgentError:
    """Create error for missing process."""
    return AgentError(
        code="ERR_PROCESS_NOT_FOUND",
        message=f"Process not running for {package}",
        context={"package": package},
        remediation="Ensure the app is running and try again.",
    )


def file_not_found_error(path: str) -> AgentError:
    """Create error for missing local file."""
    return AgentError(
        code="ERR_FILE_NOT_FOUND",
        message=f"Local file not found: {path}",
        context={"path": path},
        remediation="Verify the local path and try again.",
    )


def jdk_not_found_error() -> AgentError:
    """Create error for missing JDK."""
    return AgentError(
        code="ERR_JDK_NOT_FOUND",
        message="Java not found in PATH or JAVA_HOME",
        context={},
        remediation=(
            "JDK 17+ required for the debugger. "
            "Install via 'brew install openjdk@17' or use Android Studio's bundled JDK."
        ),
    )


def jdk_unsupported_error(detected_version: str) -> AgentError:
    """Create error for a Java runtime that cannot run the debugger bridge."""
    return AgentError(
        code="ERR_JDK_UNSUPPORTED",
        message=f"JDK 17+ required; detected {detected_version}",
        context={"detected_version": detected_version},
        remediation=(
            "Install JDK 17 or later and point JAVA_HOME to it, "
            "or use Android Studio's bundled JDK."
        ),
    )


def bridge_not_running_error(reason: str = "") -> AgentError:
    """Create error for bridge JAR not found or not startable."""
    return AgentError(
        code="ERR_BRIDGE_NOT_RUNNING",
        message=f"JDI Bridge not available: {reason}" if reason else "JDI Bridge not available",
        context={"reason": reason},
        remediation=(
            "The daemon downloads the bridge automatically on first use; check network access "
            "and retry. To use a local JAR, set ANDROID_EMU_AGENT_BRIDGE_JAR to its path "
            "(in a source checkout, build one with './scripts/dev.sh build-bridge')."
        ),
    )


def bridge_download_failed_error(url: str, reason: str) -> AgentError:
    """Create error for bridge artifact download failures."""
    return AgentError(
        code="ERR_BRIDGE_DOWNLOAD_FAILED",
        message=f"Could not download JDI Bridge artifact: {url}",
        context={"url": url, "reason": reason},
        remediation=(
            "Check network access and that the GitHub release for this version publishes the "
            "bridge JAR, then retry. Alternatively set ANDROID_EMU_AGENT_BRIDGE_JAR to a local "
            "JAR path (in a source checkout, build one with './scripts/dev.sh build-bridge')."
        ),
    )


def bridge_timeout_error(method: str, timeout_seconds: float) -> AgentError:
    """Create error for a debugger request that got no answer in time."""
    return AgentError(
        code="ERR_BRIDGE_TIMEOUT",
        message=f"The debugger did not answer '{method}' within {timeout_seconds:g}s",
        context={"method": method, "timeout_seconds": timeout_seconds},
        remediation=(
            "Check 'debug status', then retry. A class pattern that matches many classes is slow: "
            "use a more exact one."
        ),
    )


def debug_request_failed_error(method: str, reason: str) -> AgentError:
    """Create error for a request that the debugger received and refused."""
    return AgentError(
        code="ERR_DEBUG_REQUEST_FAILED",
        message=f"Debugger request '{method}' failed: {reason}",
        context={"reason": reason},
        remediation=(
            "Check the ids and names: 'debug break list', 'debug threads' and 'debug stack' show "
            "the current ones."
        ),
    )


def debug_attach_failed_error(package: str, reason: str) -> AgentError:
    """Create error for a debuggable app that did not accept the debugger."""
    return AgentError(
        code="ERR_DEBUG_ATTACH_FAILED",
        message=f"Could not attach to {package}: {reason}",
        context={"package": package, "reason": reason},
        remediation=(
            "Android allows one debugger per app. Close the other one (Android Studio, or 'debug "
            "attach' in another session) or relaunch the app, then retry."
        ),
    )


def variable_not_found_error(reason: str) -> AgentError:
    """Create error for a name that the frame or object does not have."""
    return AgentError(
        code="ERR_VARIABLE_NOT_FOUND",
        message=reason[:1].upper() + reason[1:],
        context={"reason": reason},
        remediation=(
            "Use a name from the frame, 'this.<field>' for a field of the current object, or "
            "'--frame 1' to look in the caller."
        ),
    )


def bridge_crashed_error(reason: str = "") -> AgentError:
    """Create error for bridge subprocess crash."""
    return AgentError(
        code="ERR_BRIDGE_CRASHED",
        message=f"JDI Bridge process crashed: {reason}" if reason else "JDI Bridge process crashed",
        context={"reason": reason},
        remediation="Check daemon logs for bridge stderr output. Retry the command.",
    )


def app_not_debuggable_error(package: str) -> AgentError:
    """Create error for non-debuggable app."""
    return AgentError(
        code="ERR_APP_NOT_DEBUGGABLE",
        message=f"App is not debuggable: {package}",
        context={"package": package},
        remediation=(
            "The app must be built with android:debuggable=true, "
            "or the device must be running a userdebug/eng build."
        ),
    )


def not_suspended_error(thread_name: str | None = None) -> AgentError:
    """Create error for operations that require a suspended thread."""
    thread_hint = f" for thread '{thread_name}'" if thread_name else ""
    return AgentError(
        code="ERR_NOT_SUSPENDED",
        message=f"Thread is not suspended{thread_hint}",
        context={"thread_name": thread_name},
        remediation="Pause execution at a breakpoint or with a step command, then retry.",
    )


def step_timeout_error(action: str, thread_name: str, timeout_seconds: float) -> AgentError:
    """Create error for step command timeout."""
    return AgentError(
        code="ERR_STEP_TIMEOUT",
        message=f"{action} did not complete within {timeout_seconds:g}s on thread '{thread_name}'",
        context={
            "action": action,
            "thread_name": thread_name,
            "timeout_seconds": timeout_seconds,
        },
        remediation=(
            "Use 'debug resume' to continue execution, then set a breakpoint further ahead "
            "or increase --timeout-seconds."
        ),
    )


def object_collected_error() -> AgentError:
    """Create error for stale object references after resume/step."""
    return AgentError(
        code="ERR_OBJECT_COLLECTED",
        message="Object reference is stale",
        context={},
        remediation="Resume to a fresh suspension point (breakpoint/step), then inspect again.",
    )


def class_not_found_error(class_pattern: str) -> AgentError:
    """Create error for unresolved breakpoint class targets."""
    return AgentError(
        code="ERR_CLASS_NOT_FOUND",
        message=f"Breakpoint target class not found: {class_pattern}",
        context={"class_pattern": class_pattern},
        remediation=(
            "Verify the fully-qualified class name and that the class is loaded in the target "
            "process, then retry."
        ),
    )


def breakpoint_invalid_line_error(class_pattern: str, line: int) -> AgentError:
    """Create error for breakpoints set on non-executable lines."""
    return AgentError(
        code="ERR_BREAKPOINT_INVALID_LINE",
        message=f"No executable code at {class_pattern}:{line}",
        context={"class_pattern": class_pattern, "line": line},
        remediation=(
            "Use a line that has code (for example from 'debug stack'). Code in a lambda, an inner "
            "class or a coroutine can be in a class of its own: use the pattern '<class>*'."
        ),
    )


def invalid_condition_error(condition: str | None = None, reason: str = "") -> AgentError:
    """Create error for malformed breakpoint conditions."""
    return AgentError(
        code="ERR_INVALID_CONDITION",
        message="Invalid breakpoint condition syntax",
        context={"condition": condition, "reason": reason},
        remediation=(
            "Use a valid expression with value paths, literals, boolean operators (!, &&, ||), "
            "comparisons (==, !=, >, >=, <, <=), and parentheses."
        ),
    )


def adb_forward_failed_error(pid: int, reason: str) -> AgentError:
    """Create error for ADB port forwarding failure."""
    return AgentError(
        code="ERR_ADB_FORWARD_FAILED",
        message=f"ADB forward failed for pid {pid}: {reason}",
        context={"pid": pid, "reason": reason},
        remediation="Check that the process is still running and JDWP is available.",
    )


def already_attached_error(session_id: str) -> AgentError:
    """Create error for duplicate debug attach."""
    return AgentError(
        code="ERR_ALREADY_ATTACHED",
        message=f"Already attached to a debug session for {session_id}",
        context={"session_id": session_id},
        remediation="Detach first with 'debug detach --session <id>'.",
    )


def vm_disconnected_error(reason: str) -> AgentError:
    """Create error for VM disconnection."""
    return AgentError(
        code="ERR_VM_DISCONNECTED",
        message=f"VM disconnected: {reason}",
        context={"reason": reason},
        remediation=(
            "The app process ended or the device went away. 'reliability exit-info <package>' "
            "shows why the process ended. Relaunch the app and attach again."
        ),
    )


def debug_not_attached_error(session_id: str) -> AgentError:
    """Create error for debug commands without an active debug session."""
    return AgentError(
        code="ERR_DEBUG_NOT_ATTACHED",
        message=f"No active debug session for {session_id}",
        context={"session_id": session_id},
        remediation="Attach first with 'debug attach --session <id> --package <pkg>'.",
    )


def task_step_failed_error(kind: str, operation: str, reason: str) -> AgentError:
    """Create error for a task step that failed in a way no handler expected."""
    return AgentError(
        code="ERR_TASK_STEP_FAILED",
        message=f"Unexpected error in {kind} {operation}: {reason}",
        context={"kind": kind, "operation": operation, "reason": reason},
        remediation=(
            "Check 'device list' and take a new snapshot: the step may have run in part. "
            "The daemon log has the details."
        ),
    )


def skill_source_not_found_error() -> AgentError:
    """Create error for a missing bundled Agent Skill payload."""
    return AgentError(
        code="ERR_SKILL_SOURCE_NOT_FOUND",
        message="Bundled Agent Skill files were not found",
        context={},
        remediation=(
            "Reinstall the package with 'uv tool install --force android-emu-agent' "
            "or 'pipx reinstall android-emu-agent', or run this command from a source checkout."
        ),
    )


def skill_target_exists_error(path: str) -> AgentError:
    """Create error for an existing skill directory the CLI did not install."""
    return AgentError(
        code="ERR_SKILL_TARGET_EXISTS",
        message=f"Skill directory already exists and was not installed by this CLI: {path}",
        context={"path": path},
        remediation="Re-run with --force to replace it, or remove the directory manually.",
    )


def skill_symlink_unsupported_error() -> AgentError:
    """Create error for symlink installs from a packaged (non-checkout) skill source."""
    return AgentError(
        code="ERR_SKILL_SYMLINK_UNSUPPORTED",
        message="Symlink mode requires a source checkout of android-emu-agent",
        context={},
        remediation=(
            "Omit --symlink to copy the bundled skill, or run "
            "'uv run android-emu-agent skills install --symlink' from a source checkout."
        ),
    )
