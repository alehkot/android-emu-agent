"""Device manager - ADB connections, root checks, determinism controls."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import structlog

from android_emu_agent.actions.selector import SUPPORTED_SELECTOR_KEYS, SUPPORTED_SELECTOR_SYNTAX
from android_emu_agent.device.dumpsys import parse_activity_component
from android_emu_agent.device.io import (
    run_device_io,
    shutdown_all_device_io,
    shutdown_device_io,
)
from android_emu_agent.device.su import AOSP_SU_REJECTION, aosp_su_command
from android_emu_agent.errors import (
    AgentError,
    adb_command_error,
    adb_not_found_error,
    avd_not_found_error,
    console_auth_error,
    console_connect_error,
    emulator_command_error,
    emulator_launch_failed_error,
    file_not_found_error,
    package_not_found_error,
    sdk_tool_not_found_error,
    snapshot_failed_error,
    timeout_error,
)
from android_emu_agent.validation import (
    get_console_port,
    validate_emulator_port,
    validate_snapshot_name,
)


class Orientation(Enum):
    """Screen orientation values."""

    PORTRAIT = 0
    LANDSCAPE = 1
    REVERSE_PORTRAIT = 2
    REVERSE_LANDSCAPE = 3
    AUTO = -1  # Special: re-enable auto-rotate


if TYPE_CHECKING:
    import uiautomator2 as u2
    from adbutils import AdbDevice

logger = structlog.get_logger()

ConnectionT = TypeVar("ConnectionT")

EMULATOR_RESTART_TIMEOUT_S = 120.0
EMULATOR_BOOT_POLL_INTERVAL_S = 1.0
EMULATOR_START_TIMEOUT_S = 180.0
EMULATOR_STOP_TIMEOUT_S = 30.0
EMULATOR_PROCESS_STOP_TIMEOUT_S = 5.0
EMULATOR_CONSOLE_MAX_RESPONSE_BYTES = 64 * 1024
EMULATOR_CONSOLE_AUTH_TOKEN_PATH = Path.home() / ".emulator_console_auth_token"
EMULATOR_CONSOLE_AUTH_TOKEN_MAX_LENGTH = 1024

# adbutils defaults `shell(timeout=...)` to 600s, which is unbounded for our purposes.
# Discovery probes run against devices that may be wedged or prompting for root, so
# they get explicit short budgets that let the worker thread unblock itself.
DEVICE_PROP_TIMEOUT_S = 10.0
DEVICE_ROOT_CHECK_TIMEOUT_S = 5.0

# Host-side processes need a ceiling too: a wedged adb server or SDK tool otherwise pins
# a worker thread forever. Budgets are generous enough for the slowest legitimate run.
ADB_COMMAND_TIMEOUT_S = 300.0
SDK_TOOL_TIMEOUT_S = 60.0


@dataclass
class DeviceInfo:
    """Device information."""

    serial: str
    model: str
    sdk_version: int
    is_rooted: bool
    is_emulator: bool


@dataclass(frozen=True)
class IntentResolution:
    """Intent resolution output."""

    output: str
    component: str | None


class DeviceManager:
    """Manages ADB device connections and state."""

    def __init__(self) -> None:
        self._devices: dict[str, DeviceInfo] = {}
        self._adb_devices: dict[str, AdbDevice] = {}
        self._u2_devices: dict[str, u2.Device] = {}
        self._lock = asyncio.Lock()
        self._connect_locks: dict[str, asyncio.Lock] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Begin device discovery without waiting for it: one frozen device takes seconds."""
        logger.info("device_manager_starting")
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        logger.info("device_manager_started")

    async def stop(self) -> None:
        """Stop device manager and cleanup connections."""
        logger.info("device_manager_stopping")
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
        self._adb_devices.clear()
        self._u2_devices.clear()
        self._devices.clear()
        shutdown_all_device_io()
        logger.info("device_manager_stopped")

    async def list_devices(self) -> list[dict[str, str]]:
        """List all connected devices."""
        await self._discover_devices()
        return [
            {
                "serial": info.serial,
                "model": info.model,
                "sdk_version": str(info.sdk_version),
                "is_rooted": str(info.is_rooted),
                "is_emulator": str(info.is_emulator),
            }
            for info in self._devices.values()
        ]

    async def get_device(self, serial: str) -> DeviceInfo | None:
        """Get device info by serial."""
        return self._devices.get(serial)

    async def refresh(self, serial: str | None = None) -> DeviceInfo | None:
        """Look for devices again, or only for the given one, and return it if attached."""
        return await self._discover_devices(only_serial=serial)

    async def get_adb_device(self, serial: str) -> AdbDevice | None:
        """Get or create an adbutils device connection."""

        def _connect() -> AdbDevice:
            from adbutils import adb

            return adb.device(serial)

        return await self._get_connection(serial, self._adb_devices, _connect)

    async def get_u2_device(self, serial: str) -> u2.Device | None:
        """Get or create a uiautomator2 device connection."""

        def _connect() -> u2.Device:
            import uiautomator2 as u2

            return u2.connect(serial)

        return await self._get_connection(serial, self._u2_devices, _connect)

    async def _get_connection(
        self,
        serial: str,
        cache: dict[str, ConnectionT],
        connect: Callable[[], ConnectionT],
    ) -> ConnectionT | None:
        """Return a cached device connection, discovering and connecting only on a miss."""
        async with self._lock:
            if serial in self._devices:
                cached = cache.get(serial)
                if cached is not None:
                    return cached

        # Either the serial is unknown or it has no connection yet. Discovery is the only
        # way to learn about a newly attached device, so it runs on a miss -- but never on
        # the hot path, where a stale entry is corrected by the discovery and health
        # heartbeats instead.
        await self._discover_devices(only_serial=serial)

        # Serialize setup per serial so concurrent misses do not each open a connection.
        async with self._connect_locks.setdefault(serial, asyncio.Lock()):
            async with self._lock:
                if serial not in self._devices:
                    return None
                cached = cache.get(serial)
                if cached is not None:
                    return cached

            # Connect off the state lock: u2.connect performs an ATX handshake.
            connection = await run_device_io(serial, connect)

            async with self._lock:
                if serial not in self._devices:
                    # Device dropped out while we were connecting.
                    return None
                return cache.setdefault(serial, connection)

    async def describe_device(self, serial: str) -> dict[str, Any]:
        """Return device info suitable for snapshot metadata."""
        info = self._devices.get(serial)
        if info is None:
            return {"serial": serial}
        return {
            "serial": info.serial,
            "sdk": info.sdk_version,
            "model": info.model,
            "is_rooted": info.is_rooted,
            "is_emulator": info.is_emulator,
        }

    def capability_report(
        self,
        *,
        serial: str,
        info: DeviceInfo | None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Return agent-facing capabilities for a target device/session."""
        device_info = {
            "serial": serial,
            "session_id": session_id,
            "model": info.model if info else None,
            "sdk_version": info.sdk_version if info else None,
            "is_rooted": info.is_rooted if info else False,
            "is_emulator": info.is_emulator if info else False,
        }
        return {
            "status": "done",
            "target": device_info,
            "selectors": {
                "target_syntax": SUPPORTED_SELECTOR_SYNTAX,
                "selector_keys": SUPPORTED_SELECTOR_KEYS,
                "ref_healing": True,
                "coordinates": True,
            },
            "automation": {
                "uiautomator2": True,
                "adb": True,
                "observe_act_verify": True,
                "task_harness": True,
                "expectations": True,
                "trace_archives": True,
                "visual_grounding": True,
                "system_surfaces": True,
                "debugger_fusion": True,
                "performance_profile": True,
                "native_performance_artifacts": True,
            },
            "device_features": {
                "root_required_available": bool(info and info.is_rooted),
                "emulator_controls_available": bool(info and info.is_emulator),
                "debugger_bridge": True,
                "runtime_permissions": True,
            },
        }

    @staticmethod
    def _run_checked(device: AdbDevice, command: str) -> None:
        """Run a device command and raise if the device refuses it."""
        result = device.shell2(command)
        if result.returncode != 0:
            reason = result.output.strip() or f"Exit status {result.returncode}"
            raise adb_command_error(command, reason)

    async def set_animations(self, serial: str, enabled: bool) -> None:
        """Enable or disable system animations."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        scale = "1" if enabled else "0"

        def _apply() -> None:
            self._run_checked(device, f"settings put global window_animation_scale {scale}")
            self._run_checked(device, f"settings put global transition_animation_scale {scale}")
            self._run_checked(device, f"settings put global animator_duration_scale {scale}")

        await run_device_io(device, _apply)

    async def set_stay_awake(self, serial: str, enabled: bool) -> None:
        """Keep device awake while plugged in."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        value = "3" if enabled else "0"

        def _apply() -> None:
            self._run_checked(device, f"settings put global stay_on_while_plugged_in {value}")

        await run_device_io(device, _apply)

    async def app_reset(self, serial: str, package: str) -> None:
        """Clear app data for a package."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _apply() -> None:
            self._run_checked(device, f"pm clear {shlex.quote(package)}")

        await run_device_io(device, _apply)

    async def app_install(
        self,
        serial: str,
        apk_path: str,
        *,
        replace: bool = True,
        grant_permissions: bool = False,
        allow_downgrade: bool = False,
    ) -> str:
        """Install an APK on a connected device."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        local_apk = Path(apk_path).expanduser()
        if not local_apk.exists() or not local_apk.is_file():
            raise file_not_found_error(str(local_apk))

        args = ["install"]
        if replace:
            args.append("-r")
        if grant_permissions:
            args.append("-g")
        if allow_downgrade:
            args.append("-d")
        args.append(str(local_apk))

        result = await self._run_adb(serial, args)
        output = (result.stdout or result.stderr or "").strip()
        return output or "Success"

    async def app_uninstall(self, serial: str, package: str, *, keep_data: bool = False) -> str:
        """Uninstall a package from a connected device."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        args = ["uninstall"]
        if keep_data:
            args.append("-k")
        args.append(package)

        try:
            result = await self._run_adb(serial, args)
        except AgentError as exc:
            reason = str(exc.context.get("reason", "")).lower()
            if exc.code == "ERR_ADB_COMMAND" and "unknown package" in reason:
                raise package_not_found_error(package) from exc
            raise

        output = (result.stdout or result.stderr or "").strip()
        return output or "Success"

    async def set_rotation(self, serial: str, orientation: Orientation) -> None:
        """Set screen rotation.

        Args:
            serial: Device serial
            orientation: Target orientation (or AUTO to enable auto-rotate)
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _apply() -> None:
            if orientation == Orientation.AUTO:
                # Enable auto-rotate
                self._run_checked(device, "settings put system accelerometer_rotation 1")
            else:
                # Disable auto-rotate and set fixed orientation
                self._run_checked(device, "settings put system accelerometer_rotation 0")
                self._run_checked(device, f"settings put system user_rotation {orientation.value}")

        await run_device_io(device, _apply)

    async def set_wifi(self, serial: str, enabled: bool) -> None:
        """Enable or disable WiFi.

        Args:
            serial: Device serial
            enabled: True to enable, False to disable
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        state = "enable" if enabled else "disable"

        def _apply() -> None:
            self._run_checked(device, f"svc wifi {state}")

        await run_device_io(device, _apply)

    async def set_mobile(self, serial: str, enabled: bool) -> None:
        """Enable or disable mobile data.

        Args:
            serial: Device serial
            enabled: True to enable, False to disable
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        state = "enable" if enabled else "disable"

        def _apply() -> None:
            self._run_checked(device, f"svc data {state}")

        await run_device_io(device, _apply)

    async def set_doze(self, serial: str, enabled: bool) -> None:
        """Force device into or out of doze mode.

        Args:
            serial: Device serial
            enabled: True to force doze, False to exit doze
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _apply() -> None:
            command = "dumpsys deviceidle force-idle" if enabled else "dumpsys deviceidle unforce"
            output = str(device.shell(command)).strip()
            # dumpsys discards the service's shell-command result code. Inspect its
            # rejection diagnostic rather than reporting a failed idle precondition as done.
            if re.search(r"^Unable to go (?:deep |light )?idle;", output, re.MULTILINE):
                raise AgentError(
                    code="ERR_DOZE_CHANGE_FAILED",
                    message=f"Device rejected doze change: {output}",
                    context={"serial": serial, "command": command, "output": output},
                    remediation=(
                        "Check whether this device supports and enables the requested idle mode; "
                        "do not treat this run as a successful doze test."
                    ),
                )

        await run_device_io(device, _apply)

    async def app_launch(
        self,
        serial: str,
        package: str,
        activity: str | None = None,
        *,
        wait_for_debugger: bool = False,
    ) -> str:
        """Launch an app.

        Args:
            serial: Device serial
            package: Package name
            activity: Activity name (optional, will resolve launcher if not provided)

        Returns:
            Activity that was launched
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _launch() -> str:
            target_activity = activity
            if not target_activity:
                # An app can have several launcher activities, for example one from LeakCanary.
                # Take the first, as Android does. resolve-activity answers with a chooser then.
                launchers = str(
                    device.shell(
                        "cmd package query-activities --brief -a android.intent.action.MAIN "
                        f"-c android.intent.category.LAUNCHER {shlex.quote(package)}"
                    )
                )
                match = re.search(rf"^\s*{re.escape(package)}/(\S+)", launchers, re.MULTILINE)
                if match is None:
                    raise RuntimeError(f"Could not resolve launcher activity for {package}")
                target_activity = match[1]

            # Only bare names need package-relative shorthand. A leading dot on
            # a fully qualified class would make Android prepend the app package incorrectly.
            if "." not in target_activity and "/" not in target_activity:
                target_activity = f".{target_activity}"

            component = f"{package}/{target_activity}"
            command_parts = ["am", "start"]
            if wait_for_debugger:
                command_parts.append("-D")
            command_parts.extend(["-n", component])
            self._start_activity(device, command_parts)
            return target_activity

        return await run_device_io(device, _launch)

    async def app_force_stop(self, serial: str, package: str) -> None:
        """Force stop an app.

        Args:
            serial: Device serial
            package: Package name
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _stop() -> None:
            device.shell(f"am force-stop {shlex.quote(package)}")

        await run_device_io(device, _stop)

    async def app_deeplink(self, serial: str, uri: str, *, wait_for_debugger: bool = False) -> None:
        """Open a deeplink URI.

        Args:
            serial: Device serial
            uri: URI to open (e.g., 'myapp://path' or 'https://example.com')
        """
        await self.app_start_intent(
            serial,
            action="android.intent.action.VIEW",
            data_uri=uri,
            wait_for_debugger=wait_for_debugger,
        )

    async def app_start_intent(
        self,
        serial: str,
        *,
        action: str | None = None,
        data_uri: str | None = None,
        component: str | None = None,
        package: str | None = None,
        wait_for_debugger: bool = False,
    ) -> None:
        """Start an intent via ActivityManager."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _start() -> None:
            command_parts = ["am", "start"]
            if wait_for_debugger:
                command_parts.append("-D")
            if action:
                command_parts.extend(["-a", action])
            if data_uri:
                command_parts.extend(["-d", data_uri])
            if component:
                command_parts.extend(["-n", component])
            if package:
                command_parts.append(package)

            self._start_activity(device, command_parts)

        await run_device_io(device, _start)

    @staticmethod
    def _start_activity(device: AdbDevice, command_parts: list[str]) -> None:
        """Check both shell status and older Android's zero-status launch errors."""
        command = " ".join(shlex.quote(part) for part in command_parts)
        result = device.shell2(command)
        output = result.output.strip()
        # Older ActivityManager implementations print rejection diagnostics but
        # return zero. Match diagnostic lines, not words in an echoed URI/intent.
        rejected = any(
            re.match(r"^(?:Error:|Error type \d+\b)", line.strip()) for line in output.splitlines()
        )
        if result.returncode != 0 or rejected:
            reason = output or f"Exit status {result.returncode}"
            raise AgentError(
                code="ERR_LAUNCH_FAILED",
                message=f"Android rejected the activity start: {reason}",
                context={"command": command, "exit_code": result.returncode, "output": output},
                remediation=(
                    "Verify the activity or intent handler is installed, enabled, and accessible "
                    "with the required permissions"
                ),
            )

    async def app_current(self, serial: str) -> dict[str, str | None]:
        """Get the current foreground app/activity."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _current() -> dict[str, str | None]:
            activity_dump = str(
                device.shell(
                    "dumpsys activity activities | grep -E "
                    "'topResumedActivity|mResumedActivity|mFocusedActivity|mFocusedApp'"
                )
            )
            window_dump = ""
            if not activity_dump.strip():
                window_dump = str(
                    device.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
                )
            dump = activity_dump if activity_dump.strip() else window_dump
            raw = next(
                (
                    line.strip()
                    for line in dump.splitlines()
                    if parse_activity_component(line) is not None
                ),
                "",
            )
            if not raw:
                logger.warning(
                    "current_activity_empty",
                    hint="dumpsys returned no recognized resumed or focused activity field",
                )

            package: str | None = None
            activity: str | None = None
            component: str | None = None
            parsed = parse_activity_component(raw)
            if parsed is not None:
                package, activity, component = parsed

            return {
                "package": package,
                "activity": activity,
                "component": component,
                "line": raw or None,
            }

        return await run_device_io(device, _current)

    async def app_task_stack(self, serial: str) -> str:
        """Return current task stack dump."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _stack() -> str:
            return str(device.shell("dumpsys activity activities"))

        return await run_device_io(device, _stack)

    async def app_resolve_intent(
        self,
        serial: str,
        *,
        action: str | None = None,
        data_uri: str | None = None,
        component: str | None = None,
        package: str | None = None,
    ) -> IntentResolution:
        """Resolve an intent without launching it."""
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        def _resolve() -> IntentResolution:
            command_parts = ["cmd", "package", "resolve-activity", "--brief"]
            if action:
                command_parts.extend(["-a", action])
            if data_uri:
                command_parts.extend(["-d", data_uri])
            if component:
                command_parts.extend(["-n", component])
            if package:
                command_parts.append(package)

            command = " ".join(shlex.quote(part) for part in command_parts)
            output = str(device.shell(command)).strip()
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            resolved_component: str | None = None
            if lines:
                candidate = lines[-1]
                if "/" in candidate and "No activity found" not in candidate:
                    resolved_component = candidate

            return IntentResolution(output=output, component=resolved_component)

        return await run_device_io(device, _resolve)

    async def list_packages(self, serial: str, scope: str = "all") -> list[str]:
        """List installed packages.

        Args:
            serial: Device serial
            scope: all|system|third-party
        """
        device = await self.get_adb_device(serial)
        if not device:
            raise RuntimeError(f"Device not found: {serial}")

        scope_key = scope.lower()
        if scope_key not in {"all", "system", "third-party"}:
            raise ValueError(f"Invalid package scope: {scope}")

        def _list() -> str:
            args = ["pm", "list", "packages"]
            if scope_key == "system":
                args.append("-s")
            elif scope_key == "third-party":
                args.append("-3")
            return str(device.shell(" ".join(args)))

        output = await run_device_io(device, _list)
        packages: list[str] = []
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("package:"):
                packages.append(line.removeprefix("package:"))
        return packages

    async def emulator_list_avds(self) -> list[str]:
        """List Android Virtual Devices discoverable by the emulator CLI."""
        emulator_path = self._resolve_sdk_tool("emulator")
        result = await self._run_host_command([str(emulator_path), "-list-avds"], tool="emulator")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    async def _run_host_command(
        self, args: list[str], *, tool: str, timeout_s: float = SDK_TOOL_TIMEOUT_S
    ) -> subprocess.CompletedProcess[str]:
        def _run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                args,
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )

        try:
            return await asyncio.to_thread(_run)
        except FileNotFoundError as exc:
            raise sdk_tool_not_found_error(tool) from exc
        except subprocess.TimeoutExpired as exc:
            raise timeout_error(" ".join(args), timeout_s * 1000, {"tool": tool}) from exc
        except subprocess.CalledProcessError as exc:
            reason = (exc.stderr or exc.stdout or str(exc)).strip()
            raise emulator_command_error(" ".join(args), reason) from exc

    def _resolve_sdk_tool(self, tool: str) -> Path:
        resolved = shutil.which(tool)
        if resolved:
            return Path(resolved)

        for candidate in self._sdk_tool_candidates(tool):
            if candidate.exists() and candidate.is_file():
                return candidate

        raise sdk_tool_not_found_error(tool)

    def _sdk_tool_candidates(self, tool: str) -> list[Path]:
        candidates: list[Path] = []
        for root in self._sdk_roots():
            if tool == "emulator":
                candidates.append(root / "emulator" / tool)
                continue

            if tool == "avdmanager":
                candidates.extend(
                    [
                        root / "cmdline-tools" / "latest" / "bin" / tool,
                        root / "cmdline-tools" / "bin" / tool,
                        root / "tools" / "bin" / tool,
                    ]
                )
                cmdline_root = root / "cmdline-tools"
                if cmdline_root.exists():
                    candidates.extend(
                        path / "bin" / tool
                        for path in sorted(cmdline_root.iterdir())
                        if path.is_dir()
                    )

        return candidates

    def _sdk_roots(self) -> list[Path]:
        roots: list[Path] = []
        seen: set[Path] = set()

        def _add(path: Path | None) -> None:
            if path is None:
                return
            expanded = path.expanduser()
            if expanded in seen:
                return
            seen.add(expanded)
            roots.append(expanded)

        for env_name in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
            sdk_root = Path(os.environ[env_name]).expanduser() if env_name in os.environ else None
            _add(sdk_root)

        _add(Path.home() / "Library" / "Android" / "sdk")
        _add(Path.home() / "Android" / "Sdk")
        _add(Path.home() / "AppData" / "Local" / "Android" / "Sdk")
        return roots

    async def _run_adb(
        self,
        serial: str,
        args: list[str],
        *,
        timeout_s: float = ADB_COMMAND_TIMEOUT_S,
    ) -> subprocess.CompletedProcess[str]:
        def _run() -> subprocess.CompletedProcess[str]:
            adb_path = shutil.which("adb")
            if not adb_path:
                raise adb_not_found_error()
            return subprocess.run(
                [adb_path, "-s", serial, *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )

        try:
            return await asyncio.to_thread(_run)
        except AgentError:
            raise
        except FileNotFoundError as exc:
            raise adb_not_found_error() from exc
        except subprocess.TimeoutExpired as exc:
            raise timeout_error(
                f"adb {' '.join(args)}", timeout_s * 1000, {"serial": serial}
            ) from exc
        except subprocess.CalledProcessError as exc:
            reason = (exc.stderr or exc.stdout or str(exc)).strip()
            raise adb_command_error(" ".join(args), reason) from exc

    async def _list_adb_devices(self) -> list[AdbDevice]:
        """List ADB devices without probing their metadata."""
        from adbutils import AdbError, adb

        def _list() -> list[AdbDevice]:
            try:
                return list(adb.device_list())
            except (AdbError, subprocess.SubprocessError) as exc:
                if shutil.which("adb") is None:
                    raise adb_not_found_error() from exc
                raise adb_command_error("devices", str(exc)) from exc

        return await asyncio.to_thread(_list)

    async def _discover_devices(self, *, only_serial: str | None = None) -> DeviceInfo | None:
        """Discover ADB devices, or register and return only the requested serial."""
        devices = await self._list_adb_devices()
        discovered: dict[str, AdbDevice] = {}
        for dev in devices:
            serial = dev.serial
            if only_serial is not None and serial != only_serial:
                continue
            if not serial:
                logger.warning("device_missing_serial")
                continue
            discovered[serial] = dev

        async with self._lock:
            unknown = [serial for serial in discovered if serial not in self._devices]
            for serial in discovered.keys() & self._devices.keys():
                self._adb_devices[serial] = discovered[serial]
            # A targeted refresh is not a global cache reconciliation.
            if only_serial is None:
                for serial in self._devices.keys() - discovered.keys():
                    self._devices.pop(serial, None)
                    self._adb_devices.pop(serial, None)
                    self._u2_devices.pop(serial, None)
                    logger.info("device_disconnected", serial=serial)

        async def _register(serial: str) -> None:
            info = await self._build_device_info(discovered[serial])
            async with self._lock:
                self._devices[serial] = info
                self._adb_devices[serial] = discovered[serial]
            logger.info("device_discovered", serial=serial, model=info.model)

        # Probing a new device shells out to it for props and root detection. Those calls
        # can stall on a wedged device or one that prompts for root, so they must not run
        # under the state lock: every endpoint reaches this method, and holding the lock
        # across a probe stalls requests for every other device too. Probe concurrently, and
        # register each device when its own probe ends, so a slow one cannot delay its peers.
        results = await asyncio.gather(*map(_register, unknown), return_exceptions=True)
        for serial, result in zip(unknown, results, strict=True):
            if isinstance(result, BaseException):
                # Left unregistered; the next pass tries again.
                logger.warning("device_probe_failed", serial=serial, error=repr(result))

        async with self._lock:
            return self._devices.get(only_serial) if only_serial in discovered else None

    async def _build_device_info(self, device: AdbDevice) -> DeviceInfo:
        """Build DeviceInfo from adb device."""

        def _props() -> dict[str, str]:
            # Read props directly rather than via `device.prop`, which has no way to pass
            # a timeout and would inherit adbutils' 600s default.
            def _getprop(name: str) -> str:
                return str(device.shell(["getprop", name], timeout=DEVICE_PROP_TIMEOUT_S)).strip()

            return {
                "model": _getprop("ro.product.model") or "unknown",
                "sdk": _getprop("ro.build.version.sdk") or "0",
                "is_emulator": _getprop("ro.kernel.qemu") or "0",
            }

        # adbutils applies its timeout only once the device has accepted the command, which a
        # frozen one never does, so the await needs its own limit.
        props = await run_device_io(device, _props, io_timeout=DEVICE_PROP_TIMEOUT_S)

        serial = device.serial
        if not serial:
            raise RuntimeError("Device serial missing")
        model = props["model"]
        sdk_version = int(props["sdk"]) if props["sdk"].isdigit() else 0
        is_emulator = serial.startswith("emulator-") or props["is_emulator"] == "1"
        is_rooted = await self._check_root(device)

        return DeviceInfo(
            serial=serial,
            model=model,
            sdk_version=sdk_version,
            is_rooted=is_rooted,
            is_emulator=is_emulator,
        )

    async def _check_root(self, device: AdbDevice) -> bool:
        """Best-effort root detection."""

        def _run() -> str:
            try:
                output = str(device.shell("su -c id", timeout=DEVICE_ROOT_CHECK_TIMEOUT_S))
                if AOSP_SU_REJECTION in output:
                    output = str(
                        device.shell(aosp_su_command("id"), timeout=DEVICE_ROOT_CHECK_TIMEOUT_S)
                    )
                return output
            except Exception:
                # Devices that prompt for root (or are wedged) hang here without a timeout.
                return ""

        output = await run_device_io(device, _run)
        return "uid=0" in output

    async def _heartbeat_loop(self) -> None:
        """Periodic heartbeat to check device connectivity."""
        while True:
            await self._discover_in_background()
            await asyncio.sleep(30)

    async def _discover_in_background(self) -> None:
        """Discover devices where no caller could report a failure, such as a missing adb."""
        try:
            await self._discover_devices()
        except AgentError as exc:
            logger.warning("device_discovery_failed", error=exc.message)
        except Exception:
            logger.exception("device_discovery_failed")

    async def evict_device(self, serial: str) -> None:
        """Remove cached connections for a device, forcing reconnect on next use.

        Args:
            serial: Device serial to evict
        """
        async with self._lock:
            evicted_adb = self._adb_devices.pop(serial, None) is not None
            evicted_u2 = self._u2_devices.pop(serial, None) is not None

            if evicted_adb or evicted_u2:
                logger.info("device_evicted", serial=serial, adb=evicted_adb, u2=evicted_u2)
        # Drop the device's I/O pool too: queued work is cancelled and any thread still
        # wedged inside a driver call is no longer holding a slot we track.
        shutdown_device_io(serial)

    async def emulator_start(
        self,
        avd_name: str,
        *,
        snapshot: str | None = None,
        wipe_data: bool = False,
        cold_boot: bool = False,
        no_snapshot_save: bool = False,
        read_only: bool = False,
        no_window: bool = False,
        port: int | None = None,
        wait_boot: bool = True,
    ) -> dict[str, Any]:
        """Start an emulator instance from an AVD definition."""
        if snapshot is not None:
            validate_snapshot_name(snapshot)
        if port is not None:
            validate_emulator_port(port)

        available_avds = await self.emulator_list_avds()
        if avd_name not in available_avds:
            raise avd_not_found_error(avd_name)

        emulator_path = self._resolve_sdk_tool("emulator")
        existing_serials = await self._list_running_emulator_serials()
        if port is not None and f"emulator-{port}" in existing_serials:
            raise emulator_launch_failed_error(
                avd_name,
                f"console port {port} is already used by emulator-{port}; choose a free port "
                "or omit --port for automatic selection",
            )

        args = [str(emulator_path), "-avd", avd_name]
        if port is not None:
            args.extend(["-port", str(port)])
        if snapshot:
            args.extend(["-snapshot", snapshot])
        if wipe_data:
            args.append("-wipe-data")
        if cold_boot:
            args.append("-no-snapshot-load")
        if no_snapshot_save:
            args.append("-no-snapshot-save")
        if read_only:
            args.append("-read-only")
        if no_window:
            args.append("-no-window")

        process = await self._spawn_emulator_process(args, avd_name)
        serial = f"emulator-{port}" if port is not None else None

        try:
            if wait_boot:
                serial = await self._wait_for_new_emulator_serial(
                    avd_name,
                    existing_serials,
                    expected_serial=serial,
                    process=process,
                )
                await self._wait_for_emulator_ready(serial, timeout_s=EMULATOR_START_TIMEOUT_S)
        except BaseException:
            await self._terminate_emulator_process(process, avd_name)
            raise

        logger.info(
            "emulator_started",
            avd_name=avd_name,
            serial=serial,
            pid=process.pid,
            wait_boot=wait_boot,
        )
        return {
            "avd_name": avd_name,
            "serial": serial,
            "pid": process.pid,
            "wait_boot": wait_boot,
        }

    async def emulator_stop(self, serial: str) -> None:
        """Stop a running emulator instance via adb emu kill."""
        get_console_port(serial)
        await self.evict_device(serial)
        await self._run_adb(serial, ["emu", "kill"])
        await self._wait_for_emulator_disconnect(serial)
        logger.info("emulator_stopped", serial=serial)

    async def emulator_snapshot_save(self, serial: str, name: str) -> None:
        """Save emulator snapshot.

        Args:
            serial: Emulator serial (e.g., 'emulator-5554')
            name: Snapshot name
        """
        validate_snapshot_name(name)
        port = get_console_port(serial)
        await self._send_console_command(port, f"avd snapshot save {name}")
        logger.info("snapshot_saved", serial=serial, name=name)

    async def emulator_snapshot_restore(
        self, serial: str, name: str, *, restart: bool = True
    ) -> None:
        """Restore emulator snapshot.

        Args:
            serial: Emulator serial (e.g., 'emulator-5554')
            name: Snapshot name
        """
        validate_snapshot_name(name)
        port = get_console_port(serial)
        await self.evict_device(serial)

        if restart:
            await self._send_console_command(port, "avd stop")

        try:
            await self._send_console_command(port, f"avd snapshot load {name}")
        finally:
            # Without this, a wrong snapshot name leaves the emulator frozen.
            if restart:
                await self._send_console_command(port, "avd start")

        if restart:
            await self._wait_for_emulator_ready(serial)
        else:
            await self.refresh()

        logger.info("snapshot_restored", serial=serial, name=name, restart=restart)

    async def _spawn_emulator_process(
        self, args: list[str], avd_name: str
    ) -> subprocess.Popen[bytes]:
        def _spawn() -> subprocess.Popen[bytes]:
            return subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        try:
            return await asyncio.to_thread(_spawn)
        except FileNotFoundError as exc:
            raise sdk_tool_not_found_error("emulator") from exc
        except OSError as exc:
            raise emulator_launch_failed_error(avd_name, str(exc)) from exc

    async def _terminate_emulator_process(
        self,
        process: subprocess.Popen[bytes],
        avd_name: str,
    ) -> None:
        """Best-effort cleanup for an emulator process whose startup did not complete."""
        if process.poll() is not None:
            return

        try:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, EMULATOR_PROCESS_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                if process.poll() is None:
                    process.kill()
                    await asyncio.to_thread(process.wait, EMULATOR_PROCESS_STOP_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "emulator_process_cleanup_failed",
                avd_name=avd_name,
                pid=process.pid,
                reason=str(exc),
            )

    async def _list_running_emulator_serials(self) -> set[str]:
        await self.refresh()
        return {serial for serial, info in self._devices.items() if info.is_emulator}

    async def _wait_for_new_emulator_serial(
        self,
        avd_name: str,
        existing_serials: set[str],
        *,
        expected_serial: str | None,
        process: subprocess.Popen[bytes],
        timeout_s: float = EMULATOR_START_TIMEOUT_S,
    ) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        operation = f"emulator startup for AVD {avd_name}"
        timeout_ms = timeout_s * 1000
        last_context: dict[str, Any] = {
            "avd_name": avd_name,
            "expected_serial": expected_serial,
            "running_emulators": sorted(existing_serials),
        }

        while True:
            current_serials = await self._list_running_emulator_serials()
            last_context["running_emulators"] = sorted(current_serials)

            if expected_serial:
                if expected_serial in current_serials:
                    return expected_serial
            else:
                new_serials = sorted(current_serials - existing_serials)
                if new_serials:
                    return new_serials[0]

            if process.poll() is not None:
                raise emulator_launch_failed_error(
                    avd_name,
                    f"emulator process exited with code {process.returncode}",
                )

            if loop.time() >= deadline:
                raise timeout_error(operation, timeout_ms, last_context)

            await asyncio.sleep(EMULATOR_BOOT_POLL_INTERVAL_S)

    async def _wait_for_emulator_disconnect(
        self, serial: str, *, timeout_s: float = EMULATOR_STOP_TIMEOUT_S
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        operation = f"emulator shutdown for {serial}"
        timeout_ms = timeout_s * 1000
        last_context: dict[str, Any] = {"serial": serial}

        confirmation = asyncio.timeout_at(deadline)
        try:
            async with confirmation:
                while True:
                    # ADB's device list is enough to confirm this serial is gone.
                    # Do not run metadata probes or reconcile unrelated device caches.
                    devices = await self._list_adb_devices()
                    running = {dev.serial for dev in devices if dev.serial}
                    if serial not in running:
                        async with self._lock:
                            if self._devices.pop(serial, None) is not None:
                                logger.info("device_disconnected", serial=serial)
                            self._adb_devices.pop(serial, None)
                            self._u2_devices.pop(serial, None)
                        return

                    last_context["running_emulators"] = sorted(
                        candidate for candidate in running if candidate.startswith("emulator-")
                    )
                    await asyncio.sleep(EMULATOR_BOOT_POLL_INTERVAL_S)
        except TimeoutError as exc:
            if not confirmation.expired():
                raise
            raise timeout_error(operation, timeout_ms, last_context) from exc

    async def _wait_for_emulator_ready(
        self, serial: str, *, timeout_s: float = EMULATOR_RESTART_TIMEOUT_S
    ) -> None:
        """Wait for an emulator instance to be ready for adb/UI automation."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        operation = f"emulator boot readiness for {serial}"
        timeout_ms = timeout_s * 1000

        last_context: dict[str, Any] = {"serial": serial, "stage": "wait-for-device"}
        readiness = asyncio.timeout_at(deadline)

        def adb_budget() -> float:
            # The async deadline owns the result; the subprocess also needs a
            # short grace period because cancellation cannot stop its worker thread.
            return max(deadline - loop.time(), 0.0) + 5.0

        try:
            async with readiness:
                await self._run_adb(serial, ["wait-for-device"], timeout_s=adb_budget())
                last_context["property"] = "sys.boot_completed"
                while True:
                    if loop.time() >= deadline:
                        raise timeout_error(operation, timeout_ms, last_context)
                    last_context["stage"] = "boot-property"
                    try:
                        result = await self._run_adb(
                            serial,
                            ["shell", "getprop", "sys.boot_completed"],
                            timeout_s=adb_budget(),
                        )
                    except AgentError as exc:
                        last_context["reason"] = exc.context.get("reason") or exc.message
                    else:
                        last_context.pop("reason", None)
                        boot_completed = result.stdout.strip()
                        last_context["boot_completed"] = boot_completed
                        if boot_completed == "1":
                            last_context["stage"] = "refresh"
                            target = await self._discover_devices(only_serial=serial)
                            if target is None:
                                last_context["reason"] = "target was not registered after boot"
                            if loop.time() >= deadline:
                                raise timeout_error(operation, timeout_ms, last_context)
                            if target is not None:
                                return

                    await asyncio.sleep(EMULATOR_BOOT_POLL_INTERVAL_S)
        except TimeoutError as exc:
            if not readiness.expired():
                raise
            raise timeout_error(operation, timeout_ms, last_context) from exc

    async def _send_console_command(self, port: int, command: str) -> str:
        """Send command to emulator console.

        Args:
            port: Console port number
            command: Command to send

        Returns:
            Console response

        Raises:
            AgentError: If connection fails or command returns error
        """
        if "\n" in command or "\r" in command:
            raise emulator_command_error("console", "command must contain exactly one line")

        try:
            reader, writer = await asyncio.open_connection("localhost", port)
        except OSError as e:
            raise console_connect_error(port) from e

        try:
            banner, banner_ok = await self._read_console_response(reader, timeout_s=5.0)
            if not banner_ok:
                raise emulator_command_error("console", "emulator console rejected the connection")
            if "authentication required" in banner.casefold():
                token = await asyncio.to_thread(self._read_console_auth_token)
                writer.write(f"auth {token}\n".encode())
                await writer.drain()
                auth_response, auth_ok = await self._read_console_response(reader, timeout_s=5.0)
                if not auth_ok:
                    raise console_auth_error(auth_response.strip() or "console rejected the token")

            # Send command
            writer.write(f"{command}\n".encode())
            await writer.drain()

            response, command_ok = await self._read_console_response(reader, timeout_s=30.0)
            if not command_ok:
                error_msg = response.strip() or "Unknown error"
                snapshot_prefixes = ("avd snapshot save ", "avd snapshot load ")
                snapshot_prefix = next(
                    (prefix for prefix in snapshot_prefixes if command.startswith(prefix)),
                    None,
                )
                if snapshot_prefix:
                    raise snapshot_failed_error(command.removeprefix(snapshot_prefix), error_msg)
                raise emulator_command_error(command, error_msg)

            return response
        finally:
            writer.close()
            await writer.wait_closed()

    def _read_console_auth_token(self) -> str:
        """Read and validate the local emulator console token without exposing it."""
        try:
            token = EMULATOR_CONSOLE_AUTH_TOKEN_PATH.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise console_auth_error("authentication token file is not readable") from exc

        if (
            not token
            or len(token) > EMULATOR_CONSOLE_AUTH_TOKEN_MAX_LENGTH
            or any(character.isspace() for character in token)
        ):
            raise console_auth_error("authentication token file is empty or malformed")
        return token

    async def _read_console_response(
        self,
        reader: asyncio.StreamReader,
        *,
        timeout_s: float,
    ) -> tuple[str, bool]:
        """Read a complete line-oriented console response through its terminal status line."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        lines: list[str] = []
        response_size = 0

        while True:
            remaining_s = deadline - loop.time()
            if remaining_s <= 0:
                raise emulator_command_error("console", "timed out waiting for a complete response")
            try:
                raw_line = await asyncio.wait_for(reader.readline(), timeout=remaining_s)
            except TimeoutError as exc:
                raise emulator_command_error(
                    "console", "timed out waiting for a complete response"
                ) from exc
            except ValueError as exc:
                raise emulator_command_error(
                    "console", "response line exceeded the stream limit"
                ) from exc

            if not raw_line:
                raise emulator_command_error(
                    "console", "connection closed before the final OK or KO status"
                )

            response_size += len(raw_line)
            if response_size > EMULATOR_CONSOLE_MAX_RESPONSE_BYTES:
                raise emulator_command_error("console", "response exceeded 64 KiB")

            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            lines.append(line)
            if line == "OK":
                return "\n".join(lines), True
            if line == "KO" or line.startswith("KO:"):
                return "\n".join(lines), False
