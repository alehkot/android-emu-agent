"""FastAPI server running over Unix Domain Socket."""

from __future__ import annotations

import json
import math
import os
import sys
import time
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from hashlib import md5
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from android_emu_agent import __version__
from android_emu_agent.actions.executor import (
    ActionType,
    CoordinateTarget,
    SwipeDirection,
    type_text,
)
from android_emu_agent.actions.selector import (
    CoordsSelector,
    FallbackSelector,
    RefSelector,
    Selector,
    parse_selector,
)
from android_emu_agent.artifacts.manager import normalize_log_priority
from android_emu_agent.daemon.core import DaemonCore
from android_emu_agent.daemon.models import (
    ActionRequest,
    AppDeeplinkRequest,
    AppForceStopRequest,
    AppInstallRequest,
    AppIntentRequest,
    AppLaunchRequest,
    AppListRequest,
    AppResetRequest,
    AppResolveIntentRequest,
    AppUninstallRequest,
    ArtifactLogsRequest,
    DebugAttachRequest,
    DebugBreakpointRemoveRequest,
    DebugBreakpointSetRequest,
    DebugDetachRequest,
    DebugEvalRequest,
    DebugExceptionBreakpointRemoveRequest,
    DebugExceptionBreakpointSetRequest,
    DebugInspectRequest,
    DebugMappingClearRequest,
    DebugMappingLoadRequest,
    DebugObserveRequest,
    DebugPingRequest,
    DebugResumeRequest,
    DebugStackRequest,
    DebugStepRequest,
    DeviceSettingRequest,
    DeviceTargetRequest,
    DozeRequest,
    EmulatorSnapshotRequest,
    EmulatorSnapshotRestoreRequest,
    EmulatorStartRequest,
    EmulatorStopRequest,
    ExpectActivityRequest,
    ExpectCurrentAppRequest,
    ExpectIdleRequest,
    ExpectSelectorRequest,
    ExpectTextRequest,
    FileAppPullRequest,
    FileAppPushRequest,
    FileFindRequest,
    FileListRequest,
    FilePullRequest,
    FilePushRequest,
    MobileRequest,
    ReliabilityBackgroundRequest,
    ReliabilityBugreportRequest,
    ReliabilityCompileRequest,
    ReliabilityDropboxListRequest,
    ReliabilityDropboxPrintRequest,
    ReliabilityDumpheapRequest,
    ReliabilityEventsRequest,
    ReliabilityExitInfoRequest,
    ReliabilityOomAdjRequest,
    ReliabilityPackageRequest,
    ReliabilityPerfettoRequest,
    ReliabilityProfileRequest,
    ReliabilityRunAsRequest,
    ReliabilityScreenrecordRequest,
    ReliabilitySigquitRequest,
    ReliabilitySimpleperfRequest,
    ReliabilityToggleRequest,
    ReliabilityTrimMemoryRequest,
    RotationRequest,
    SessionRequest,
    SessionStartRequest,
    SessionStopRequest,
    SetTextRequest,
    SnapshotRequest,
    SwipeRequest,
    SystemPermissionListRequest,
    SystemPermissionRequest,
    TaskRunRequest,
    TaskScriptRunRequest,
    TaskScriptValidateRequest,
    TaskValidateRequest,
    TraceExportRequest,
    TraceReplayRequest,
    TraceStartRequest,
    TraceStopRequest,
    VisualGroundingRequest,
    WaitActivityRequest,
    WaitIdleRequest,
    WaitSelectorRequest,
    WaitTextRequest,
    WifiRequest,
)
from android_emu_agent.device.io import run_device_io
from android_emu_agent.device.manager import Orientation
from android_emu_agent.errors import (
    AgentError,
    ambiguous_selector_error,
    daemon_internal_error,
    device_offline_error,
    log_follow_unsupported_error,
    not_editable_error,
    not_found_error,
    session_expired_error,
    stale_ref_error,
    task_step_failed_error,
)
from android_emu_agent.files.manager import FileMatch
from android_emu_agent.reliability.manager import DEFAULT_EVENTS_PATTERN, TRIM_LEVELS, require_root
from android_emu_agent.security import daemon_socket_path, secure_socket
from android_emu_agent.tasks import TaskCall
from android_emu_agent.ui.ref_resolver import LocatorBundle
from android_emu_agent.ui.refs import ref_generation
from android_emu_agent.ui.snapshotter import is_text_field
from android_emu_agent.utils.time_parser import parse_datetime
from android_emu_agent.validation import validate_package, validate_uri

# The default traceback shows local variables, so any failure could log the text of a request.
structlog.configure(
    processors=[
        *structlog.get_config()["processors"][:-1],
        structlog.dev.ConsoleRenderer(
            colors=sys.stdout.isatty(), exception_formatter=structlog.dev.plain_traceback
        ),
    ]
)
logger = structlog.get_logger()

ResponsePayload = dict[str, Any]
EndpointResponse = Response | ResponsePayload


def _secure_own_socket() -> None:
    """Restrict the daemon's Unix socket to its owner.

    The CLI spawns uvicorn under umask 077 and re-tightens the socket when it
    connects, but a daemon started directly (scripts/dev.sh daemon, or uvicorn by
    hand) would otherwise leave the socket at whatever the ambient umask allows --
    world-connectable under the common 022.
    """
    socket_path = daemon_socket_path()
    try:
        secure_socket(socket_path)
    except (OSError, RuntimeError) as exc:
        logger.warning("daemon_socket_not_secured", path=str(socket_path), error=str(exc))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage daemon lifecycle."""
    logger.info("daemon_starting")
    app.state.core = DaemonCore()
    try:
        await app.state.core.start()
        _secure_own_socket()
        yield
    finally:
        # Also after a failed start: the database thread would keep the process alive.
        logger.info("daemon_stopping")
        await app.state.core.stop()


app = FastAPI(
    title="Android Emu Agent Daemon",
    version=__version__,
    lifespan=lifespan,
)


@app.exception_handler(AgentError)
async def agent_error_handler(_request: Request, exc: AgentError) -> JSONResponse:
    """Report an error no endpoint handles itself, such as adb having gone missing."""
    return _error_response(exc, status_code=500)


@app.middleware("http")
async def diagnostics_middleware(request: Request, call_next: Any) -> Response:
    """Persist request diagnostics and attach diagnostic IDs to responses."""
    diagnostic_id = uuid4().hex[:12]
    request.state.diagnostic_id = diagnostic_id
    started = time.perf_counter()
    request_context = await _request_diagnostics_context(request)

    response: Response
    try:
        response = await call_next(request)
    except Exception as exc:
        logger.exception(
            "request_unhandled_exception",
            diagnostic_id=diagnostic_id,
            method=request.method,
            path=request.url.path,
        )
        response = _error_response(daemon_internal_error(repr(exc)), status_code=500)

    response, payload = await _response_with_diagnostic_id(response, diagnostic_id)
    payload = payload or {}
    core = getattr(request.app.state, "core", None)
    diagnostics = getattr(core, "diagnostics", None)
    if diagnostics is not None:
        event = {
            "diagnostic_id": diagnostic_id,
            "timestamp": diagnostics.timestamp(),
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            "session_id": request_context.get("session_id"),
            "serial": request_context.get("serial"),
            "request": request_context.get("request"),
            "error": payload.get("error"),
        }
        try:
            await diagnostics.record(event)
        except Exception:
            logger.exception(
                "diagnostics_record_failed",
                diagnostic_id=diagnostic_id,
                method=request.method,
                path=request.url.path,
            )
    trace_manager = getattr(core, "trace_manager", None)
    if trace_manager is not None:
        session_id = _trace_session_id(request_context, payload)
        try:
            await trace_manager.record_daemon_exchange(
                session_id=session_id,
                diagnostic_id=diagnostic_id,
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                request_payload=request_context.get("request"),
                response_payload=payload,
            )
        except Exception:
            logger.exception(
                "trace_record_failed",
                diagnostic_id=diagnostic_id,
                method=request.method,
                path=request.url.path,
            )
    return response


def _error_response(error: AgentError, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"status": "error", "error": error.to_dict()},
    )


def _trace_session_id(
    request_context: dict[str, Any],
    response_payload: dict[str, Any],
) -> str | None:
    """Find the session ID that should receive a trace event."""
    session_id = request_context.get("session_id")
    if isinstance(session_id, str):
        return session_id
    payload_session_id = response_payload.get("session_id")
    if isinstance(payload_session_id, str):
        return payload_session_id
    return None


def _bundle_from_dict(ref_dict: dict[str, Any], generation: int) -> LocatorBundle:
    bundle = LocatorBundle.from_dict(ref_dict, generation=generation)
    if not bundle.ancestry_hash:
        bundle.ancestry_hash = md5(bundle.ancestry_path.encode()).hexdigest()[:8]
    return bundle


def _format_file_matches(matches: list[FileMatch]) -> str:
    if not matches:
        return "No matches."
    header = "PATH\tTYPE\tSIZE\tMODE\tUID:GID\tMTIME_EPOCH"
    lines = [header]
    for match in matches:
        lines.append(
            f"{match['path']}\t{match['kind']}\t{match['size_bytes']}\t"
            f"{match['mode']}\t{match['uid']}:{match['gid']}\t{match['mtime_epoch']}"
        )
    return "\n".join(lines)


def _bounds_from_info(info: Any) -> list[int] | None:
    """Extract [left, top, right, bottom] bounds from uiautomator2 metadata."""
    if isinstance(info, dict):
        for nested_key in ("bounds", "visibleBounds", "visible_bounds"):
            nested = info.get(nested_key)
            if nested is not None:
                bounds = _bounds_from_info(nested)
                if bounds:
                    return bounds

        keys = ("left", "top", "right", "bottom")
        if all(key in info for key in keys):
            values = [info[key] for key in keys]
            if all(isinstance(value, (int, float)) for value in values):
                return [int(value) for value in values]

    if (
        isinstance(info, (list, tuple))
        and len(info) == 4
        and all(isinstance(value, (int, float)) for value in info)
    ):
        return [int(value) for value in info]

    return None


def _bounds_are_usable(bounds: list[int] | None) -> bool:
    return (
        bounds is not None and len(bounds) == 4 and bounds[2] > bounds[0] and bounds[3] > bounds[1]
    )


def _screen_bounds_from_info(info: Any) -> list[int] | None:
    if not isinstance(info, dict):
        return None
    width = info.get("displayWidth")
    height = info.get("displayHeight")
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
        return None
    return [0, 0, int(width), int(height)]


async def _resolve_swipe_bounds(
    core: DaemonCore,
    device: Any,
    session_id: str,
    container: str | None,
    generation: int,
) -> tuple[list[int], str | None] | JSONResponse:
    """Resolve the swipe target bounds from screen, ref, or selector."""
    if not container:
        info = await run_device_io(device, lambda: device.info)
        bounds = _screen_bounds_from_info(info)
        if not _bounds_are_usable(bounds):
            return _error_response(
                AgentError(
                    code="ERR_DEVICE_BOUNDS",
                    message="Unable to read device display bounds",
                    context={"info": info},
                    remediation="Verify the device is online and try again.",
                ),
                status_code=500,
            )
        assert bounds is not None
        # Keep a whole-screen gesture off the top and bottom 15%, where status, app and
        # navigation bars sit: across the full height, the default 80% swipe starts in
        # the bottom 10%, on a bottom navigation bar, and never reaches the list above it.
        left, top, right, bottom = bounds
        inset = (bottom - top) * 15 // 100
        return [left, top + inset, right, bottom - inset], None

    try:
        selector = parse_selector(container)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    selector_options = selector.options if isinstance(selector, FallbackSelector) else [selector]
    if any(isinstance(option, CoordsSelector) for option in selector_options):
        return _error_response(
            AgentError(
                code="ERR_INVALID_CONTAINER",
                message="Swipe container cannot be a coordinate selector",
                context={"container": container},
                remediation="Use a ^ref, text/id/desc/class selector, or rich selector variant.",
            ),
            status_code=400,
        )

    missing = not_found_error(container)
    for option in selector_options:
        warning: str | None = None
        if isinstance(option, RefSelector):
            try:
                locator, warning = await _resolve_usable_ref(
                    core, session_id, option.ref, generation
                )
                bounds = (await core.action_executor.locate(device, locator)).bounds
            except AgentError as exc:
                if exc.code not in NO_SUCH_ELEMENT_CODES:
                    return _error_response(exc, status_code=409)
                missing = exc
                continue
        else:
            kwargs = option.to_u2_kwargs()
            element = device(**kwargs)
            match_count = await _selector_match_count(device, element)
            if match_count == 0:
                continue
            if match_count > 1:
                return _error_response(
                    ambiguous_selector_error(_selector_label(kwargs), match_count),
                    status_code=409,
                )
            element_info = await run_device_io(device, getattr, element, "info")
            bounds = _bounds_from_info(element_info)

        if not _bounds_are_usable(bounds):
            return _error_response(
                AgentError(
                    code="ERR_INVALID_CONTAINER_BOUNDS",
                    message=f"Container has no usable bounds: {container}",
                    context={"container": container, "bounds": bounds},
                    remediation="Use a visible container ref or selector from a fresh snapshot.",
                ),
                status_code=400,
            )

        assert bounds is not None
        return bounds, warning

    return _missing_target_response(missing)


def _json_body_from_bytes(body: bytes, content_type: str) -> dict[str, Any] | None:
    """Best-effort JSON body extraction for diagnostics middleware."""
    if "application/json" not in content_type:
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


async def _read_response_body(response: Response) -> bytes:
    """Read a response body whether FastAPI returned a buffered or streamed response."""
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)

    body_iterator = cast(AsyncIterator[bytes] | None, getattr(response, "body_iterator", None))
    if body_iterator is None:
        return b""

    chunks = [chunk async for chunk in body_iterator]
    return b"".join(chunks)


async def _response_with_diagnostic_id(
    response: Response,
    diagnostic_id: str,
) -> tuple[Response, dict[str, Any] | None]:
    """Attach diagnostic metadata to JSON responses and headers."""
    body = await _read_response_body(response)
    content_type = response.headers.get("content-type", response.media_type or "")
    headers = {
        key: value for key, value in response.headers.items() if key.lower() != "content-length"
    }
    headers["x-diagnostic-id"] = diagnostic_id

    payload = _json_body_from_bytes(body, content_type)
    if payload is None:
        return (
            Response(
                content=body,
                status_code=response.status_code,
                headers=headers,
                media_type=response.media_type,
            ),
            None,
        )

    if "diagnostic_id" not in payload:
        payload["diagnostic_id"] = diagnostic_id
    return JSONResponse(status_code=response.status_code, content=payload, headers=headers), payload


async def _request_diagnostics_context(request: Request) -> dict[str, Any]:
    """Extract a small diagnostics context from the incoming request body."""
    context: dict[str, Any] = {}
    if request.method not in {"POST", "PUT", "PATCH"}:
        return context

    content_type = request.headers.get("content-type", "")
    if "application/json" not in content_type:
        return context

    try:
        body = await request.body()
        if not body:
            return context
        payload = json.loads(body)
    except json.JSONDecodeError:
        return context

    if not isinstance(payload, dict):
        return context

    for key in ("session_id", "serial", "ref", "package"):
        if key in payload:
            context[key] = payload[key]
    context["request"] = payload
    return context


async def _resolve_device_target(
    core: DaemonCore, session_id: str | None, serial: str | None
) -> tuple[str, Any, Any] | JSONResponse:
    if session_id:
        session = await core.session_manager.get_session(session_id)
        if not session:
            return _error_response(session_expired_error(session_id), status_code=404)
        serial = session.device_serial

    if not serial:
        return _error_response(
            AgentError(
                code="ERR_TARGET_REQUIRED",
                message="session_id or serial is required",
                context={},
                remediation="Provide --session or --device",
            ),
            status_code=400,
        )

    device = await core.device_manager.get_adb_device(serial)
    if not device:
        return _error_response(device_offline_error(serial), status_code=404)

    info = await core.device_manager.get_device(serial)
    return serial, device, info


def _system_command_failed_error(serial: str, exc: Exception) -> AgentError:
    return AgentError(
        code="ERR_SYSTEM_COMMAND_FAILED",
        message=str(exc),
        context={"serial": serial},
        remediation="Verify the device is online and the Android system service is available.",
    )


def _unavailable_payload(error: AgentError) -> dict[str, Any]:
    return {"status": "unavailable", "error": error.to_dict()}


def _latest_snapshot_summary(
    snapshot: dict[str, Any] | None,
    *,
    ref_limit: int,
) -> dict[str, Any]:
    if not snapshot:
        return {"status": "missing", "available": False}

    raw_elements = snapshot.get("elements")
    elements = raw_elements if isinstance(raw_elements, list) else []
    refs: list[dict[str, Any]] = []
    for raw_element in elements[:ref_limit]:
        if not isinstance(raw_element, dict):
            continue
        refs.append(
            {
                key: raw_element.get(key)
                for key in ("ref", "role", "label", "text", "resource_id", "bounds")
                if raw_element.get(key) is not None
            }
        )

    return {
        "status": "done",
        "available": True,
        "generation": snapshot.get("generation"),
        "context": snapshot.get("context", {}),
        "element_count": len(elements),
        "ref_limit": ref_limit,
        "refs": refs,
    }


async def _current_app_observation(core: DaemonCore, serial: str) -> dict[str, Any]:
    try:
        data = await core.device_manager.app_current(serial)
    except Exception as exc:
        return _unavailable_payload(
            AgentError(
                code="ERR_DEBUG_OBSERVE_APP_UNAVAILABLE",
                message=str(exc),
                context={"serial": serial},
                remediation="Verify the device is online and retry debug observe.",
            )
        )

    return {
        "status": "done",
        "package": data.get("package"),
        "activity": data.get("activity"),
        "component": data.get("component"),
        "line": data.get("line"),
    }


async def _resolve_locator(
    core: DaemonCore,
    session_id: str,
    ref: str,
    current_generation: int,
) -> tuple[LocatorBundle | None, bool]:
    bundle, is_stale = core.ref_resolver.resolve_ref(session_id, ref, current_generation)
    if bundle:
        return bundle, is_stale

    stored = await core.database.get_ref_any_generation(session_id, ref)
    if stored:
        generation, ref_dict = stored
        return _bundle_from_dict(ref_dict, generation), generation < current_generation

    return None, False


async def _current_generation_refs(
    core: DaemonCore,
    session_id: str,
    generation: int,
) -> list[LocatorBundle]:
    """Load the latest generation refs from memory, falling back to SQLite."""
    refs = core.ref_resolver.get_generation_refs(session_id, generation)
    if refs:
        return refs
    stored_refs = await core.database.get_refs_for_generation(session_id, generation)
    return [_bundle_from_dict(ref_dict, generation) for ref_dict in stored_refs]


async def _rebind_stale_locator(
    core: DaemonCore,
    session_id: str,
    locator: LocatorBundle,
    current_generation: int,
) -> LocatorBundle | None:
    """Rebind a stale locator against the newest known snapshot generation."""
    rebound = core.ref_resolver.rebind_locator(session_id, locator, current_generation)
    if rebound:
        return rebound
    current_refs = await _current_generation_refs(core, session_id, current_generation)
    return core.ref_resolver.match_locator(locator, current_refs)


async def _resolve_ref_target(
    core: DaemonCore,
    session_id: str,
    ref: str,
    current_generation: int,
) -> tuple[LocatorBundle | None, str | None]:
    """Resolve a ref and rebind it when a fresher snapshot exists."""
    locator, is_stale = await _resolve_locator(core, session_id, ref, current_generation)
    if not locator:
        return None, None
    if not is_stale:
        return locator, None

    rebound = await _rebind_stale_locator(core, session_id, locator, current_generation)
    if rebound:
        label = f' ("{rebound.label}")' if rebound.label else ""
        warning = (
            f"Used stale ref {ref} as {rebound.ref}{label} of the latest snapshot. "
            "Take a new snapshot for reliable refs."
        )
        return rebound, warning

    return locator, None


# What an action on a ref reports when that ref leads to no element, so a "||" chain moves on.
NO_SUCH_ELEMENT_CODES = {"ERR_NOT_FOUND", "ERR_STALE_REF"}


async def _resolve_usable_ref(
    core: DaemonCore, session_id: str, ref: str, generation: int
) -> tuple[LocatorBundle, str | None]:
    """Resolve a ref to act on, or explain why it cannot be used."""
    locator, warning = await _resolve_ref_target(core, session_id, ref, generation)
    if locator is None:
        raise _unknown_ref_error(ref, generation)
    if warning is None and locator.generation < generation:
        raise stale_ref_error(ref, locator.generation, generation)
    return locator, warning


def _unknown_ref_error(ref: str, generation: int) -> AgentError:
    """Explain a ref that resolves to nothing: only the latest snapshots' refs are kept."""
    issued = ref_generation(ref)
    if issued is not None and issued < generation:
        return stale_ref_error(ref, issued, generation)
    return not_found_error(ref)


def _missing_target_response(error: AgentError) -> JSONResponse:
    return _error_response(error, status_code=409 if error.code == "ERR_STALE_REF" else 404)


async def _wait_target(core: DaemonCore, session_id: str, locator: LocatorBundle) -> LocatorBundle:
    """Return what a wait on a ref watches for.

    Its id alone, if no other element in the snapshot had it: the text of an element that
    stays may change, as on a button that counts down. List rows share an id, so they need all.
    """
    if not locator.resource_id:
        return locator
    peers = await _current_generation_refs(core, session_id, locator.generation)
    if sum(peer.resource_id == locator.resource_id for peer in peers) > 1:
        return locator
    return replace(locator, content_desc=None, text=None, label=None, hint=None)


@app.get("/health")
async def health() -> dict[str, Any]:
    """Health check endpoint with device status."""
    core: DaemonCore = app.state.core
    status = core.health_monitor.get_status()

    # Determine overall status
    devices = status.get("devices", {})
    all_healthy = all(d.get("adb_ok", False) and d.get("u2_ok", False) for d in devices.values())

    sessions = await core.session_manager.list_sessions()

    return {
        "status": "ok" if (all_healthy or not devices) else "degraded",
        "version": __version__,
        "pid": os.getpid(),
        "running": core.is_running,
        "active_sessions": len(sessions),
        "devices": devices,
    }


@app.get("/devices")
async def list_devices() -> dict[str, list[dict[str, str]]]:
    """List connected devices."""
    core: DaemonCore = app.state.core
    devices = await core.device_manager.list_devices()
    return {"devices": devices}


@app.post("/devices/capabilities", response_model=None)
async def device_capabilities(req: DeviceTargetRequest) -> EndpointResponse:
    """Return agent-facing capabilities for a device or session target."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _device, info = resolved
    return core.device_manager.capability_report(
        serial=serial,
        info=info,
        session_id=req.session_id,
    )


@app.post("/devices/animations", response_model=None)
async def set_animations(req: DeviceSettingRequest) -> EndpointResponse:
    """Enable or disable animations on a device."""
    core: DaemonCore = app.state.core
    enabled = req.state.lower() == "on"
    try:
        await core.device_manager.set_animations(req.serial, enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)
    return {"status": "done", "serial": req.serial, "animations": "on" if enabled else "off"}


@app.post("/devices/stay_awake", response_model=None)
async def set_stay_awake(req: DeviceSettingRequest) -> EndpointResponse:
    """Enable or disable stay-awake on a device."""
    core: DaemonCore = app.state.core
    enabled = req.state.lower() == "on"
    try:
        await core.device_manager.set_stay_awake(req.serial, enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)
    return {"status": "done", "serial": req.serial, "stay_awake": "on" if enabled else "off"}


@app.post("/devices/rotation", response_model=None)
async def set_rotation(req: RotationRequest) -> EndpointResponse:
    """Set device rotation."""
    core: DaemonCore = app.state.core

    orientation_map = {
        "portrait": Orientation.PORTRAIT,
        "landscape": Orientation.LANDSCAPE,
        "reverse-portrait": Orientation.REVERSE_PORTRAIT,
        "reverse-landscape": Orientation.REVERSE_LANDSCAPE,
        "auto": Orientation.AUTO,
    }

    orientation = orientation_map.get(req.orientation.lower())
    if not orientation:
        return _error_response(
            AgentError(
                code="ERR_INVALID_ORIENTATION",
                message=f"Invalid orientation: {req.orientation}",
                context={"orientation": req.orientation},
                remediation="Use: portrait, landscape, reverse-portrait, reverse-landscape, or auto",
            ),
            status_code=400,
        )

    try:
        await core.device_manager.set_rotation(req.serial, orientation)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)

    return {"status": "done", "serial": req.serial, "orientation": req.orientation}


@app.post("/devices/wifi", response_model=None)
async def set_wifi(req: WifiRequest) -> EndpointResponse:
    """Enable or disable WiFi."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.set_wifi(req.serial, req.enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)
    return {"status": "done", "serial": req.serial, "wifi": "on" if req.enabled else "off"}


@app.post("/devices/mobile", response_model=None)
async def set_mobile(req: MobileRequest) -> EndpointResponse:
    """Enable or disable mobile data."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.set_mobile(req.serial, req.enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)
    return {"status": "done", "serial": req.serial, "mobile": "on" if req.enabled else "off"}


@app.post("/devices/doze", response_model=None)
async def set_doze(req: DozeRequest) -> EndpointResponse:
    """Force device into or out of doze mode."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.set_doze(req.serial, req.enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)
    return {"status": "done", "serial": req.serial, "doze": "on" if req.enabled else "off"}


@app.post("/system/notifications/open", response_model=None)
async def system_notifications_open(req: DeviceTargetRequest) -> EndpointResponse:
    """Open the notification shade."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.open_notifications(device)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/system/notifications/close", response_model=None)
async def system_notifications_close(req: DeviceTargetRequest) -> EndpointResponse:
    """Close the notification shade."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.close_notifications(device)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/system/quick_settings/open", response_model=None)
async def system_quick_settings_open(req: DeviceTargetRequest) -> EndpointResponse:
    """Open Quick Settings."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.open_quick_settings(device)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/system/permissions/list", response_model=None)
async def system_permissions_list(req: SystemPermissionListRequest) -> EndpointResponse:
    """List requested and granted runtime permissions for a package."""
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.list_permissions(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/system/permissions/grant", response_model=None)
async def system_permissions_grant(req: SystemPermissionRequest) -> EndpointResponse:
    """Grant a runtime permission to a package."""
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.grant_permission(device, req.package, req.permission)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/system/permissions/revoke", response_model=None)
async def system_permissions_revoke(req: SystemPermissionRequest) -> EndpointResponse:
    """Revoke a runtime permission from a package."""
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _ = resolved

    try:
        result = await core.system_manager.revoke_permission(device, req.package, req.permission)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception as exc:
        return _error_response(_system_command_failed_error(serial, exc), status_code=500)
    return {"serial": serial, **result}


@app.post("/sessions/start", response_model=None)
async def session_start(req: SessionStartRequest) -> EndpointResponse:
    """Start a new session on a device."""
    core: DaemonCore = app.state.core
    if not await core.device_manager.refresh(req.device_serial):
        return _error_response(device_offline_error(req.device_serial), status_code=404)

    session = await core.session_manager.create_session(req.device_serial)
    return {
        "status": "done",
        "session_id": session.session_id,
        "device_serial": session.device_serial,
        "generation": session.generation,
    }


@app.post("/sessions/stop", response_model=None)
async def session_stop(req: SessionStopRequest) -> EndpointResponse:
    """Stop a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    cleanup_errors: list[dict[str, str]] = []
    trace: dict[str, Any] | None = None
    debugger_cleaned = False
    try:
        trace = await core.trace_manager.stop_if_active(req.session_id)
    except Exception as exc:
        logger.exception("session_trace_cleanup_failed", session_id=req.session_id)
        cleanup_errors.append({"component": "trace", "reason": str(exc)})

    try:
        adb_device = await core.device_manager.get_adb_device(session.device_serial)
    except Exception as exc:
        logger.exception("session_adb_lookup_failed", session_id=req.session_id)
        cleanup_errors.append({"component": "adb", "reason": str(exc)})
        adb_device = None

    try:
        debugger_cleaned = await core.debug_manager.cleanup_session(req.session_id, adb_device)
    except Exception as exc:
        logger.exception("session_debug_cleanup_failed", session_id=req.session_id)
        cleanup_errors.append({"component": "debugger", "reason": str(exc)})

    if cleanup_errors:
        return _error_response(
            AgentError(
                code="ERR_SESSION_CLEANUP_FAILED",
                message=f"Failed to release all resources for session {req.session_id}",
                context={"session_id": req.session_id, "failures": cleanup_errors},
                remediation="Retry session stop; if it still fails, stop the trace and debugger explicitly.",
            ),
            status_code=500,
        )

    closed = await core.session_manager.close_session(req.session_id)
    if not closed:
        return _error_response(session_expired_error(req.session_id), status_code=404)
    core.ref_resolver.clear_session(req.session_id)
    return {
        "status": "done",
        "debugger_cleaned": debugger_cleaned,
        "trace": trace,
    }


@app.get("/sessions")
async def session_list() -> dict[str, Any]:
    """List active sessions."""
    core: DaemonCore = app.state.core
    sessions = await core.session_manager.list_sessions()
    return {
        "sessions": [
            {
                "session_id": s.session_id,
                "device_serial": s.device_serial,
                "generation": s.generation,
                "created_at": s.created_at.isoformat(),
            }
            for s in sessions
        ]
    }


@app.get("/sessions/{session_id}", response_model=None)
async def session_info(session_id: str) -> EndpointResponse:
    """Get session info."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)
    return {
        "session_id": session.session_id,
        "device_serial": session.device_serial,
        "generation": session.generation,
        "created_at": session.created_at.isoformat(),
    }


@app.post("/trace/start", response_model=None)
async def trace_start(req: TraceStartRequest) -> EndpointResponse:
    """Start recording an agent trace for a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)
    try:
        result = await core.trace_manager.start(req.session_id, label=req.label)
    except AgentError as exc:
        return _error_response(exc, status_code=409)
    return {"status": "done", **result}


@app.post("/trace/stop", response_model=None)
async def trace_stop(req: TraceStopRequest) -> EndpointResponse:
    """Stop recording a session trace and write a zip archive."""
    core: DaemonCore = app.state.core
    try:
        result = await core.trace_manager.stop(req.session_id, output_path=req.output_path)
    except AgentError as exc:
        status_code = 404 if exc.code == "ERR_TRACE_NOT_ACTIVE" else 400
        return _error_response(exc, status_code=status_code)
    return {"status": "done", **result}


@app.get("/trace/status", response_model=None)
async def trace_status(session_id: str | None = None) -> EndpointResponse:
    """List active traces, optionally filtered to one session."""
    core: DaemonCore = app.state.core
    return await core.trace_manager.status(session_id=session_id)


@app.post("/trace/replay", response_model=None)
async def trace_replay(req: TraceReplayRequest) -> EndpointResponse:
    """Return a dry-run replay plan from a trace archive."""
    core: DaemonCore = app.state.core
    try:
        return core.trace_manager.replay_archive(req.path, until_failure=req.until_failure)
    except (FileNotFoundError, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        return _error_response(
            AgentError(
                code="ERR_TRACE_INVALID",
                message=f"Invalid trace archive: {req.path}",
                context={"path": req.path, "reason": str(exc)},
                remediation="Provide a .aea-trace.zip produced by 'trace stop'.",
            ),
            status_code=400,
        )


@app.post("/trace/export", response_model=None)
async def trace_export(req: TraceExportRequest) -> EndpointResponse:
    """Export a trace archive to a human-readable report."""
    core: DaemonCore = app.state.core
    if req.format != "markdown":
        return _error_response(
            AgentError(
                code="ERR_UNSUPPORTED_TRACE_FORMAT",
                message=f"Unsupported trace export format: {req.format}",
                context={"format": req.format},
                remediation="Use format='markdown'.",
            ),
            status_code=400,
        )
    try:
        return core.trace_manager.export_markdown(req.path, output_path=req.output_path)
    except (FileNotFoundError, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        return _error_response(
            AgentError(
                code="ERR_TRACE_INVALID",
                message=f"Invalid trace archive: {req.path}",
                context={"path": req.path, "reason": str(exc)},
                remediation="Provide a .aea-trace.zip produced by 'trace stop'.",
            ),
            status_code=400,
        )


@app.post("/tasks/validate", response_model=None)
async def task_validate(req: TaskValidateRequest) -> EndpointResponse:
    """Validate task structure and daemon request fields without device actions."""
    core: DaemonCore = app.state.core
    try:
        return core.task_manager.validate(req.task)
    except AgentError as exc:
        return _error_response(exc, status_code=400)


@app.post("/tasks/script/validate", response_model=None)
async def task_script_validate(req: TaskScriptValidateRequest) -> EndpointResponse:
    """Parse and validate a human-editable task script without running device actions."""
    core: DaemonCore = app.state.core
    try:
        task = core.task_manager.parse_script(req.script, source_name=req.source_name)
        plan = core.task_manager.validate(task)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    return {"status": "done", "source_name": req.source_name, "task": task, "plan": plan}


@app.post("/tasks/run", response_model=None)
async def task_run(req: TaskRunRequest) -> EndpointResponse:
    """Run a JSON task spec with step-level and task-level verifiers."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)
    try:
        return await core.task_manager.run(
            req.task,
            session_id=req.session_id,
            dispatcher=_dispatch_task_call,
            stop_on_failure=req.stop_on_failure,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)


@app.post("/tasks/script/run", response_model=None)
async def task_script_run(req: TaskScriptRunRequest) -> EndpointResponse:
    """Parse and run a human-editable task script."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)
    try:
        task = core.task_manager.parse_script(req.script, source_name=req.source_name)
        result = await core.task_manager.run(
            task,
            session_id=req.session_id,
            dispatcher=_dispatch_task_call,
            stop_on_failure=req.stop_on_failure,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    return {"source_name": req.source_name, "compiled_task": task, **result}


async def _dispatch_task_call(call: TaskCall) -> dict[str, Any]:
    """Route a normalized task call through existing daemon endpoint handlers."""
    try:
        if call.kind == "action":
            if call.operation == "tap":
                response = await action_tap(ActionRequest(**call.payload))
            elif call.operation == "long_tap":
                response = await action_long_tap(ActionRequest(**call.payload))
            elif call.operation == "set_text":
                response = await action_set_text(SetTextRequest(**call.payload))
            elif call.operation == "clear":
                response = await action_clear(ActionRequest(**call.payload))
            elif call.operation == "back":
                response = await action_back(SessionRequest(**call.payload))
            elif call.operation == "home":
                response = await action_home(SessionRequest(**call.payload))
            elif call.operation == "recents":
                response = await action_recents(SessionRequest(**call.payload))
            elif call.operation == "swipe":
                response = await action_swipe(SwipeRequest(**call.payload))
            else:
                raise _unsupported_task_call(call)
        elif call.kind == "wait":
            if call.operation == "idle":
                response = await wait_idle(WaitIdleRequest(**call.payload))
            elif call.operation == "activity":
                response = await wait_activity(WaitActivityRequest(**call.payload))
            elif call.operation == "text":
                response = await wait_text(WaitTextRequest(**call.payload))
            elif call.operation == "exists":
                response = await wait_exists(WaitSelectorRequest(**call.payload))
            elif call.operation == "gone":
                response = await wait_gone(WaitSelectorRequest(**call.payload))
            else:
                raise _unsupported_task_call(call)
        elif call.kind == "app":
            if call.operation == "launch":
                response = await app_launch(AppLaunchRequest(**call.payload))
            elif call.operation == "force_stop":
                response = await app_force_stop(AppForceStopRequest(**call.payload))
            elif call.operation == "deeplink":
                response = await app_deeplink(AppDeeplinkRequest(**call.payload))
            else:
                raise _unsupported_task_call(call)
        elif call.kind == "ui" and call.operation == "snapshot":
            response = await ui_snapshot(SnapshotRequest(**call.payload))
        else:
            raise _unsupported_task_call(call)
    except AgentError as exc:
        return _agent_error_payload(exc)
    except Exception as exc:
        # The steps before this one have run, and the report must still say so.
        logger.exception("task_step_failed", kind=call.kind, operation=call.operation)
        return _agent_error_payload(task_step_failed_error(call.kind, call.operation, repr(exc)))
    return _task_endpoint_payload(call, response)


def _unsupported_task_call(call: TaskCall) -> AgentError:
    return AgentError(
        code="ERR_TASK_UNSUPPORTED_STEP",
        message=f"Unsupported task call: {call.kind}.{call.operation}",
        context={"kind": call.kind, "operation": call.operation},
        remediation="Run 'task validate' and use a supported task operation.",
    )


def _agent_error_payload(error: AgentError) -> dict[str, Any]:
    return {
        "status": "error",
        "error": {
            "code": error.code,
            "message": error.message,
            "context": error.context,
            "remediation": error.remediation,
        },
    }


def _endpoint_payload(response: EndpointResponse) -> dict[str, Any]:
    if isinstance(response, Response):
        return cast(dict[str, Any], json.loads(bytes(response.body).decode("utf-8")))
    return response


def _task_endpoint_payload(call: TaskCall, response: EndpointResponse) -> dict[str, Any]:
    """Normalize non-JSON task endpoint responses into task result payloads."""
    if (
        call.kind == "ui"
        and call.operation == "snapshot"
        and isinstance(response, Response)
        and response.status_code < 400
        and response.media_type == "application/xml"
    ):
        return {
            "status": "done",
            "mode": "raw",
            "xml": bytes(response.body).decode("utf-8"),
        }
    return _endpoint_payload(response)


@app.post("/expect/idle", response_model=None)
async def expect_idle(req: ExpectIdleRequest) -> EndpointResponse:
    """Assert that the UI becomes idle."""
    response = await wait_idle(
        WaitIdleRequest(session_id=req.session_id, timeout_ms=req.timeout_ms)
    )
    return _expect_wait_response(
        response,
        assertion="idle",
        session_id=req.session_id,
        expected={"timeout_ms": req.timeout_ms},
    )


@app.post("/expect/text", response_model=None)
async def expect_text(req: ExpectTextRequest) -> EndpointResponse:
    """Assert that text appears on screen."""
    response = await wait_text(
        WaitTextRequest(session_id=req.session_id, text=req.text, timeout_ms=req.timeout_ms)
    )
    return _expect_wait_response(
        response,
        assertion="text",
        session_id=req.session_id,
        expected={"text": req.text, "timeout_ms": req.timeout_ms},
    )


@app.post("/expect/activity", response_model=None)
async def expect_activity(req: ExpectActivityRequest) -> EndpointResponse:
    """Assert that the current activity matches a substring."""
    response = await wait_activity(
        WaitActivityRequest(
            session_id=req.session_id,
            activity=req.activity,
            timeout_ms=req.timeout_ms,
        )
    )
    return _expect_wait_response(
        response,
        assertion="activity",
        session_id=req.session_id,
        expected={"activity": req.activity, "timeout_ms": req.timeout_ms},
    )


@app.post("/expect/exists", response_model=None)
async def expect_exists(req: ExpectSelectorRequest) -> EndpointResponse:
    """Assert that an element exists."""
    response = await wait_exists(
        WaitSelectorRequest(
            session_id=req.session_id,
            ref=req.ref,
            selector=req.selector,
            timeout_ms=req.timeout_ms,
        )
    )
    return _expect_wait_response(
        response,
        assertion="exists",
        session_id=req.session_id,
        expected={"ref": req.ref, "selector": req.selector, "timeout_ms": req.timeout_ms},
    )


@app.post("/expect/gone", response_model=None)
async def expect_gone(req: ExpectSelectorRequest) -> EndpointResponse:
    """Assert that an element is gone."""
    response = await wait_gone(
        WaitSelectorRequest(
            session_id=req.session_id,
            ref=req.ref,
            selector=req.selector,
            timeout_ms=req.timeout_ms,
        )
    )
    return _expect_wait_response(
        response,
        assertion="gone",
        session_id=req.session_id,
        expected={"ref": req.ref, "selector": req.selector, "timeout_ms": req.timeout_ms},
    )


@app.post("/expect/current_app", response_model=None)
async def expect_current_app(req: ExpectCurrentAppRequest) -> EndpointResponse:
    """Assert that the foreground app/activity matches expectations."""
    if not req.package and not req.activity:
        return _error_response(
            AgentError(
                code="ERR_EXPECTATION_REQUIRED",
                message="expect current-app requires package or activity",
                context={"session_id": req.session_id},
                remediation="Provide --package, --activity, or both.",
            ),
            status_code=400,
        )
    if req.package:
        try:
            validate_package(req.package)
        except AgentError as exc:
            return _error_response(exc, status_code=400)

    response = await app_current(SessionRequest(session_id=req.session_id))
    payload = _endpoint_payload(response)
    if _should_preserve_upstream_error(response, payload):
        return response
    core: DaemonCore = app.state.core
    return core.expectation_manager.current_app(
        session_id=req.session_id,
        expected_package=req.package,
        expected_activity=req.activity,
        response=payload,
    )


def _expect_wait_response(
    response: EndpointResponse,
    *,
    assertion: str,
    session_id: str,
    expected: dict[str, Any],
) -> EndpointResponse:
    payload = _endpoint_payload(response)
    if _should_preserve_upstream_error(response, payload):
        return response
    core: DaemonCore = app.state.core
    return core.expectation_manager.from_wait_response(
        assertion=assertion,
        session_id=session_id,
        expected=expected,
        response=payload,
    )


def _should_preserve_upstream_error(
    response: EndpointResponse,
    payload: dict[str, Any],
) -> bool:
    if not isinstance(response, Response):
        return False
    if payload.get("status") == "done":
        return False
    error = payload.get("error")
    return not (isinstance(error, dict) and error.get("code") == "ERR_TIMEOUT")


@app.post("/ui/snapshot", response_model=None)
async def ui_snapshot(req: SnapshotRequest) -> EndpointResponse:
    """Take a UI snapshot.

    Modes:
    - compact (default): Interactive elements only, JSON format
    - full: All elements, JSON format
    - raw: Original XML hierarchy string
    """
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    adb_device = await core.device_manager.get_adb_device(session.device_serial)
    if not device or not adb_device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    # Determine if we need compressed hierarchy (compact mode only)
    use_compressed = req.mode == "compact"
    interactive_only = req.mode == "compact"

    try:
        # Raw hierarchy capture does not issue refs, so it must not consume a generation.
        if req.mode == "raw":
            xml = await run_device_io(
                device,
                device.dump_hierarchy,
                compressed=use_compressed,
                pretty=False,
            )
            xml_str = xml if isinstance(xml, str) else xml.decode()
            return Response(content=xml_str, media_type="application/xml")

        async with core.session_manager.snapshot_lock(req.session_id):
            generation = session.generation + 1
            xml = await run_device_io(
                device,
                device.dump_hierarchy,
                compressed=use_compressed,
                pretty=False,
            )
            xml_bytes = xml.encode() if isinstance(xml, str) else xml

            context = await core.context_resolver.resolve(adb_device)
            device_info = await core.device_manager.describe_device(session.device_serial)
            snapshot = core.snapshotter.parse_hierarchy(
                xml_bytes,
                session_id=req.session_id,
                generation=generation,
                device_info=device_info,
                context_info=asdict(context),
                interactive_only=interactive_only,
            )

            snapshot_dict, snapshot_json = snapshot.to_json_payload()
            ref_payloads = snapshot.ref_payloads()

            # Persist all fallible snapshot data before making the generation current.
            await core.database.save_refs(req.session_id, generation, ref_payloads)
            await core.database.cleanup_old_refs(req.session_id, generation)
            committed_generation = await core.session_manager.increment_generation(req.session_id)
            if committed_generation != generation:
                raise RuntimeError(
                    f"Snapshot generation changed from {generation} to {committed_generation}"
                )

            core.ref_resolver.store_refs(req.session_id, generation, ref_payloads)
            await core.session_manager.update_snapshot(
                req.session_id,
                snapshot_dict,
                snapshot_json,
            )

            return snapshot_dict
    except Exception as exc:
        logger.exception("snapshot_failed", session_id=req.session_id)
        return _error_response(
            AgentError(
                code="ERR_SNAPSHOT_FAILED",
                message=str(exc),
                context={"session_id": req.session_id},
                remediation="Verify device is online and try again",
            ),
            status_code=500,
        )


@app.post("/ui/screenshot", response_model=None)
async def ui_screenshot(req: DeviceTargetRequest) -> EndpointResponse:
    """Capture a screenshot."""
    core: DaemonCore = app.state.core
    serial = req.serial
    session_id = req.session_id
    if session_id:
        session = await core.session_manager.get_session(session_id)
        if not session:
            return _error_response(session_expired_error(session_id), status_code=404)
        serial = session.device_serial

    if not serial:
        return _error_response(
            AgentError(
                code="ERR_TARGET_REQUIRED",
                message="session_id or serial is required",
                context={},
                remediation="Provide --session or --device",
            ),
            status_code=400,
        )

    device = await core.device_manager.get_u2_device(serial)
    if not device:
        return _error_response(device_offline_error(serial), status_code=404)

    label = session_id or serial
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
    path = await core.artifact_manager.screenshot(device, safe_label)
    return {"status": "done", "serial": serial, "path": str(path)}


@app.post("/ui/ground", response_model=None)
async def ui_ground(req: VisualGroundingRequest) -> EndpointResponse:
    """Create optional screenshot-to-ref grounding metadata."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    snapshot = await core.session_manager.get_last_snapshot(req.session_id)
    if not snapshot:
        return _error_response(
            AgentError(
                code="ERR_SNAPSHOT_REQUIRED",
                message="Visual grounding requires a latest UI snapshot",
                context={"session_id": req.session_id},
                remediation="Run 'ui snapshot' before 'ui ground'.",
            ),
            status_code=409,
        )

    screenshot_path: Path | None = None
    if req.screenshot:
        device = await core.device_manager.get_u2_device(session.device_serial)
        if not device:
            return _error_response(device_offline_error(session.device_serial), status_code=404)
        screenshot_path = await core.artifact_manager.screenshot(device, req.session_id)

    try:
        return core.visual_grounding_manager.create_grounding(
            session_id=req.session_id,
            snapshot=snapshot,
            screenshot_path=screenshot_path,
            refs=req.refs,
        )
    except AgentError as exc:
        status_code = 404 if exc.code == "ERR_VISUAL_REF_NOT_FOUND" else 400
        return _error_response(exc, status_code=status_code)


@app.post("/actions/tap", response_model=None)
async def action_tap(req: ActionRequest) -> EndpointResponse:
    """Tap an element.

    Supports multiple selector formats:
    - ^ref (e.g., ^g1a1): Use generation-qualified element ref from snapshot
    - text:"..." : Find by text content
    - text-contains:"..." : Find by partial text content
    - text-matches:"..." : Find by text regex
    - id:resource_id : Find by resource ID
    - id-matches:regex : Find by resource ID regex
    - desc:"..." : Find by content description
    - desc-contains:"..." : Find by partial content description
    - desc-matches:"..." : Find by content description regex
    - class:class_name : Find by UI class name
    - coords:x,y : Tap at coordinates directly
    """
    return await _action_with_locator(req, ActionType.TAP)


@app.post("/actions/long_tap", response_model=None)
async def action_long_tap(req: ActionRequest) -> EndpointResponse:
    """Long tap an element."""
    return await _action_with_locator(req, ActionType.LONG_TAP)


@app.post("/actions/set_text", response_model=None)
async def action_set_text(req: SetTextRequest) -> EndpointResponse:
    """Set text on an element."""
    return await _action_with_locator(req, ActionType.SET_TEXT, text=req.text)


@app.post("/actions/clear", response_model=None)
async def action_clear(req: ActionRequest) -> EndpointResponse:
    """Clear text on an element."""
    return await _action_with_locator(req, ActionType.CLEAR)


@app.post("/actions/back", response_model=None)
async def action_back(req: SessionRequest) -> EndpointResponse:
    """Press back button."""
    return await _action_simple(req, ActionType.BACK)


@app.post("/actions/home", response_model=None)
async def action_home(req: SessionRequest) -> EndpointResponse:
    """Press home button."""
    return await _action_simple(req, ActionType.HOME)


@app.post("/actions/recents", response_model=None)
async def action_recents(req: SessionRequest) -> EndpointResponse:
    """Press recents button."""
    return await _action_simple(req, ActionType.RECENTS)


async def _action_simple(req: SessionRequest, action: ActionType) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    result = await core.action_executor.execute(device, action)
    return result.to_dict()


async def _action_with_locator(
    req: ActionRequest | SetTextRequest,
    action: ActionType,
    **kwargs: Any,
) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    try:
        selector = parse_selector(req.ref)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    if isinstance(selector, RefSelector):
        try:
            return await _execute_ref_action(
                core, device, req.session_id, session.generation, selector.ref, action, **kwargs
            )
        except AgentError as exc:
            return _missing_target_response(exc)

    missing = not_found_error(req.ref)
    try:
        for option in selector.options if isinstance(selector, FallbackSelector) else [selector]:
            if isinstance(option, RefSelector):
                try:
                    payload = await _execute_ref_action(
                        core,
                        device,
                        req.session_id,
                        session.generation,
                        option.ref,
                        action,
                        **kwargs,
                    )
                except AgentError as exc:
                    missing = exc
                    continue
                if payload["status"] == "done":
                    return {**payload, "selector": req.ref, "matched_selector": option.ref}
                if payload["error"]["code"] in NO_SUCH_ELEMENT_CODES:
                    continue
                return payload
            matched = await _selector_action_option(
                device,
                option,
                action,
                text=kwargs.get("text", ""),
            )
            if matched:
                payload = {"status": "done", "selector": req.ref}
                if isinstance(selector, FallbackSelector):
                    payload["matched_selector"] = matched
                return payload
    except AgentError as exc:
        return _error_response(exc, status_code=409)
    except Exception as exc:
        return _action_failure_response(action, req.ref, exc)
    return _missing_target_response(missing)


async def _execute_ref_action(
    core: DaemonCore,
    device: Any,
    session_id: str,
    generation: int,
    ref: str,
    action: ActionType,
    **kwargs: Any,
) -> ResponsePayload:
    """Execute one ref action, raising an AgentError only when the ref cannot be used."""
    locator, warning = await _resolve_usable_ref(core, session_id, ref, generation)
    result = await core.action_executor.execute(device, action, locator, **kwargs)
    payload = result.to_dict()
    if warning and payload.get("status") == "done":
        payload["warning"] = warning
    return payload


def _action_failure_response(
    action: ActionType,
    target: str,
    exc: Exception,
) -> JSONResponse:
    """Shape unexpected direct-selector failures like executor-backed action failures."""
    error = AgentError(
        code="ERR_ACTION_FAILED",
        message=str(exc) or type(exc).__name__,
        context={"action": action.value, "target": target},
        remediation="Verify the device is online, take a fresh snapshot, and retry the action.",
    )
    return _error_response(error, status_code=500)


async def _selector_action_option(
    device: Any,
    selector: Selector,
    action: ActionType,
    *,
    text: str = "",
) -> str | None:
    """Execute an action when one non-ref selector option identifies exactly one target."""
    if isinstance(selector, (RefSelector, FallbackSelector)):
        return None
    target: Any
    if isinstance(selector, CoordsSelector):
        label = f"coords:{selector.x},{selector.y}"
        target = CoordinateTarget(device, selector.x, selector.y)
    else:
        kwargs = selector.to_u2_kwargs()
        target = device(**kwargs)
        match_count = await _selector_match_count(device, target)
        if match_count == 0:
            return None
        label = _selector_label(kwargs)
        if match_count > 1:
            raise ambiguous_selector_error(label, match_count)
        if action in {ActionType.SET_TEXT, ActionType.CLEAR}:
            # uiautomator2 taps an element before it types, which would press a button.
            info = await run_device_io(device, getattr, target, "info")
            class_name = info.get("className") or ""
            if not is_text_field(class_name):
                raise not_editable_error(label, class_name)

    if action == ActionType.TAP:
        await run_device_io(device, target.click)
    elif action == ActionType.LONG_TAP:
        await run_device_io(device, target.long_click)
    elif action == ActionType.SET_TEXT:
        await type_text(device, target, text)
    elif action == ActionType.CLEAR:
        await run_device_io(device, target.clear_text)
    else:
        return None
    return label


async def _selector_match_count(device: Any, element: Any) -> int:
    """Return the number of uiautomator2 nodes matched by one selector."""
    return int(await run_device_io(device, lambda: element.count))


def _selector_label(kwargs: dict[str, Any]) -> str:
    return " ".join(f"{key}:{value}" for key, value in kwargs.items())


@app.post("/wait/idle", response_model=None)
async def wait_idle(req: WaitIdleRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    timeout = (req.timeout_ms or 0) / 1000 if req.timeout_ms else None
    result = await core.wait_engine.wait_idle(device, timeout=timeout)
    return result.to_dict()


@app.post("/wait/activity", response_model=None)
async def wait_activity(req: WaitActivityRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    timeout = (req.timeout_ms or 0) / 1000 if req.timeout_ms else None
    result = await core.wait_engine.wait_activity(device, req.activity, timeout=timeout)
    return result.to_dict()


@app.post("/wait/text", response_model=None)
async def wait_text(req: WaitTextRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    timeout = (req.timeout_ms or 0) / 1000 if req.timeout_ms else None
    result = await core.wait_engine.wait_text(device, req.text, timeout=timeout)
    return result.to_dict()


@app.post("/wait/exists", response_model=None)
async def wait_exists(req: WaitSelectorRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    target: Mapping[str, str | bool] | LocatorBundle | None = req.selector
    warning: str | None = None
    if req.ref:
        locator, warning = await _resolve_ref_target(
            core, req.session_id, req.ref, session.generation
        )
        if not locator:
            return _missing_target_response(_unknown_ref_error(req.ref, session.generation))
        target = await _wait_target(core, req.session_id, locator)

    if not target:
        return _error_response(
            AgentError(
                code="ERR_SELECTOR_REQUIRED",
                message="wait exists requires a selector or ^ref",
                context={"session_id": req.session_id},
                remediation="Provide --ref or a selector dict",
            ),
            status_code=400,
        )

    timeout = (req.timeout_ms or 0) / 1000 if req.timeout_ms else None
    result = await core.wait_engine.wait_exists(device, target, timeout=timeout)
    payload = result.to_dict()
    if req.ref and warning:
        payload["warning"] = warning
    return payload


@app.post("/wait/gone", response_model=None)
async def wait_gone(req: WaitSelectorRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    target: Mapping[str, str | bool] | LocatorBundle | None = req.selector
    warning: str | None = None
    if req.ref:
        locator, warning = await _resolve_ref_target(
            core, req.session_id, req.ref, session.generation
        )
        if not locator:
            return _missing_target_response(_unknown_ref_error(req.ref, session.generation))
        target = await _wait_target(core, req.session_id, locator)

    if not target:
        return _error_response(
            AgentError(
                code="ERR_SELECTOR_REQUIRED",
                message="wait gone requires a selector or ^ref",
                context={"session_id": req.session_id},
                remediation="Provide --ref or a selector dict",
            ),
            status_code=400,
        )

    timeout = (req.timeout_ms or 0) / 1000 if req.timeout_ms else None
    result = await core.wait_engine.wait_gone(device, target, timeout=timeout)
    payload = result.to_dict()
    if req.ref and warning:
        payload["warning"] = warning
    return payload


@app.post("/artifacts/save_snapshot", response_model=None)
async def save_snapshot(req: SessionRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    snapshot_json = await core.session_manager.get_last_snapshot_json(req.session_id)
    if not snapshot_json:
        return _error_response(
            AgentError(
                code="ERR_NO_SNAPSHOT",
                message="No snapshot available for this session",
                context={"session_id": req.session_id},
                remediation="Run 'ui snapshot' first",
            ),
            status_code=400,
        )

    path = await core.artifact_manager.save_snapshot(
        snapshot_json, req.session_id, session.generation
    )
    return {"status": "done", "path": str(path)}


@app.post("/artifacts/logs", response_model=None)
async def pull_logs(req: ArtifactLogsRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.follow:
        return _error_response(log_follow_unsupported_error(), status_code=400)

    if req.package:
        try:
            validate_package(req.package)
        except AgentError as exc:
            return _error_response(exc, status_code=400)

    resolved_level = normalize_log_priority(req.level)
    if req.level and resolved_level is None:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LOG_LEVEL",
                message=f"Invalid log level: {req.level}",
                context={"level": req.level},
                remediation=(
                    "Use one of: v,d,i,w,e,f,s or verbose/debug/info/warn/error/fatal/silent"
                ),
            ),
            status_code=400,
        )

    resolved_type = normalize_log_priority(req.log_type)
    if req.log_type and resolved_type is None:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LOG_TYPE",
                message=f"Invalid log type: {req.log_type}",
                context={"log_type": req.log_type},
                remediation=(
                    "Use one of: verbose,debug,info,warn,warning,warnings,error,errors,"
                    "fatal,silent (or v/d/i/w/e/f/s)."
                ),
            ),
            status_code=400,
        )

    if resolved_level and resolved_type and resolved_level != resolved_type:
        return _error_response(
            AgentError(
                code="ERR_CONFLICTING_LOG_FILTERS",
                message="--level and --type resolve to different priorities",
                context={"level": req.level, "log_type": req.log_type},
                remediation="Use one of --level or --type, or make them equivalent.",
            ),
            status_code=400,
        )

    effective_level = resolved_type or resolved_level

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    try:
        path = await core.artifact_manager.pull_logs(
            device,
            req.session_id,
            package=req.package,
            level=effective_level,
            since=req.since,
            follow=req.follow,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    return {"status": "done", "path": str(path)}


@app.post("/artifacts/debug_bundle", response_model=None)
async def debug_bundle(req: SessionRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    snapshot_json = await core.session_manager.get_last_snapshot_json(req.session_id)
    try:
        path = await core.artifact_manager.create_debug_bundle(
            device, req.session_id, snapshot_json
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    return {"status": "done", "path": str(path)}


# Reliability commands


@app.post("/reliability/exit_info", response_model=None)
async def reliability_exit_info(req: ReliabilityExitInfoRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.exit_info(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "output": output,
    }


@app.post("/reliability/bugreport", response_model=None)
async def reliability_bugreport(req: ReliabilityBugreportRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _device, _info = resolved

    try:
        path = await core.reliability_manager.bugreport(serial, filename=req.filename)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "path": str(path)}


@app.post("/reliability/events", response_model=None)
async def reliability_events(req: ReliabilityEventsRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    pattern = req.pattern or DEFAULT_EVENTS_PATTERN
    try:
        result = await core.reliability_manager.logcat_events(device, pattern, req.since)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    output = result.output
    line_count = result.line_count
    if req.package:
        filtered = [line for line in output.splitlines() if req.package in line]
        output = "\n".join(filtered)
        line_count = len(filtered)

    return {
        "status": "done",
        "serial": serial,
        "pattern": pattern,
        "package": req.package,
        "line_count": line_count,
        "total_lines": result.total_lines,
        "output": output,
    }


@app.post("/reliability/profile", response_model=None)
async def reliability_profile(req: ReliabilityProfileRequest) -> EndpointResponse:
    """Collect a bounded performance and reliability profile for a package."""
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        result = await core.reliability_manager.profile(
            device,
            req.package,
            since=req.since,
            include_raw=req.include_raw,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, **result}


@app.post("/reliability/perfetto", response_model=None)
async def reliability_perfetto(req: ReliabilityPerfettoRequest) -> EndpointResponse:
    """Capture a bounded native Perfetto trace artifact."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        result = await core.reliability_manager.perfetto_trace(
            device,
            serial,
            duration_seconds=req.duration_seconds,
            categories=req.categories,
            filename=req.filename,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, **result}


@app.post("/reliability/simpleperf", response_model=None)
async def reliability_simpleperf(req: ReliabilitySimpleperfRequest) -> EndpointResponse:
    """Capture a bounded native simpleperf CPU profile artifact."""
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        result = await core.reliability_manager.simpleperf_record(
            device,
            serial,
            req.package,
            duration_seconds=req.duration_seconds,
            filename=req.filename,
            is_rooted=bool(info and info.is_rooted),
            is_emulator=bool(info and info.is_emulator),
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, **result}


@app.post("/reliability/screenrecord", response_model=None)
async def reliability_screenrecord(req: ReliabilityScreenrecordRequest) -> EndpointResponse:
    """Capture a bounded screen recording artifact."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        result = await core.reliability_manager.screenrecord(
            device,
            serial,
            duration_seconds=req.duration_seconds,
            bit_rate=req.bit_rate,
            filename=req.filename,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, **result}


@app.post("/reliability/dropbox_list", response_model=None)
async def reliability_dropbox_list(req: ReliabilityDropboxListRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.dropbox_list(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "output": output,
    }


@app.post("/reliability/dropbox_print", response_model=None)
async def reliability_dropbox_print(req: ReliabilityDropboxPrintRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.dropbox_print(device, req.tag)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "tag": req.tag, "output": output}


@app.post("/reliability/background", response_model=None)
async def reliability_background(req: ReliabilityBackgroundRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        data = await core.reliability_manager.background_restrictions(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    output = f"RUN_IN_BACKGROUND:\n{data['appops']}\n\nSTANDBY_BUCKET:\n{data['standby_bucket']}"
    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "appops": data["appops"],
        "standby_bucket": data["standby_bucket"],
        "output": output,
    }


@app.post("/reliability/last_anr", response_model=None)
async def reliability_last_anr(req: DeviceTargetRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.last_anr(device)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "output": output}


@app.post("/reliability/jobscheduler", response_model=None)
async def reliability_jobscheduler(req: ReliabilityPackageRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.jobscheduler(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "output": output,
    }


@app.post("/reliability/process", response_model=None)
async def reliability_process(req: ReliabilityPackageRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        data = await core.reliability_manager.process_info(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    output = (
        f"PID: {data['pid']}\n"
        f"OOM_SCORE_ADJ: {data['oom_score_adj']}\n\n"
        f"PS:\n{data['ps']}\n\n"
        f"PROCESS_STATE:\n{data['process_state']}"
    )
    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "pid": data["pid"],
        "oom_score_adj": data["oom_score_adj"],
        "ps": data["ps"],
        "process_state": data["process_state"],
        "output": output,
    }


@app.post("/reliability/meminfo", response_model=None)
async def reliability_meminfo(req: ReliabilityPackageRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.meminfo(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "package": req.package, "output": output}


@app.post("/reliability/gfxinfo", response_model=None)
async def reliability_gfxinfo(req: ReliabilityPackageRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.gfxinfo(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "package": req.package, "output": output}


@app.post("/reliability/compile", response_model=None)
async def reliability_compile(req: ReliabilityCompileRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        output = await core.reliability_manager.compile_package(
            device, req.package, req.mode, is_rooted=bool(info and info.is_rooted)
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "mode": req.mode,
        "output": output,
    }


@app.post("/reliability/always_finish", response_model=None)
async def reliability_always_finish(req: ReliabilityToggleRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    state = req.state.lower()
    if state not in {"on", "off"}:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STATE",
                message=f"Invalid state: {req.state}",
                context={"state": req.state},
                remediation="Use 'on' or 'off'",
            ),
            status_code=400,
        )

    enabled = state == "on"
    try:
        await core.reliability_manager.always_finish_activities(device, enabled)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "enabled": enabled}


@app.post("/reliability/run_as_ls", response_model=None)
async def reliability_run_as_ls(req: ReliabilityRunAsRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.run_as_ls(device, req.package, req.path)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "path": req.path,
        "output": output,
    }


@app.post("/reliability/dumpheap", response_model=None)
async def reliability_dumpheap(req: ReliabilityDumpheapRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        path = await core.reliability_manager.dump_heap(
            device, serial, req.package, keep_remote=req.keep_remote
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "path": str(path),
    }


@app.post("/reliability/sigquit", response_model=None)
async def reliability_sigquit(req: ReliabilitySigquitRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        require_root(bool(info and info.is_rooted), "send SIGQUIT to an app")
    except AgentError as exc:
        return _error_response(exc, status_code=403)

    try:
        pid = await core.reliability_manager.sigquit(device, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "package": req.package, "pid": pid}


@app.post("/reliability/oom_adj", response_model=None)
async def reliability_oom_adj(req: ReliabilityOomAdjRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        require_root(bool(info and info.is_rooted), "set oom_score_adj")
    except AgentError as exc:
        return _error_response(exc, status_code=403)

    try:
        pid = await core.reliability_manager.oom_score_adj(device, req.package, req.score)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "pid": pid,
        "score": req.score,
    }


@app.post("/reliability/trim_memory", response_model=None)
async def reliability_trim_memory(req: ReliabilityTrimMemoryRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    if req.level not in TRIM_LEVELS:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LEVEL",
                message=f"Invalid trim level: {req.level}",
                context={"level": req.level},
                remediation=f"Choose one of: {', '.join(sorted(TRIM_LEVELS))}",
            ),
            status_code=400,
        )

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, _info = resolved

    try:
        output = await core.reliability_manager.trim_memory(device, req.package, req.level)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "level": req.level,
        "output": output,
    }


@app.post("/reliability/pull_anr", response_model=None)
async def reliability_pull_anr(req: DeviceTargetRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        require_root(bool(info and info.is_rooted), "pull /data/anr")
    except AgentError as exc:
        return _error_response(exc, status_code=403)

    try:
        path = await core.reliability_manager.pull_root_dir(device, serial, "/data/anr", "anr")
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "path": str(path)}


@app.post("/reliability/pull_tombstones", response_model=None)
async def reliability_pull_tombstones(req: DeviceTargetRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        require_root(bool(info and info.is_rooted), "pull /data/tombstones")
    except AgentError as exc:
        return _error_response(exc, status_code=403)

    try:
        path = await core.reliability_manager.pull_root_dir(
            device, serial, "/data/tombstones", "tombstones"
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "path": str(path)}


@app.post("/reliability/pull_dropbox", response_model=None)
async def reliability_pull_dropbox(req: DeviceTargetRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        require_root(bool(info and info.is_rooted), "pull /data/system/dropbox")
    except AgentError as exc:
        return _error_response(exc, status_code=403)

    try:
        path = await core.reliability_manager.pull_root_dir(
            device, serial, "/data/system/dropbox", "dropbox"
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "path": str(path)}


@app.post("/files/push", response_model=None)
async def files_push(req: FilePushRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _device, _info = resolved

    try:
        remote = await core.file_manager.push(serial, req.local_path, req.remote_path)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "remote": remote, "path": remote}


@app.post("/files/pull", response_model=None)
async def files_pull(req: FilePullRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _device, _info = resolved

    try:
        path = await core.file_manager.pull(serial, req.remote_path, req.local_path)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "serial": serial, "remote": req.remote_path, "path": str(path)}


@app.post("/files/app_push", response_model=None)
async def files_app_push(req: FileAppPushRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        remote = await core.file_manager.app_push(
            device,
            serial,
            req.package,
            req.local_path,
            req.remote_path,
            use_root=bool(info and info.is_rooted),
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "remote": remote,
        "path": remote,
    }


@app.post("/files/app_pull", response_model=None)
async def files_app_pull(req: FileAppPullRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        path = await core.file_manager.app_pull(
            device,
            serial,
            req.package,
            req.remote_path,
            req.local_path,
            use_root=bool(info and info.is_rooted),
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "remote": req.remote_path,
        "path": str(path),
    }


@app.post("/files/find", response_model=None)
async def files_find(req: FileFindRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        matches = await core.file_manager.find_metadata(
            device,
            req.path,
            req.name,
            req.kind,
            req.max_depth,
            use_root=bool(info and info.is_rooted),
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "path": req.path,
        "name": req.name,
        "kind": req.kind,
        "max_depth": req.max_depth,
        "count": len(matches),
        "results": matches,
        "output": _format_file_matches(matches),
    }


@app.post("/files/list", response_model=None)
async def files_list(req: FileListRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, device, info = resolved

    try:
        matches = await core.file_manager.list_metadata(
            device,
            req.path,
            req.kind,
            use_root=bool(info and info.is_rooted),
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {
        "status": "done",
        "serial": serial,
        "path": req.path,
        "kind": req.kind,
        "count": len(matches),
        "results": matches,
        "output": _format_file_matches(matches),
    }


@app.post("/app/current", response_model=None)
async def app_current(req: SessionRequest) -> EndpointResponse:
    """Get current foreground app/activity."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        data = await core.device_manager.app_current(session.device_serial)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    output = data.get("line") or "No foreground activity found."
    return {
        "status": "done",
        "session_id": req.session_id,
        "package": data.get("package"),
        "activity": data.get("activity"),
        "component": data.get("component"),
        "line": data.get("line"),
        "output": output,
    }


@app.post("/app/task_stack", response_model=None)
async def app_task_stack(req: SessionRequest) -> EndpointResponse:
    """Get activity task stack."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        output = await core.device_manager.app_task_stack(session.device_serial)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {"status": "done", "session_id": req.session_id, "output": output}


@app.post("/app/resolve_intent", response_model=None)
async def app_resolve_intent(req: AppResolveIntentRequest) -> EndpointResponse:
    """Resolve an intent target without launching it."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.data_uri:
        try:
            validate_uri(req.data_uri)
        except AgentError as e:
            return _error_response(e, status_code=400)
    if req.package:
        try:
            validate_package(req.package)
        except AgentError as e:
            return _error_response(e, status_code=400)

    try:
        result = await core.device_manager.app_resolve_intent(
            session.device_serial,
            action=req.action,
            data_uri=req.data_uri,
            component=req.component,
            package=req.package,
        )
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {
        "status": "done",
        "session_id": req.session_id,
        "action": req.action,
        "data_uri": req.data_uri,
        "component": req.component,
        "package": req.package,
        "resolved_component": result.component,
        "resolved": result.component is not None,
        "output": result.output,
    }


@app.post("/app/list", response_model=None)
async def app_list(req: AppListRequest) -> EndpointResponse:
    """List installed packages."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _, _ = resolved

    scope_raw = req.scope.strip().lower()
    scope_map = {
        "all": "all",
        "system": "system",
        "third-party": "third-party",
        "third_party": "third-party",
        "thirdparty": "third-party",
        "user": "third-party",
    }
    scope = scope_map.get(scope_raw)
    if not scope:
        return _error_response(
            AgentError(
                code="ERR_INVALID_PACKAGE_SCOPE",
                message=f"Invalid package scope: {req.scope}",
                context={"scope": req.scope},
                remediation="Use: all, system, or third-party",
            ),
            status_code=400,
        )

    try:
        packages = await core.device_manager.list_packages(serial, scope=scope)
    except ValueError as exc:
        return _error_response(
            AgentError(
                code="ERR_INVALID_PACKAGE_SCOPE",
                message=str(exc),
                context={"scope": req.scope},
                remediation="Use: all, system, or third-party",
            ),
            status_code=400,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(serial), status_code=404)

    output = "\n".join(packages) if packages else "No packages found."
    return {
        "status": "done",
        "serial": serial,
        "scope": scope,
        "count": len(packages),
        "packages": packages,
        "output": output,
    }


@app.post("/app/install", response_model=None)
async def app_install(req: AppInstallRequest) -> EndpointResponse:
    """Install an APK on a device."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _, _ = resolved

    try:
        output = await core.device_manager.app_install(
            serial,
            req.apk_path,
            replace=req.replace,
            grant_permissions=req.grant_permissions,
            allow_downgrade=req.allow_downgrade,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(serial), status_code=404)

    return {
        "status": "done",
        "serial": serial,
        "apk_path": req.apk_path,
        "replace": req.replace,
        "grant_permissions": req.grant_permissions,
        "allow_downgrade": req.allow_downgrade,
        "output": output,
    }


@app.post("/app/uninstall", response_model=None)
async def app_uninstall(req: AppUninstallRequest) -> EndpointResponse:
    """Uninstall a package from a device."""
    core: DaemonCore = app.state.core
    resolved = await _resolve_device_target(core, req.session_id, req.serial)
    if isinstance(resolved, JSONResponse):
        return resolved
    serial, _, _ = resolved

    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    try:
        output = await core.device_manager.app_uninstall(
            serial,
            req.package,
            keep_data=req.keep_data,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(serial), status_code=404)

    return {
        "status": "done",
        "serial": serial,
        "package": req.package,
        "keep_data": req.keep_data,
        "output": output,
    }


@app.post("/app/reset", response_model=None)
async def app_reset(req: AppResetRequest) -> EndpointResponse:
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        validate_package(req.package)
    except AgentError as e:
        return _error_response(e, status_code=400)

    try:
        await core.device_manager.app_reset(session.device_serial, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {"status": "done", "package": req.package}


@app.post("/app/launch", response_model=None)
async def app_launch(req: AppLaunchRequest) -> EndpointResponse:
    """Launch an app."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        validate_package(req.package)
    except AgentError as e:
        return _error_response(e, status_code=400)

    try:
        activity = await core.device_manager.app_launch(
            session.device_serial,
            req.package,
            req.activity,
            wait_for_debugger=req.wait_debugger,
        )
    except AgentError as e:
        return _error_response(e, status_code=500)
    except Exception as e:
        return _error_response(
            AgentError(
                code="ERR_LAUNCH_FAILED",
                message=str(e),
                context={"package": req.package},
                remediation="Verify package is installed and has a launchable activity",
            ),
            status_code=500,
        )

    return {
        "status": "done",
        "package": req.package,
        "activity": activity,
        "wait_debugger": req.wait_debugger,
    }


@app.post("/app/force_stop", response_model=None)
async def app_force_stop(req: AppForceStopRequest) -> EndpointResponse:
    """Force stop an app."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        validate_package(req.package)
    except AgentError as e:
        return _error_response(e, status_code=400)

    try:
        await core.device_manager.app_force_stop(session.device_serial, req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {"status": "done", "package": req.package}


@app.post("/app/deeplink", response_model=None)
async def app_deeplink(req: AppDeeplinkRequest) -> EndpointResponse:
    """Open a deeplink URI."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        validate_uri(req.uri)
    except AgentError as e:
        return _error_response(e, status_code=400)

    try:
        await core.device_manager.app_deeplink(
            session.device_serial, req.uri, wait_for_debugger=req.wait_debugger
        )
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {"status": "done", "uri": req.uri, "wait_debugger": req.wait_debugger}


@app.post("/app/intent", response_model=None)
async def app_intent(req: AppIntentRequest) -> EndpointResponse:
    """Start an explicit or implicit intent."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.data_uri:
        try:
            validate_uri(req.data_uri)
        except AgentError as e:
            return _error_response(e, status_code=400)
    if req.package:
        try:
            validate_package(req.package)
        except AgentError as e:
            return _error_response(e, status_code=400)

    try:
        await core.device_manager.app_start_intent(
            session.device_serial,
            action=req.action,
            data_uri=req.data_uri,
            component=req.component,
            package=req.package,
            wait_for_debugger=req.wait_debugger,
        )
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    return {
        "status": "done",
        "action": req.action,
        "data_uri": req.data_uri,
        "component": req.component,
        "package": req.package,
        "wait_debugger": req.wait_debugger,
    }


@app.post("/emulator/snapshot_save", response_model=None)
async def emulator_snapshot_save(req: EmulatorSnapshotRequest) -> EndpointResponse:
    """Save emulator snapshot."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.emulator_snapshot_save(req.serial, req.name)
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)

    return {"status": "done", "serial": req.serial, "snapshot": req.name}


@app.get("/emulator/avds", response_model=None)
async def emulator_list_avds() -> EndpointResponse:
    """List Android Virtual Devices visible to the emulator CLI."""
    core: DaemonCore = app.state.core
    try:
        avds = await core.device_manager.emulator_list_avds()
    except AgentError as e:
        return _error_response(e, status_code=400)

    output = "\n".join(avds) if avds else "No AVDs found."
    return {"status": "done", "count": len(avds), "avds": avds, "output": output}


@app.post("/emulator/start", response_model=None)
async def emulator_start(req: EmulatorStartRequest) -> EndpointResponse:
    """Start an emulator instance from an AVD."""
    core: DaemonCore = app.state.core
    try:
        result = await core.device_manager.emulator_start(
            req.avd_name,
            snapshot=req.snapshot,
            wipe_data=req.wipe_data,
            cold_boot=req.cold_boot,
            no_snapshot_save=req.no_snapshot_save,
            read_only=req.read_only,
            no_window=req.no_window,
            port=req.port,
            wait_boot=req.wait_boot,
        )
    except AgentError as e:
        return _error_response(e, status_code=400)

    serial = result.get("serial")
    if serial:
        output = f"Started AVD '{req.avd_name}' as {serial}"
    else:
        output = f"Started AVD '{req.avd_name}' (pid {result['pid']})"
    return {"status": "done", "output": output, **result}


@app.post("/emulator/stop", response_model=None)
async def emulator_stop(req: EmulatorStopRequest) -> EndpointResponse:
    """Stop a running emulator instance."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.emulator_stop(req.serial)
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)

    return {"status": "done", "serial": req.serial, "output": f"Stopped {req.serial}"}


@app.post("/emulator/snapshot_restore", response_model=None)
async def emulator_snapshot_restore(req: EmulatorSnapshotRestoreRequest) -> EndpointResponse:
    """Restore emulator snapshot."""
    core: DaemonCore = app.state.core
    try:
        await core.device_manager.emulator_snapshot_restore(
            req.serial,
            req.name,
            restart=req.restart,
        )
    except AgentError as e:
        return _error_response(e, status_code=400)
    except Exception:
        return _error_response(device_offline_error(req.serial), status_code=404)

    return {
        "status": "done",
        "serial": req.serial,
        "snapshot": req.name,
        "restart": req.restart,
    }


# Debug commands


@app.post("/debug/ping", response_model=None)
async def debug_ping(req: DebugPingRequest) -> EndpointResponse:
    """Ping the JDI Bridge to verify it starts and responds."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        result = await core.debug_manager.ping(req.session_id)
    except AgentError as exc:
        return _error_response(exc, status_code=500)

    return {"status": "done", "session_id": req.session_id, "bridge": result}


@app.post("/debug/attach", response_model=None)
async def debug_attach(req: DebugAttachRequest) -> EndpointResponse:
    """Attach the debugger to a running app's JVM via JDWP."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        validate_package(req.package)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    adb_device = await core.device_manager.get_adb_device(session.device_serial)
    if not adb_device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    try:
        result = await core.debug_manager.attach(
            session_id=req.session_id,
            device_serial=session.device_serial,
            package=req.package,
            adb_device=adb_device,
            process_name=req.process,
            keep_suspended=req.keep_suspended,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/detach", response_model=None)
async def debug_detach(req: DebugDetachRequest) -> EndpointResponse:
    """Detach the debugger from a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    adb_device = await core.device_manager.get_adb_device(session.device_serial)
    if not adb_device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    try:
        result = await core.debug_manager.detach(
            session_id=req.session_id,
            adb_device=adb_device,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.get("/debug/status/{session_id}", response_model=None)
async def debug_status(session_id: str) -> EndpointResponse:
    """Get the debug session status."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    result = await core.debug_manager.status(session_id)
    return {"status": "done", **result}


@app.get("/debug/status", response_model=None)
async def debug_status_query(session_id: str) -> EndpointResponse:
    """Get debug status using query string style: /debug/status?session_id=..."""
    return await debug_status(session_id)


@app.post("/debug/observe", response_model=None)
async def debug_observe(req: DebugObserveRequest) -> EndpointResponse:
    """Return a fused app/UI/debug observation for agent planning."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.include_stack and not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    if req.max_frames <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_MAX_FRAMES",
                message=f"Invalid max_frames: {req.max_frames}",
                context={"max_frames": req.max_frames},
                remediation="Use a positive max frame count, for example --max-frames 8.",
            ),
            status_code=400,
        )

    if req.event_limit <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LIMIT",
                message=f"Invalid event_limit: {req.event_limit}",
                context={"event_limit": req.event_limit},
                remediation="Use a positive event limit.",
            ),
            status_code=400,
        )

    if req.logpoint_limit <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LIMIT",
                message=f"Invalid logpoint_limit: {req.logpoint_limit}",
                context={"logpoint_limit": req.logpoint_limit},
                remediation="Use a positive logpoint limit.",
            ),
            status_code=400,
        )

    if req.ref_limit < 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LIMIT",
                message=f"Invalid ref_limit: {req.ref_limit}",
                context={"ref_limit": req.ref_limit},
                remediation="Use zero or a positive ref limit.",
            ),
            status_code=400,
        )

    debug_state = await core.debug_manager.status(req.session_id)
    debug_status_value = str(debug_state.get("status", "unknown"))
    snapshot = await core.session_manager.get_last_snapshot(req.session_id)

    payload: dict[str, Any] = {
        "status": "done",
        "session_id": req.session_id,
        "device_serial": session.device_serial,
        "app": await _current_app_observation(core, session.device_serial),
        "snapshot": _latest_snapshot_summary(snapshot, ref_limit=req.ref_limit),
        "debug": debug_state,
    }

    if req.include_events:
        if debug_status_value == "not_attached":
            payload["events"] = {"status": "skipped", "reason": "debugger_not_attached"}
        else:
            try:
                payload["events"] = await core.debug_manager.peek_events(
                    req.session_id,
                    drain=req.drain_events,
                    limit=req.event_limit,
                )
            except AgentError as exc:
                payload["events"] = _unavailable_payload(exc)

    if req.include_logpoints:
        if debug_status_value == "not_attached":
            payload["logpoints"] = {"status": "skipped", "reason": "debugger_not_attached"}
        else:
            try:
                payload["logpoints"] = await core.debug_manager.list_logpoint_hits(
                    req.session_id,
                    limit=req.logpoint_limit,
                )
            except AgentError as exc:
                payload["logpoints"] = _unavailable_payload(exc)

    if req.include_stack:
        if debug_status_value != "attached":
            payload["stack"] = {
                "status": "skipped",
                "reason": f"debugger_{debug_status_value}",
            }
        else:
            try:
                payload["stack"] = await core.debug_manager.stack_trace(
                    session_id=req.session_id,
                    thread_name=req.thread,
                    max_frames=req.max_frames,
                )
            except AgentError as exc:
                payload["stack"] = _unavailable_payload(exc)

    return payload


@app.post("/debug/breakpoint/set", response_model=None)
async def debug_breakpoint_set(req: DebugBreakpointSetRequest) -> EndpointResponse:
    """Set a debugger breakpoint by class pattern and source line."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.line <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LINE",
                message=f"Invalid line number: {req.line}",
                context={"line": req.line},
                remediation="Use a positive 1-based source line.",
            ),
            status_code=400,
        )

    if req.capture_stack and not req.log_message:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STACK_CAPTURE",
                message="Stack capture requires a non-suspending logpoint",
                remediation="Set --log-message when using --capture-stack.",
            ),
            status_code=400,
        )

    if req.stack_max_frames <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STACK_MAX_FRAMES",
                message=f"Invalid stack_max_frames: {req.stack_max_frames}",
                context={"stack_max_frames": req.stack_max_frames},
                remediation="Use a positive frame limit, for example --stack-max-frames 8.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.set_breakpoint(
            session_id=req.session_id,
            class_pattern=req.class_pattern,
            line=req.line,
            condition=req.condition,
            log_message=req.log_message,
            capture_stack=req.capture_stack,
            stack_max_frames=req.stack_max_frames,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/breakpoint/remove", response_model=None)
async def debug_breakpoint_remove(req: DebugBreakpointRemoveRequest) -> EndpointResponse:
    """Remove a debugger breakpoint by ID."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.breakpoint_id <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_BREAKPOINT_ID",
                message=f"Invalid breakpoint id: {req.breakpoint_id}",
                context={"breakpoint_id": req.breakpoint_id},
                remediation="Use a positive breakpoint id from 'debug break list'.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.remove_breakpoint(
            session_id=req.session_id,
            breakpoint_id=req.breakpoint_id,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.get("/debug/breakpoints", response_model=None)
async def debug_breakpoint_list(session_id: str) -> EndpointResponse:
    """List active debugger breakpoints for a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    try:
        result = await core.debug_manager.list_breakpoints(session_id)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "session_id": session_id, **result}


@app.get("/debug/threads", response_model=None)
async def debug_threads(
    session_id: str,
    include_daemon: bool = False,
    max_threads: int | None = None,
) -> EndpointResponse:
    """List debugger-visible VM threads with bounded output."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    resolved_max_threads = (
        max_threads if max_threads is not None else (100 if include_daemon else 20)
    )
    if resolved_max_threads <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_MAX_THREADS",
                message=f"Invalid max_threads: {resolved_max_threads}",
                context={"max_threads": resolved_max_threads},
                remediation="Use a positive max_threads value.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.list_threads(
            session_id,
            include_daemon=include_daemon,
            max_threads=resolved_max_threads,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "session_id": session_id, **result}


@app.get("/debug/events", response_model=None)
async def debug_events(session_id: str) -> EndpointResponse:
    """Drain and return queued debugger events for a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    try:
        result = await core.debug_manager.drain_events(session_id)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.get("/debug/logpoint_hits", response_model=None)
async def debug_logpoint_hits(
    session_id: str,
    breakpoint_id: int | None = None,
    limit: int = 100,
    since_timestamp_ms: str | int | None = None,
) -> EndpointResponse:
    """Return buffered non-suspending breakpoint hits for a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    if breakpoint_id is not None and breakpoint_id <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_BREAKPOINT_ID",
                message=f"Invalid breakpoint id: {breakpoint_id}",
                context={"breakpoint_id": breakpoint_id},
                remediation="Use a positive breakpoint id from 'debug break list'.",
            ),
            status_code=400,
        )

    if limit <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_LIMIT",
                message=f"Invalid limit: {limit}",
                context={"limit": limit},
                remediation="Use a positive limit, for example --limit 100.",
            ),
            status_code=400,
        )

    try:
        parsed_since = parse_datetime(since_timestamp_ms)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    try:
        result = await core.debug_manager.list_logpoint_hits(
            session_id,
            breakpoint_id=breakpoint_id,
            limit=limit,
            since_timestamp_ms=parsed_since,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/step_over", response_model=None)
async def debug_step_over(req: DebugStepRequest) -> EndpointResponse:
    """Step over on a debugger thread and return stopped state atomically."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.timeout_seconds <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STEP_TIMEOUT",
                message=f"Invalid step timeout: {req.timeout_seconds}",
                context={"timeout_seconds": req.timeout_seconds},
                remediation="Use a positive timeout (seconds), for example --timeout-seconds 10.",
            ),
            status_code=400,
        )

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.step_over(
            session_id=req.session_id,
            thread_name=req.thread,
            timeout_seconds=req.timeout_seconds,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/step_into", response_model=None)
async def debug_step_into(req: DebugStepRequest) -> EndpointResponse:
    """Step into on a debugger thread and return stopped state atomically."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.timeout_seconds <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STEP_TIMEOUT",
                message=f"Invalid step timeout: {req.timeout_seconds}",
                context={"timeout_seconds": req.timeout_seconds},
                remediation="Use a positive timeout (seconds), for example --timeout-seconds 10.",
            ),
            status_code=400,
        )

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.step_into(
            session_id=req.session_id,
            thread_name=req.thread,
            timeout_seconds=req.timeout_seconds,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/step_out", response_model=None)
async def debug_step_out(req: DebugStepRequest) -> EndpointResponse:
    """Step out on a debugger thread and return stopped state atomically."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.timeout_seconds <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_STEP_TIMEOUT",
                message=f"Invalid step timeout: {req.timeout_seconds}",
                context={"timeout_seconds": req.timeout_seconds},
                remediation="Use a positive timeout (seconds), for example --timeout-seconds 10.",
            ),
            status_code=400,
        )

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.step_out(
            session_id=req.session_id,
            thread_name=req.thread,
            timeout_seconds=req.timeout_seconds,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/resume", response_model=None)
async def debug_resume(req: DebugResumeRequest) -> EndpointResponse:
    """Resume one debugger thread or the whole VM."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.thread is not None and not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name or omit --thread to resume all threads.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.resume(
            session_id=req.session_id,
            thread_name=req.thread,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/stack", response_model=None)
async def debug_stack(req: DebugStackRequest) -> EndpointResponse:
    """Return stack trace for a debugger thread."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    if req.max_frames <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_MAX_FRAMES",
                message=f"Invalid max_frames: {req.max_frames}",
                context={"max_frames": req.max_frames},
                remediation="Use a positive max frame count, for example --max-frames 10.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.stack_trace(
            session_id=req.session_id,
            thread_name=req.thread,
            max_frames=req.max_frames,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/inspect", response_model=None)
async def debug_inspect(req: DebugInspectRequest) -> EndpointResponse:
    """Inspect a variable path in a debugger frame."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    if req.frame < 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_FRAME_INDEX",
                message=f"Invalid frame index: {req.frame}",
                context={"frame": req.frame},
                remediation="Use a zero-based frame index (0 for the top frame).",
            ),
            status_code=400,
        )

    if req.depth <= 0 or req.depth > 3:
        return _error_response(
            AgentError(
                code="ERR_INVALID_DEPTH",
                message=f"Invalid depth: {req.depth}",
                context={"depth": req.depth},
                remediation="Use a depth between 1 and 3.",
            ),
            status_code=400,
        )

    if not req.variable_path.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_VARIABLE_PATH",
                message="Invalid variable path: empty",
                remediation="Provide a variable path such as savedInstanceState or user.profile.name.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.inspect_variable(
            session_id=req.session_id,
            variable_path=req.variable_path,
            thread_name=req.thread,
            frame_index=req.frame,
            depth=req.depth,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/eval", response_model=None)
async def debug_eval(req: DebugEvalRequest) -> EndpointResponse:
    """Evaluate a constrained expression in a debugger frame."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if not req.thread.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_THREAD",
                message="Invalid thread name: empty",
                remediation="Provide a non-empty thread name, for example --thread main.",
            ),
            status_code=400,
        )

    if req.frame < 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_FRAME_INDEX",
                message=f"Invalid frame index: {req.frame}",
                context={"frame": req.frame},
                remediation="Use a zero-based frame index (0 for the top frame).",
            ),
            status_code=400,
        )

    if not req.expression.strip():
        return _error_response(
            AgentError(
                code="ERR_INVALID_EXPRESSION",
                message="Invalid expression: empty",
                remediation="Use field access (a.b.c) or toString() (a.toString()).",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.evaluate(
            session_id=req.session_id,
            expression=req.expression,
            thread_name=req.thread,
            frame_index=req.frame,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/mapping/load", response_model=None)
async def debug_mapping_load(req: DebugMappingLoadRequest) -> EndpointResponse:
    """Load a ProGuard/R8 mapping file for a debug session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    path = req.path.strip()
    if not path:
        return _error_response(
            AgentError(
                code="ERR_INVALID_MAPPING_PATH",
                message="Invalid mapping path: empty",
                remediation="Provide a readable mapping.txt path.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.load_mapping(
            session_id=req.session_id,
            path=path,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/mapping/clear", response_model=None)
async def debug_mapping_clear(req: DebugMappingClearRequest) -> EndpointResponse:
    """Clear the loaded ProGuard/R8 mapping for a debug session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    try:
        result = await core.debug_manager.clear_mapping(session_id=req.session_id)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/exception_breakpoint/set", response_model=None)
async def debug_exception_breakpoint_set(
    req: DebugExceptionBreakpointSetRequest,
) -> EndpointResponse:
    """Set an exception breakpoint for a debug session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if not req.caught and not req.uncaught:
        return _error_response(
            AgentError(
                code="ERR_INVALID_EXCEPTION_BREAKPOINT",
                message="At least one of caught or uncaught must be true",
                remediation="Set --caught and/or --uncaught flag.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.set_exception_breakpoint(
            session_id=req.session_id,
            class_pattern=req.class_pattern,
            caught=req.caught,
            uncaught=req.uncaught,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.post("/debug/exception_breakpoint/remove", response_model=None)
async def debug_exception_breakpoint_remove(
    req: DebugExceptionBreakpointRemoveRequest,
) -> EndpointResponse:
    """Remove an exception breakpoint by ID."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    if req.breakpoint_id <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_BREAKPOINT_ID",
                message=f"Invalid breakpoint id: {req.breakpoint_id}",
                context={"breakpoint_id": req.breakpoint_id},
                remediation="Use a positive breakpoint id from 'debug break-exception list'.",
            ),
            status_code=400,
        )

    try:
        result = await core.debug_manager.remove_exception_breakpoint(
            session_id=req.session_id,
            breakpoint_id=req.breakpoint_id,
        )
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", **result}


@app.get("/debug/exception_breakpoints", response_model=None)
async def debug_exception_breakpoint_list(session_id: str) -> EndpointResponse:
    """List active exception breakpoints for a session."""
    core: DaemonCore = app.state.core
    session = await core.session_manager.get_session(session_id)
    if not session:
        return _error_response(session_expired_error(session_id), status_code=404)

    try:
        result = await core.debug_manager.list_exception_breakpoints(session_id)
    except AgentError as exc:
        return _error_response(exc, status_code=400)

    return {"status": "done", "session_id": session_id, **result}


@app.post("/actions/swipe", response_model=None)
async def action_swipe(req: SwipeRequest) -> EndpointResponse:
    """Perform swipe action."""
    core: DaemonCore = app.state.core

    try:
        direction = SwipeDirection(req.direction)
    except ValueError:
        return _error_response(
            AgentError(
                code="ERR_INVALID_DIRECTION",
                message=f"Invalid direction: {req.direction}",
                context={"direction": req.direction},
                remediation="Use up, down, left, or right",
            ),
            status_code=400,
        )

    if not math.isfinite(req.distance) or req.distance <= 0 or req.distance > 1:
        return _error_response(
            AgentError(
                code="ERR_INVALID_DISTANCE",
                message=f"Invalid swipe distance: {req.distance}",
                context={
                    "distance": req.distance if math.isfinite(req.distance) else str(req.distance)
                },
                remediation="Use a finite distance greater than 0 and less than or equal to 1.",
            ),
            status_code=400,
        )

    if req.duration_ms <= 0:
        return _error_response(
            AgentError(
                code="ERR_INVALID_DURATION",
                message=f"Invalid swipe duration: {req.duration_ms}",
                context={"duration_ms": req.duration_ms},
                remediation="Use a positive duration in milliseconds.",
            ),
            status_code=400,
        )

    session = await core.session_manager.get_session(req.session_id)
    if not session:
        return _error_response(session_expired_error(req.session_id), status_code=404)

    device = await core.device_manager.get_u2_device(session.device_serial)
    if not device:
        return _error_response(device_offline_error(session.device_serial), status_code=404)

    bounds_result = await _resolve_swipe_bounds(
        core,
        device,
        req.session_id,
        req.container,
        session.generation,
    )
    if isinstance(bounds_result, JSONResponse):
        return bounds_result
    bounds, warning = bounds_result

    start, end = core.action_executor._calculate_swipe_coords(bounds, direction, req.distance)

    await run_device_io(
        device, device.swipe, start[0], start[1], end[0], end[1], req.duration_ms / 1000
    )

    payload: dict[str, Any] = {"status": "done", "direction": req.direction, "bounds": bounds}
    if req.container:
        payload["container"] = req.container
    if warning:
        payload["warning"] = warning
    return payload
