"""Context resolver - Activity, window, IME, and dialog detection."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar, cast

import structlog

from android_emu_agent.device.dumpsys import parse_activity_component
from android_emu_agent.device.io import run_device_io

if TYPE_CHECKING:
    from adbutils import AdbDevice

logger = structlog.get_logger()
T = TypeVar("T")


@dataclass
class UIContext:
    """Current UI context from the device."""

    package: str | None
    activity: str | None
    top_resumed_activity: str | None
    top_window: str | None
    orientation: str
    window_focused: bool
    ime_visible: bool
    ime_package: str | None
    system_dialogs: list[str]


class ContextResolver:
    """Resolves current UI context from device state."""

    async def resolve(self, device: AdbDevice) -> UIContext:
        """Resolve current UI context from device."""
        # Run multiple shell commands in parallel
        results = await asyncio.gather(
            self._get_focused_activity(device),
            self._get_window_info(device),
            self._get_ime_info(device),
            return_exceptions=True,
        )

        activity_info = self._unwrap_result(results[0], default={})
        window_info = self._unwrap_result(results[1], default={})
        ime_info = self._unwrap_result(results[2], default={})

        package = activity_info.get("package") or self._string_or_none(window_info.get("package"))
        activity = activity_info.get("activity") or self._string_or_none(
            window_info.get("activity")
        )

        return UIContext(
            package=package,
            activity=activity,
            top_resumed_activity=activity_info.get("top_resumed"),
            top_window=self._string_or_none(window_info.get("top_window")),
            orientation=self._string_value(window_info.get("orientation"), "PORTRAIT"),
            window_focused=bool(window_info.get("focused", True)),
            ime_visible=bool(ime_info.get("visible", False)),
            ime_package=self._string_or_none(ime_info.get("package")),
            system_dialogs=self._detect_system_dialogs(activity_info, window_info),
        )

    async def _get_focused_activity(self, device: AdbDevice) -> dict[str, str]:
        """Get focused activity info via dumpsys."""

        def _run() -> str:
            return cast(
                str,
                device.shell(
                    "dumpsys activity activities | grep -E "
                    "'topResumedActivity|mResumedActivity|mFocusedActivity|mFocusedApp'"
                ),
            )

        output = await run_device_io(device, _run)
        if not output.strip():
            logger.warning(
                "focused_activity_empty",
                hint="dumpsys returned no recognized resumed or focused activity field",
            )
        result: dict[str, str] = {}

        component = parse_activity_component(output)
        if component is not None:
            package, activity, full = component
            result["top_resumed"] = full
            result["package"] = package
            result["activity"] = activity

        return result

    async def _get_window_info(self, device: AdbDevice) -> dict[str, str | bool]:
        """Get window focus and orientation info."""

        def _run() -> str:
            # "cur=2856x1280" is the size of the display as it is rotated now.
            return cast(
                str, device.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp| cur='")
            )

        output = await run_device_io(device, _run)
        if not output.strip():
            logger.warning(
                "window_info_empty",
                hint="grep returned no match for mCurrentFocus/mFocusedApp/cur — field name may have changed in this Android version",
            )
        result: dict[str, str | bool] = {"focused": True}

        focus_match = re.search(r"mCurrentFocus=Window\{([^}]+)\}", output)
        if focus_match:
            result["top_window"] = focus_match.group(1)

        component = parse_activity_component(output)
        if component is not None:
            package, activity, full = component
            result["package"] = package
            result["activity"] = activity
            result["component"] = full

        size = re.search(r" cur=(\d+)x(\d+)", output)
        landscape = size is not None and int(size[1]) > int(size[2])
        result["orientation"] = "LANDSCAPE" if landscape else "PORTRAIT"

        return result

    async def _get_ime_info(self, device: AdbDevice) -> dict[str, str | bool]:
        """Get IME (keyboard) visibility info."""

        def _run() -> str:
            return cast(str, device.shell("dumpsys input_method | grep -E 'mInputShown|mCurId'"))

        output = await run_device_io(device, _run)
        result: dict[str, str | bool] = {"visible": False}

        if "mInputShown=true" in output:
            result["visible"] = True

        id_match = re.search(r"mCurId=(\S+)", output)
        if id_match:
            result["package"] = id_match.group(1)

        return result

    def _detect_system_dialogs(
        self,
        activity_info: dict[str, str],  # noqa: ARG002
        window_info: dict[str, str | bool],
    ) -> list[str]:
        """Detect common system dialogs."""
        dialogs: list[str] = []
        top_window = str(window_info.get("top_window", ""))

        # Common system dialog patterns
        if "GrantPermissions" in top_window:
            dialogs.append("runtime_permission")
        if "Chooser" in top_window:
            dialogs.append("chooser")
        if "ResolverActivity" in top_window:
            dialogs.append("app_chooser")
        if "Application Not Responding" in top_window:
            dialogs.append("anr")
        if "Application Error" in top_window:
            dialogs.append("crash")

        return dialogs

    @staticmethod
    def _unwrap_result(result: T | BaseException, *, default: T) -> T:
        if isinstance(result, BaseException):
            return default
        return result

    @staticmethod
    def _string_or_none(value: object | None) -> str | None:
        if value is None:
            return None
        return str(value)

    @staticmethod
    def _string_value(value: object | None, fallback: str) -> str:
        if value is None:
            return fallback
        if isinstance(value, bool):
            return fallback
        return str(value)
