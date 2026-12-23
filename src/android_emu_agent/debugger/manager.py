"""Debug manager - owns JDI Bridge lifecycles and debug sessions."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import structlog

from android_emu_agent import __version__
from android_emu_agent.debugger.bridge_client import BridgeClient
from android_emu_agent.debugger.bridge_downloader import BridgeDownloader
from android_emu_agent.errors import (
    AgentError,
    adb_forward_failed_error,
    already_attached_error,
    app_not_debuggable_error,
    breakpoint_invalid_line_error,
    bridge_not_running_error,
    class_not_found_error,
    debug_attach_failed_error,
    debug_not_attached_error,
    debug_request_failed_error,
    invalid_condition_error,
    jdk_not_found_error,
    jdk_unsupported_error,
    not_suspended_error,
    object_collected_error,
    process_not_found_error,
    step_timeout_error,
    variable_not_found_error,
    vm_disconnected_error,
)

logger = structlog.get_logger()

BRIDGE_STEP_TIMEOUT_GRACE_SECONDS = 5.0
BRIDGE_STATUS_TIMEOUT_SECONDS = 5.0

# Default relative path from project root when developing locally.
_DEV_JAR_RELATIVE = Path("jdi-bridge/build/libs")
_LOCAL_JAR_NAME = f"jdi-bridge-{__version__}-all.jar"
_MAX_EVENT_HISTORY = 2000
_MAX_LOGPOINT_HISTORY = 2000
_JAVA_VERSION_PATTERN = re.compile(r'\bversion\s+"(?P<version>[^"]+)"')


@dataclass(frozen=True)
class DebuggableProcess:
    """A process that is both running and exposed via JDWP."""

    pid: int
    name: str


@dataclass
class DebugSessionState:
    """Tracks state for one debug-attached session."""

    session_id: str
    package: str
    process_name: str
    pid: int
    jdwp_port: int
    local_forward_port: int
    device_serial: str
    state: str = "attached"  # attached | disconnected
    disconnect_reason: str = ""
    disconnect_detail: str = ""
    vm_name: str = ""
    vm_version: str = ""


class DebugManager:
    """Manages JDI Bridge subprocess lifecycles, one per debug session."""

    def __init__(self) -> None:
        self._bridges: dict[str, BridgeClient] = {}
        self._debug_sessions: dict[str, DebugSessionState] = {}
        self._adb_devices: dict[str, Any] = {}
        self._event_tasks: dict[str, asyncio.Task[None]] = {}
        self._event_queues: dict[str, list[dict[str, Any]]] = {}
        self._logpoint_histories: dict[str, list[dict[str, Any]]] = {}
        self._jar_path: Path | None = None
        self._java_path: Path | None = None
        self._downloader = BridgeDownloader()
        self._bridge_start_lock = asyncio.Lock()
        self._attach_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _find_java(self) -> Path:
        """Locate the java binary, checking JAVA_HOME first, then PATH."""
        if self._java_path is not None:
            return self._java_path

        java_home = os.environ.get("JAVA_HOME")
        if java_home:
            candidate = Path(java_home) / "bin" / "java"
            if candidate.is_file():
                self._require_supported_java(candidate)
                self._java_path = candidate
                return candidate

        which_java = shutil.which("java")
        if which_java:
            candidate = Path(which_java)
            self._require_supported_java(candidate)
            self._java_path = candidate
            return self._java_path

        raise jdk_not_found_error()

    @staticmethod
    def _require_supported_java(java_path: Path) -> None:
        """Raise an actionable error unless the selected Java runtime is version 17+."""
        try:
            result = subprocess.run(
                [str(java_path), "--add-modules", "jdk.jdi", "-version"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise jdk_unsupported_error(f"an unusable runtime ({exc})") from None

        output = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        match = _JAVA_VERSION_PATTERN.search(output)
        version = match.group("version") if match else "an unknown version"
        version_parts = version.split(".")
        major_text = (
            version_parts[1]
            if version_parts[0] == "1" and len(version_parts) > 1
            else version_parts[0]
        )
        major_match = re.match(r"\d+", major_text)
        major = int(major_match.group()) if major_match else 0
        if result.returncode != 0 or major < 17:
            raise jdk_unsupported_error(version)

    def _find_jar(self) -> Path:
        """Locate the JDI Bridge JAR, downloading from releases if needed."""
        if self._jar_path is not None:
            return self._jar_path

        env_jar = os.environ.get("ANDROID_EMU_AGENT_BRIDGE_JAR")
        if env_jar:
            path = Path(env_jar)
            if path.is_file():
                self._jar_path = path
                return path
            raise bridge_not_running_error(
                f"JAR not found at ANDROID_EMU_AGENT_BRIDGE_JAR={env_jar}"
            )

        candidate = Path(__file__).parents[3] / _DEV_JAR_RELATIVE / _LOCAL_JAR_NAME
        if candidate.is_file():
            self._jar_path = candidate
            logger.info("bridge_jar_found", path=str(self._jar_path))
            return self._jar_path

        try:
            self._jar_path = self._downloader.resolve()
            logger.info("bridge_jar_downloaded", path=str(self._jar_path))
            return self._jar_path
        except AgentError:
            raise
        except Exception as exc:
            raise bridge_not_running_error(f"Failed to resolve bridge JAR: {exc}") from None

    async def start_bridge(self, session_id: str, *, verify: bool = True) -> BridgeClient:
        """Start a new bridge for a debug session. Returns the client."""
        async with self._bridge_start_lock:
            if session_id in self._bridges:
                client = self._bridges[session_id]
                if client.is_alive:
                    return client
                del self._bridges[session_id]

            java_path = await asyncio.to_thread(self._find_java)
            jar_path = await asyncio.to_thread(self._find_jar)

            client = BridgeClient(java_path, jar_path)
            start_task = asyncio.create_task(client.start())
            cleanup_task: asyncio.Task[None] | None = None
            try:
                # Subprocess creation may complete even when its caller is cancelled.
                # Keep the task alive so rollback can stop the resulting process.
                await asyncio.shield(start_task)
                if verify:
                    try:
                        raw_result = await client.ping()
                        result = self._ensure_bridge_result(raw_result, method="ping")
                        logger.info("bridge_ping_ok", session_id=session_id, result=result)
                    except Exception as exc:
                        cleanup_task = asyncio.create_task(client.stop())
                        await asyncio.shield(cleanup_task)
                        if isinstance(exc, AgentError):
                            raise
                        raise bridge_not_running_error("bridge started but ping failed") from None
            except asyncio.CancelledError:

                async def rollback_start() -> None:
                    try:
                        await start_task
                    finally:
                        await client.stop()

                if cleanup_task is None:
                    cleanup_task = asyncio.create_task(rollback_start())
                await self._finish_cancelled_cleanup(cleanup_task)
                raise

            self._bridges[session_id] = client
            return client

    async def stop_bridge(self, session_id: str) -> None:
        """Stop the bridge for a debug session."""
        client = self._bridges.pop(session_id, None)
        if client:
            await client.stop()

    async def get_bridge(self, session_id: str) -> BridgeClient:
        """Get the bridge for a session, raising if not attached."""
        ds = self._debug_sessions.get(session_id)
        if ds is not None and ds.state == "disconnected":
            raise vm_disconnected_error(ds.disconnect_reason)
        client = self._bridges.get(session_id)
        if client is None or not client.is_alive:
            raise debug_not_attached_error(session_id)
        return client

    async def stop_all(self) -> None:
        """Stop all bridges and event monitors. Called on daemon shutdown."""
        session_ids = (
            set(self._event_tasks)
            | set(self._bridges)
            | set(self._debug_sessions)
            | set(self._adb_devices)
        )
        for session_id in session_ids:
            await self.cleanup_session(session_id)

    async def ping(self, session_id: str) -> dict[str, Any]:
        """Start a bridge (if needed), ping it, and release transient bridges."""
        client = await self.start_bridge(session_id, verify=False)
        cancelled = False
        try:
            result = await client.ping()
            return self._ensure_bridge_result(result, method="ping")
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if session_id not in self._debug_sessions:
                # Retire this client before scheduling I/O. Otherwise an attach
                # resumed ahead of cleanup could acquire the client we will stop.
                if self._bridges.get(session_id) is client:
                    del self._bridges[session_id]
                cleanup_task = asyncio.create_task(self._stop_owned_bridge(session_id, client))
                if cancelled:
                    await self._finish_cancelled_cleanup(cleanup_task)
                else:
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        await self._finish_cancelled_cleanup(cleanup_task)
                        raise

    async def _stop_owned_bridge(self, session_id: str, client: BridgeClient) -> None:
        """Stop the captured client without removing another caller's replacement."""
        if self._bridges.get(session_id) is client:
            del self._bridges[session_id]
        await client.stop()

    async def attach(
        self,
        session_id: str,
        device_serial: str,
        package: str,
        adb_device: Any,
        process_name: str | None = None,
        keep_suspended: bool = False,
    ) -> dict[str, Any]:
        """Attach the debugger to a running app."""
        # Hold a strong reference while queued or active; unused session locks can
        # disappear once their callers finish. Different sessions remain independent.
        lock = self._attach_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            return await self._attach_locked(
                session_id,
                device_serial,
                package,
                adb_device,
                process_name,
                keep_suspended,
            )

    async def _attach_locked(
        self,
        session_id: str,
        device_serial: str,
        package: str,
        adb_device: Any,
        process_name: str | None,
        keep_suspended: bool,
    ) -> dict[str, Any]:
        """Keep attachment ownership exclusive through commit or rollback."""
        if session_id in self._debug_sessions:
            existing = self._debug_sessions[session_id]
            if existing.state == "attached":
                raise already_attached_error(session_id)
            await self._cleanup_session(session_id, adb_device)

        pid, selected_process_name = await self._find_pid(package, adb_device, process_name)
        local_port = await self._setup_forward(pid, adb_device)

        bridge: BridgeClient | None = None
        cleanup_task: asyncio.Task[None] | None = None

        async def rollback_attach() -> None:
            try:
                await self._remove_forward(local_port, adb_device)
            finally:
                # Waiting for start_bridge's lock does not confer ownership.
                if bridge is not None:
                    await self._stop_owned_bridge(session_id, bridge)

        try:
            try:
                bridge = await self.start_bridge(session_id)
                result = await bridge.request(
                    "attach",
                    {
                        "host": "localhost",
                        "port": local_port,
                        "keep_suspended": keep_suspended,
                    },
                )
            except Exception as exc:
                cleanup_task = asyncio.create_task(rollback_attach())
                await asyncio.shield(cleanup_task)
                if isinstance(exc, AgentError):
                    raise
                raise bridge_not_running_error(f"attach failed: {exc}") from None

            if isinstance(result, dict) and "error" in result and result["error"] is not None:
                cleanup_task = asyncio.create_task(rollback_attach())
                await asyncio.shield(cleanup_task)
                err = result["error"]
                raise debug_attach_failed_error(package, str(err.get("message", err)))
        except asyncio.CancelledError:
            # Also covers cancellation while ordinary failure rollback is awaiting I/O.
            if cleanup_task is None:
                cleanup_task = asyncio.create_task(rollback_attach())
            await self._finish_cancelled_cleanup(cleanup_task)
            raise

        vm_name = str(result.get("vm_name", ""))
        vm_version = str(result.get("vm_version", ""))
        thread_count_raw = result.get("thread_count")
        thread_count = thread_count_raw if isinstance(thread_count_raw, int) else None
        suspended_raw = result.get("suspended")
        suspended = suspended_raw if isinstance(suspended_raw, bool) else None
        keep_suspended_raw = result.get("keep_suspended")
        keep_suspended_result = (
            keep_suspended_raw if isinstance(keep_suspended_raw, bool) else keep_suspended
        )

        ds = DebugSessionState(
            session_id=session_id,
            package=package,
            process_name=selected_process_name,
            pid=pid,
            jdwp_port=pid,  # JDWP target identifier for adb forward is jdwp:<pid>.
            local_forward_port=local_port,
            device_serial=device_serial,
            state="attached",
            vm_name=vm_name,
            vm_version=vm_version,
        )
        self._debug_sessions[session_id] = ds
        self._adb_devices[session_id] = adb_device
        self._event_queues[session_id] = []
        self._logpoint_histories[session_id] = []

        self._event_tasks[session_id] = asyncio.create_task(
            self._monitor_events(session_id, bridge, adb_device)
        )

        logger.info(
            "debug_attached",
            session_id=session_id,
            package=package,
            process_name=selected_process_name,
            pid=pid,
            local_port=local_port,
        )

        return {
            "status": "attached",
            "session_id": session_id,
            "package": package,
            "process_name": selected_process_name,
            "pid": pid,
            "local_port": local_port,
            "vm": vm_name,
            "vm_name": vm_name,
            "vm_version": vm_version,
            "threads": thread_count,
            "thread_count": thread_count,
            "suspended": suspended,
            "keep_suspended": keep_suspended_result,
        }

    async def detach(self, session_id: str, adb_device: Any) -> dict[str, Any]:
        """Detach the debugger from a session."""
        ds = self._debug_sessions.get(session_id)
        if ds is None:
            raise debug_not_attached_error(session_id)

        await self.cleanup_session(session_id, adb_device)

        logger.info("debug_detached", session_id=session_id)
        return {"status": "detached", "session_id": session_id}

    async def cleanup_session(self, session_id: str, adb_device: Any | None = None) -> bool:
        """Idempotently release all debugger resources owned by a session."""
        had_resources = any(
            session_id in resources
            for resources in (
                self._debug_sessions,
                self._bridges,
                self._adb_devices,
                self._event_tasks,
                self._event_queues,
                self._logpoint_histories,
            )
        )
        bridge = self._bridges.get(session_id)
        if session_id in self._debug_sessions and bridge and bridge.is_alive:
            with contextlib.suppress(Exception):
                await bridge.request("detach")
        await self._cleanup_session(session_id, adb_device)
        return had_resources

    async def status(self, session_id: str) -> dict[str, Any]:
        """Get the debug session status."""
        ds = self._debug_sessions.get(session_id)
        if ds is None:
            return {"status": "not_attached", "session_id": session_id}

        if ds.state == "disconnected":
            remediation = self._disconnect_remediation(ds.disconnect_reason)
            return {
                "status": "disconnected",
                "session_id": session_id,
                "package": ds.package,
                "process_name": ds.process_name,
                "pid": ds.pid,
                "reason": ds.disconnect_reason,
                "detail": ds.disconnect_detail,
                "remediation": remediation,
            }

        bridge = self._bridges.get(session_id)
        if bridge and bridge.is_alive:
            try:
                raw_result = await bridge.request(
                    "status",
                    timeout_seconds=BRIDGE_STATUS_TIMEOUT_SECONDS,
                )
                result = self._ensure_bridge_result(raw_result, method="status")
                suspended_raw = result.get("suspended")
                suspended = suspended_raw if isinstance(suspended_raw, bool) else None
                thread_count_raw = result.get("thread_count")
                thread_count = thread_count_raw if isinstance(thread_count_raw, int) else None
                return {
                    "status": result.get("status", "attached"),
                    "session_id": session_id,
                    "package": ds.package,
                    "process_name": ds.process_name,
                    "pid": ds.pid,
                    "local_port": ds.local_forward_port,
                    "vm_name": result.get("vm_name", ds.vm_name),
                    "vm_version": result.get("vm_version", ds.vm_version),
                    "thread_count": thread_count,
                    "suspended": suspended,
                    "suspended_threads": result.get("suspended_threads"),
                }
            except Exception as exc:
                detail = str(exc).strip() or type(exc).__name__
                return self._unresponsive_status(ds, "bridge_status_failed", detail)

        reason = "bridge_missing" if bridge is None else "bridge_stopped"
        detail = (
            "No debugger bridge is registered for this attached session."
            if bridge is None
            else "The debugger bridge process is no longer running."
        )
        return self._unresponsive_status(ds, reason, detail)

    @staticmethod
    def _unresponsive_status(
        ds: DebugSessionState,
        reason: str,
        detail: str,
    ) -> dict[str, Any]:
        """Return an honest health state when cached attachment state cannot be verified."""
        return {
            "status": "unresponsive",
            "session_id": ds.session_id,
            "package": ds.package,
            "process_name": ds.process_name,
            "pid": ds.pid,
            "local_port": ds.local_forward_port,
            "reason": reason,
            "detail": detail,
            "remediation": "Retry status once; if it remains unresponsive, detach and attach again.",
        }

    async def set_breakpoint(
        self,
        session_id: str,
        class_pattern: str,
        line: int,
        condition: str | None = None,
        log_message: str | None = None,
        *,
        capture_stack: bool = False,
        stack_max_frames: int = 8,
    ) -> dict[str, Any]:
        """Set a breakpoint by class pattern and line number."""
        bridge = await self.get_bridge(session_id)
        payload: dict[str, Any] = {"class_pattern": class_pattern, "line": line}
        if condition is not None:
            payload["condition"] = condition
        if log_message is not None:
            payload["log_message"] = log_message
        if capture_stack:
            payload["capture_stack"] = True
            payload["stack_max_frames"] = stack_max_frames
        result = await bridge.request("set_breakpoint", payload)
        return self._ensure_bridge_result(
            result,
            method="set_breakpoint",
            error_context={"class_pattern": class_pattern, "line": line, "condition": condition},
        )

    async def remove_breakpoint(self, session_id: str, breakpoint_id: int) -> dict[str, Any]:
        """Remove a breakpoint by ID."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "remove_breakpoint",
            {"breakpoint_id": breakpoint_id},
        )
        return self._ensure_bridge_result(
            result,
            method="remove_breakpoint",
            error_context={"breakpoint_id": breakpoint_id},
        )

    async def list_breakpoints(self, session_id: str) -> dict[str, Any]:
        """List breakpoints for an attached debug session."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request("list_breakpoints")
        mapped = self._ensure_bridge_result(result, method="list_breakpoints")
        return {"status": "attached", **mapped}

    async def list_threads(
        self,
        session_id: str,
        *,
        include_daemon: bool = False,
        max_threads: int = 20,
    ) -> dict[str, Any]:
        """List VM threads with bounded output."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "list_threads",
            {"include_daemon": include_daemon, "max_threads": max_threads},
        )
        mapped = self._ensure_bridge_result(result, method="list_threads")
        return {"status": "attached", **mapped}

    async def stack_trace(
        self,
        session_id: str,
        *,
        thread_name: str = "main",
        max_frames: int = 10,
    ) -> dict[str, Any]:
        """Return stack trace for a thread with coroutine frame filtering."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "stack_trace",
            {"thread_name": thread_name, "max_frames": max_frames},
        )
        return self._ensure_bridge_result(result, method="stack_trace")

    async def inspect_variable(
        self,
        session_id: str,
        *,
        variable_path: str,
        thread_name: str = "main",
        frame_index: int = 0,
        depth: int = 1,
    ) -> dict[str, Any]:
        """Inspect a variable path at a stack frame."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "inspect_variable",
            {
                "thread_name": thread_name,
                "frame_index": frame_index,
                "variable_path": variable_path,
                "depth": depth,
            },
        )
        return self._ensure_bridge_result(result, method="inspect_variable")

    async def evaluate(
        self,
        session_id: str,
        *,
        expression: str,
        thread_name: str = "main",
        frame_index: int = 0,
    ) -> dict[str, Any]:
        """Evaluate a constrained expression at a stack frame."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "evaluate",
            {
                "thread_name": thread_name,
                "frame_index": frame_index,
                "expression": expression,
            },
        )
        return self._ensure_bridge_result(result, method="evaluate")

    async def load_mapping(self, session_id: str, *, path: str) -> dict[str, Any]:
        """Load a ProGuard/R8 mapping file into the attached bridge session."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request("load_mapping", {"path": path})
        return self._ensure_bridge_result(result, method="load_mapping")

    async def clear_mapping(self, session_id: str) -> dict[str, Any]:
        """Clear any loaded ProGuard/R8 mapping from the attached bridge session."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request("clear_mapping")
        return self._ensure_bridge_result(result, method="clear_mapping")

    async def set_exception_breakpoint(
        self,
        session_id: str,
        class_pattern: str = "*",
        *,
        caught: bool = True,
        uncaught: bool = True,
    ) -> dict[str, Any]:
        """Set an exception breakpoint by class pattern."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "set_exception_breakpoint",
            {"class_pattern": class_pattern, "caught": caught, "uncaught": uncaught},
        )
        return self._ensure_bridge_result(
            result,
            method="set_exception_breakpoint",
            error_context={"class_pattern": class_pattern},
        )

    async def remove_exception_breakpoint(
        self,
        session_id: str,
        breakpoint_id: int,
    ) -> dict[str, Any]:
        """Remove an exception breakpoint by ID."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            "remove_exception_breakpoint",
            {"breakpoint_id": breakpoint_id},
        )
        return self._ensure_bridge_result(
            result,
            method="remove_exception_breakpoint",
            error_context={"breakpoint_id": breakpoint_id},
        )

    async def list_exception_breakpoints(self, session_id: str) -> dict[str, Any]:
        """List exception breakpoints for an attached debug session."""
        bridge = await self.get_bridge(session_id)
        result = await bridge.request("list_exception_breakpoints")
        mapped = self._ensure_bridge_result(result, method="list_exception_breakpoints")
        return {"status": "attached", **mapped}

    async def step_over(
        self,
        session_id: str,
        *,
        thread_name: str = "main",
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Step over and return the stopped state from bridge atomically."""
        return await self._step(
            session_id=session_id,
            method="step_over",
            thread_name=thread_name,
            timeout_seconds=timeout_seconds,
        )

    async def step_into(
        self,
        session_id: str,
        *,
        thread_name: str = "main",
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Step into and return the stopped state from bridge atomically."""
        return await self._step(
            session_id=session_id,
            method="step_into",
            thread_name=thread_name,
            timeout_seconds=timeout_seconds,
        )

    async def step_out(
        self,
        session_id: str,
        *,
        thread_name: str = "main",
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Step out and return the stopped state from bridge atomically."""
        return await self._step(
            session_id=session_id,
            method="step_out",
            thread_name=thread_name,
            timeout_seconds=timeout_seconds,
        )

    async def resume(
        self,
        session_id: str,
        *,
        thread_name: str | None = None,
    ) -> dict[str, Any]:
        """Resume one thread or all threads on the attached VM."""
        bridge = await self.get_bridge(session_id)
        payload: dict[str, Any] = {}
        if thread_name is not None:
            payload["thread_name"] = thread_name
        result = await bridge.request("resume", payload)
        return self._ensure_bridge_result(
            result,
            method="resume",
            error_context={"thread_name": thread_name},
        )

    async def _step(
        self,
        *,
        session_id: str,
        method: str,
        thread_name: str,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        bridge = await self.get_bridge(session_id)
        result = await bridge.request(
            method,
            {
                "thread_name": thread_name,
                "timeout_seconds": timeout_seconds,
            },
            timeout_seconds=timeout_seconds + BRIDGE_STEP_TIMEOUT_GRACE_SECONDS,
        )
        return self._ensure_bridge_result(
            result,
            method=method,
            error_context={
                "thread_name": thread_name,
                "timeout_seconds": timeout_seconds,
            },
        )

    async def drain_events(self, session_id: str) -> dict[str, Any]:
        """Drain and return queued debugger events for a session."""
        return await self.peek_events(session_id, drain=True)

    async def peek_events(
        self,
        session_id: str,
        *,
        drain: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Return queued debugger events without draining by default."""
        ds = self._debug_sessions.get(session_id)
        if ds is None:
            raise debug_not_attached_error(session_id)

        queue = self._event_queues.setdefault(session_id, [])
        events = list(queue)
        if limit is not None and limit < len(events):
            events = events[-limit:]
        if drain:
            # Consume only what is returned. Older events beyond the limit stay queued, and
            # buffer_count reports them, instead of being dropped unseen.
            del queue[len(queue) - len(events) :]
        return {
            "status": ds.state,
            "session_id": session_id,
            "count": len(events),
            "buffer_count": len(queue),
            "drained": drain,
            "events": events,
        }

    async def list_logpoint_hits(
        self,
        session_id: str,
        *,
        breakpoint_id: int | None = None,
        limit: int = 100,
        since_timestamp_ms: int | None = None,
    ) -> dict[str, Any]:
        """Return buffered non-suspending logpoint hits without draining them."""
        ds = self._debug_sessions.get(session_id)
        if ds is None:
            raise debug_not_attached_error(session_id)

        history = self._logpoint_histories.setdefault(session_id, [])
        filtered: list[dict[str, Any]] = []
        for hit in history:
            if breakpoint_id is not None and hit.get("breakpoint_id") != breakpoint_id:
                continue
            ts_raw = hit.get("timestamp_ms")
            ts = ts_raw if isinstance(ts_raw, int) else None
            if since_timestamp_ms is not None and (ts is None or ts < since_timestamp_ms):
                continue
            filtered.append(hit)

        if limit < len(filtered):
            filtered = filtered[-limit:]

        return {
            "status": ds.state,
            "session_id": session_id,
            "count": len(filtered),
            "hits": filtered,
            "buffer_count": len(history),
        }

    async def _find_pid(
        self,
        package: str,
        adb_device: Any,
        process_name: str | None = None,
    ) -> tuple[int, str]:
        """Find a debuggable PID for a package, optionally selecting a specific process name."""
        jdwp_pids = await self._list_jdwp_pids(adb_device)
        processes = await self._list_processes(adb_device)

        package_processes = [
            DebuggableProcess(pid=pid, name=name)
            for pid, name in processes.items()
            if name == package or name.startswith(f"{package}:")
        ]
        debuggable_processes = [p for p in package_processes if p.pid in jdwp_pids]

        if process_name:
            for proc in debuggable_processes:
                if proc.name == process_name:
                    return proc.pid, proc.name
            if any(proc.name == process_name for proc in package_processes):
                raise app_not_debuggable_error(package)
            raise process_not_found_error(process_name)

        if not debuggable_processes:
            if package_processes:
                raise app_not_debuggable_error(package)
            raise process_not_found_error(package)

        if len(debuggable_processes) == 1:
            selected = debuggable_processes[0]
            return selected.pid, selected.name

        main_process = [proc for proc in debuggable_processes if proc.name == package]
        if len(main_process) == 1:
            selected = main_process[0]
            logger.info(
                "debug_attach_selected_main_process",
                package=package,
                pid=selected.pid,
                process_name=selected.name,
            )
            return selected.pid, selected.name

        candidates = [
            {"pid": proc.pid, "process_name": proc.name}
            for proc in sorted(debuggable_processes, key=lambda p: p.pid)
        ]
        raise AgentError(
            code="ERR_MULTIPLE_DEBUGGABLE_PROCESSES",
            message=f"Multiple debuggable processes found for {package}",
            context={"package": package, "candidates": candidates},
            remediation="Retry with 'debug attach --process <process_name>'.",
        )

    async def _list_jdwp_pids(self, adb_device: Any) -> set[int]:
        """Return the set of PIDs currently available via adb jdwp."""
        raw_output = ""
        try:
            raw_output = await asyncio.to_thread(self._read_jdwp_list, adb_device)
        except Exception as exc:
            logger.warning("jdwp_list_failed", error=str(exc))

        if not raw_output:
            serial = str(getattr(adb_device, "serial", "")).strip()
            if serial:
                try:
                    raw_output = await asyncio.to_thread(self._read_jdwp_list_via_adb, serial)
                except Exception as exc:
                    logger.warning("jdwp_cli_list_failed", serial=serial, error=str(exc))

        pids: set[int] = set()
        for token in raw_output.split():
            if token.isdigit():
                pids.add(int(token))
        return pids

    @staticmethod
    def _read_jdwp_list(adb_device: Any) -> str:
        with adb_device.open_transport("jdwp") as connection:
            raw = connection.read_string_block()
            if isinstance(raw, bytes):
                return raw.decode(errors="ignore")
            return str(raw)

    @staticmethod
    def _read_jdwp_list_via_adb(serial: str) -> str:
        """Fallback JDWP listing via adb CLI.

        `adb jdwp` prints the current PID list quickly and then blocks as a tracker stream.
        We intentionally use a short timeout and parse partial stdout from TimeoutExpired.
        """
        adb_path = shutil.which("adb")
        if not adb_path:
            return ""

        try:
            proc = subprocess.run(
                [adb_path, "-s", serial, "jdwp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except subprocess.TimeoutExpired as exc:
            partial = exc.stdout or ""
            if isinstance(partial, bytes):
                return partial.decode(errors="ignore")
            return str(partial)

        output = proc.stdout or ""
        if proc.returncode != 0 and not output.strip():
            reason = (proc.stderr or "adb jdwp failed").strip()
            raise RuntimeError(reason)
        return output

    async def _list_processes(self, adb_device: Any) -> dict[int, str]:
        """Return PID -> process name from device process list."""
        compact_output = await asyncio.to_thread(adb_device.shell, "ps -A -o PID,NAME")
        processes = self._parse_compact_ps(compact_output.strip())
        if processes:
            return processes

        legacy_output = await asyncio.to_thread(adb_device.shell, "ps")
        return self._parse_legacy_ps(legacy_output.strip())

    @staticmethod
    def _parse_compact_ps(output: str) -> dict[int, str]:
        processes: dict[int, str] = {}
        for line in output.splitlines():
            text = line.strip()
            if not text or text.upper().startswith("PID"):
                continue
            parts = text.split(maxsplit=1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            processes[int(parts[0])] = parts[1]
        return processes

    @staticmethod
    def _parse_legacy_ps(output: str) -> dict[int, str]:
        processes: dict[int, str] = {}
        for line in output.splitlines():
            text = line.strip()
            if not text:
                continue
            parts = text.split()
            if "PID" in parts and "USER" in parts:
                continue
            pid_index = -1
            if parts and parts[0].isdigit():
                pid_index = 0
            elif len(parts) > 1 and parts[1].isdigit():
                pid_index = 1
            if pid_index < 0:
                continue
            processes[int(parts[pid_index])] = parts[-1]
        return processes

    async def _setup_forward(self, pid: int, adb_device: Any) -> int:
        """Set up ADB forward from a local port to jdwp:<pid>. Returns local port."""
        forward_task = asyncio.create_task(
            asyncio.to_thread(self._allocate_forward, pid, adb_device)
        )
        try:
            local_port = await asyncio.shield(forward_task)
            return int(local_port)
        except asyncio.CancelledError:

            async def rollback_forward() -> None:
                # Cancelling to_thread cannot stop an already running ADB call.
                # Wait for its actual port rather than abandoning the forward.
                local_port = await forward_task
                await self._remove_forward(int(local_port), adb_device)

            await self._finish_cancelled_cleanup(asyncio.create_task(rollback_forward()))
            raise
        except Exception as exc:
            raise adb_forward_failed_error(pid, str(exc)) from None

    @staticmethod
    def _allocate_forward(pid: int, adb_device: Any) -> int:
        """Create a private forward rather than borrowing another caller's rule."""
        # adbutils.forward_port reuses a matching remote. Rollback must only own
        # a newly allocated local rule, and norebind guards the free-port race.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as port_socket:
            port_socket.bind(("127.0.0.1", 0))
            local_port = int(port_socket.getsockname()[1])
        adb_device.forward(f"tcp:{local_port}", f"jdwp:{pid}", norebind=True)
        return local_port

    @staticmethod
    async def _finish_cancelled_cleanup(task: asyncio.Task[None]) -> None:
        """Finish rollback despite repeated cancellation; keep the caller's original error."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            logger.exception("debug_cancellation_cleanup_failed")

    async def _remove_forward(self, local_port: int, adb_device: Any) -> None:
        """Remove an ADB forward rule."""
        with contextlib.suppress(Exception):
            await asyncio.to_thread(adb_device.forward_remove, f"tcp:{local_port}", False)

    async def _cleanup_session(self, session_id: str, adb_device: Any | None = None) -> None:
        """Clean up all resources for a debug session."""
        task = self._event_tasks.pop(session_id, None)
        if task:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        ds = self._debug_sessions.pop(session_id, None)
        stored_adb_device = self._adb_devices.pop(session_id, None)
        cleanup_device = adb_device if adb_device is not None else stored_adb_device
        if ds and cleanup_device is not None:
            await self._remove_forward(ds.local_forward_port, cleanup_device)
        self._event_queues.pop(session_id, None)
        self._logpoint_histories.pop(session_id, None)

        await self.stop_bridge(session_id)

    async def _monitor_events(self, session_id: str, bridge: BridgeClient, adb_device: Any) -> None:
        """Background task consuming bridge event queue for VM disconnect."""
        try:
            while True:
                event = await bridge.next_event()
                method = event.get("method")
                params = event.get("params", {})
                params_obj = params if isinstance(params, dict) else {}
                event_type = ""
                if isinstance(method, str) and method != "event":
                    event_type = method
                if method == "event":
                    event_type = str(params_obj.get("type", ""))

                if event_type in {
                    "breakpoint_hit",
                    "breakpoint_invalid",
                    "breakpoint_resolved",
                    "logpoint_hit",
                    "breakpoint_condition_error",
                    "exception_hit",
                    "exception_breakpoint_resolved",
                }:
                    self._queue_event(session_id, params_obj, event_type=event_type)
                    logger.info(
                        "debug_event_queued",
                        session_id=session_id,
                        type=event_type,
                    )
                    continue

                is_disconnect = method in {"vm_disconnected", "bridge_disconnected"} or (
                    method == "event"
                    and params_obj.get("type") in {"vm_disconnected", "bridge_disconnected"}
                )
                if not is_disconnect:
                    continue

                disconnect_event_type = (
                    "bridge_disconnected"
                    if event_type == "bridge_disconnected"
                    else "vm_disconnected"
                )
                raw_reason = str(params_obj.get("detail", params_obj.get("reason", "unknown")))
                normalized_reason = self._normalize_disconnect_reason(
                    str(params_obj.get("reason", raw_reason))
                )
                logger.warning(
                    "vm_disconnected",
                    session_id=session_id,
                    reason=normalized_reason,
                    detail=raw_reason,
                )
                self._queue_event(
                    session_id,
                    {"reason": normalized_reason, "detail": raw_reason},
                    event_type=disconnect_event_type,
                )

                ds = self._debug_sessions.get(session_id)
                if ds:
                    ds.state = "disconnected"
                    ds.disconnect_reason = normalized_reason
                    ds.disconnect_detail = raw_reason
                    await self._remove_forward(ds.local_forward_port, adb_device)

                await self.stop_bridge(session_id)
                break
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("event_monitor_error", session_id=session_id)

    def _queue_event(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        event_type: str,
    ) -> None:
        """Append a normalized event payload to the per-session event queue."""
        queue = self._event_queues.setdefault(session_id, [])
        event: dict[str, Any] = {"type": event_type}
        event.update({k: v for k, v in payload.items() if k != "type"})
        if not isinstance(event.get("timestamp_ms"), int):
            event["timestamp_ms"] = int(time.time() * 1000)
        queue.append(event)
        overflow = len(queue) - _MAX_EVENT_HISTORY
        if overflow > 0:
            del queue[:overflow]

        if event_type == "logpoint_hit":
            self._record_logpoint_hit(session_id, event)

    def _record_logpoint_hit(self, session_id: str, event: dict[str, Any]) -> None:
        history = self._logpoint_histories.setdefault(session_id, [])
        history.append(dict(event))
        overflow = len(history) - _MAX_LOGPOINT_HISTORY
        if overflow > 0:
            del history[:overflow]

    @staticmethod
    def _normalize_disconnect_reason(reason: str) -> str:
        lowered = reason.lower()
        if reason in {"app_exited", "app_killed", "device_disconnected", "bridge_crashed"}:
            return reason
        if any(token in lowered for token in ("transport", "device offline", "connection reset")):
            return "device_disconnected"
        if any(token in lowered for token in ("killed", "terminated", "force stop")):
            return "app_killed"
        return "app_exited"

    @staticmethod
    def _disconnect_remediation(reason: str) -> str:
        if reason in {"app_exited", "app_killed"}:
            return (
                "The app process ended. 'reliability exit-info <package>' shows whether it "
                "crashed or was stopped. Relaunch it and attach again."
            )
        if reason == "device_disconnected":
            return "Reconnect the device/emulator, relaunch the app, then attach again."
        if reason == "bridge_crashed":
            return "The debugger bridge exited. Attach again to start a new bridge."
        return "Reattach with 'debug attach --session <id> --package <pkg>'."

    @staticmethod
    def _ensure_bridge_result(
        result: Any,
        *,
        method: str,
        error_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return a bridge result dict or raise a mapped AgentError for RPC failures."""
        if not isinstance(result, dict):
            raise bridge_not_running_error(f"Invalid {method} response from bridge")

        error_obj = result.get("error")
        if error_obj is None:
            return result

        if isinstance(error_obj, dict):
            message = str(error_obj.get("message", error_obj))
            code = error_obj.get("code")
        else:
            message = str(error_obj)
            code = None

        bridge_context = {
            "method": method,
            "bridge_code": code,
            "bridge_message": message,
        }
        if error_context:
            bridge_context.update(error_context)

        def _attach_context(error: AgentError) -> AgentError:
            return AgentError(
                code=error.code,
                message=error.message,
                context={**error.context, **bridge_context},
                remediation=error.remediation,
            )

        lowered = message.lower()
        # The message can quote names from the app, so match its start before the looser checks.
        if lowered.startswith("err_variable_not_found: "):
            raise _attach_context(variable_not_found_error(message.partition(": ")[2]))
        if lowered.startswith("vm is disconnected: "):
            raise _attach_context(vm_disconnected_error(message.partition(": ")[2]))
        if "object_collected" in lowered or "err_object_collected" in lowered:
            raise _attach_context(object_collected_error())
        if "not_suspended" in lowered or "err_not_suspended" in lowered:
            thread_name = None
            if error_context is not None:
                thread = error_context.get("thread_name")
                if isinstance(thread, str) and thread:
                    thread_name = thread
            raise _attach_context(not_suspended_error(thread_name))
        if "err_step_timeout" in lowered or "did not complete within" in lowered:
            thread_name = "main"
            timeout_seconds = 10.0
            if error_context is not None:
                thread = error_context.get("thread_name")
                if isinstance(thread, str) and thread:
                    thread_name = thread
                timeout_raw = error_context.get("timeout_seconds")
                if isinstance(timeout_raw, int | float):
                    timeout_seconds = float(timeout_raw)
            action = method.replace("_", "-")
            raise _attach_context(step_timeout_error(action, thread_name, timeout_seconds))
        if "err_class_not_found" in lowered or "class not found" in lowered:
            class_pattern = ""
            if error_context is not None:
                pattern = error_context.get("class_pattern")
                if isinstance(pattern, str):
                    class_pattern = pattern
            raise _attach_context(class_not_found_error(class_pattern))
        if "err_breakpoint_invalid_line" in lowered or "no executable code" in lowered:
            class_pattern = ""
            line = -1
            if error_context is not None:
                pattern = error_context.get("class_pattern")
                if isinstance(pattern, str):
                    class_pattern = pattern
                line_raw = error_context.get("line")
                if isinstance(line_raw, int):
                    line = line_raw
            raise _attach_context(breakpoint_invalid_line_error(class_pattern, line))
        if "err_condition_syntax" in lowered:
            condition = None
            if error_context is not None:
                raw_condition = error_context.get("condition")
                if isinstance(raw_condition, str):
                    condition = raw_condition
            raise _attach_context(invalid_condition_error(condition=condition, reason=message))
        if "unsupported expression" in lowered or "err_eval_unsupported" in lowered:
            raise _attach_context(
                AgentError(
                    code="ERR_EVAL_UNSUPPORTED",
                    message="Unsupported debug expression",
                    remediation="Use field access (a.b.c) or toString() calls only.",
                )
            )

        if method == "ping":
            raise _attach_context(bridge_not_running_error(message))
        raise _attach_context(debug_request_failed_error(method, message))
