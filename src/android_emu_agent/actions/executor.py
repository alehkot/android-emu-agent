"""Action executor - UI action execution with retries and fallbacks."""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

import structlog

from android_emu_agent.device.io import run_device_io
from android_emu_agent.errors import (
    AgentError,
    ambiguous_selector_error,
    not_editable_error,
    not_found_error,
)
from android_emu_agent.ui.ref_resolver import LocatorBundle
from android_emu_agent.ui.snapshotter import ElementNode, find_on_screen

if TYPE_CHECKING:
    import uiautomator2 as u2

logger = structlog.get_logger()


@dataclass
class RetryPolicy:
    """Configurable retry behavior."""

    max_attempts: int = 3
    base_delay_ms: int = 300
    backoff_multiplier: float = 2.0
    max_delay_ms: int = 2000

    def get_delay(self, attempt: int) -> int:
        """Calculate delay for attempt (0-indexed).

        Args:
            attempt: The attempt number (0 for first retry)

        Returns:
            Delay in milliseconds
        """
        delay = self.base_delay_ms * (self.backoff_multiplier**attempt)
        return min(int(delay), self.max_delay_ms)


class ActionType(Enum):
    """Supported action types."""

    TAP = "tap"
    LONG_TAP = "long_tap"
    DOUBLE_TAP = "double_tap"
    SWIPE = "swipe"
    SCROLL = "scroll"
    SET_TEXT = "set_text"
    CLEAR = "clear"
    FOCUS = "focus"
    BACK = "back"
    HOME = "home"
    RECENTS = "recents"


class SwipeDirection(Enum):
    """Swipe direction for scroll/swipe actions."""

    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"


@dataclass
class ActionResult:
    """Result of an action execution."""

    success: bool
    elapsed_ms: float
    error: AgentError | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to JSON response."""
        if self.success:
            return {"status": "done", "elapsed_ms": round(self.elapsed_ms, 2)}
        return {
            "status": "error",
            "elapsed_ms": round(self.elapsed_ms, 2),
            "error": {
                "code": self.error.code if self.error else "UNKNOWN",
                "message": self.error.message if self.error else "Unknown error",
                "remediation": self.error.remediation if self.error else None,
            },
        }


class ActionExecutor:
    """Executes UI actions on device with retry logic."""

    def __init__(self, max_retries: int = 2, retry_delay: float = 0.3) -> None:
        self.max_retries = max_retries
        self.retry_delay = retry_delay

    def _calculate_swipe_coords(
        self,
        bounds: list[int],
        direction: SwipeDirection,
        distance: float,
    ) -> tuple[tuple[int, int], tuple[int, int]]:
        """Calculate start and end coordinates for swipe.

        Args:
            bounds: Container bounds [left, top, right, bottom]
            direction: Swipe direction
            distance: Fraction of container to swipe (0.0-1.0)

        Returns:
            Tuple of (start_coords, end_coords)
        """
        left, top, right, bottom = bounds
        cx = (left + right) // 2
        cy = (top + bottom) // 2
        width = right - left
        height = bottom - top

        offset_x = int(width * distance / 2)
        offset_y = int(height * distance / 2)

        if direction == SwipeDirection.UP:
            return (cx, cy + offset_y), (cx, cy - offset_y)
        elif direction == SwipeDirection.DOWN:
            return (cx, cy - offset_y), (cx, cy + offset_y)
        elif direction == SwipeDirection.LEFT:
            return (cx + offset_x, cy), (cx - offset_x, cy)
        else:  # RIGHT
            return (cx - offset_x, cy), (cx + offset_x, cy)

    async def execute(
        self,
        device: u2.Device,
        action: ActionType,
        locator: LocatorBundle | None = None,
        **kwargs: Any,
    ) -> ActionResult:
        """Execute an action on the device."""
        start = time.monotonic()

        try:
            if action == ActionType.BACK:
                await self._press_back(device)
            elif action == ActionType.HOME:
                await self._press_home(device)
            elif action == ActionType.RECENTS:
                await self._press_recents(device)
            elif locator is None:
                raise AgentError(
                    code="ERR_NO_LOCATOR",
                    message="Action requires a locator",
                    context={},
                    remediation="Provide a valid ^ref or selector",
                )
            elif action == ActionType.TAP:
                await self._tap(device, locator)
            elif action == ActionType.LONG_TAP:
                await self._long_tap(device, locator)
            elif action == ActionType.SET_TEXT:
                await self._set_text(device, locator, kwargs.get("text", ""))
            elif action == ActionType.CLEAR:
                await self._clear(device, locator)
            else:
                raise AgentError(
                    code="ERR_UNSUPPORTED_ACTION",
                    message=f"Action not implemented: {action.value}",
                    context={"action": action.value},
                    remediation="Use a supported action type",
                )

            elapsed = (time.monotonic() - start) * 1000
            logger.info("action_executed", action=action.value, elapsed_ms=round(elapsed, 2))
            return ActionResult(success=True, elapsed_ms=elapsed)

        except AgentError as e:
            elapsed = (time.monotonic() - start) * 1000
            return ActionResult(success=False, elapsed_ms=elapsed, error=e)
        except Exception as e:
            elapsed = (time.monotonic() - start) * 1000
            logger.exception("action_failed", action=action.value)
            return ActionResult(
                success=False,
                elapsed_ms=elapsed,
                error=AgentError(
                    code="ERR_ACTION_FAILED",
                    message=str(e),
                    context={"action": action.value},
                    remediation="Take a new snapshot and retry",
                ),
            )

    async def _tap(self, device: u2.Device, locator: LocatorBundle) -> None:
        """Tap an element where it is now."""
        element = await self.locate(device, locator)
        await run_device_io(device, CoordinateTarget.center_of(device, element).click)

    async def _long_tap(self, device: u2.Device, locator: LocatorBundle) -> None:
        """Long tap an element where it is now."""
        element = await self.locate(device, locator)
        await run_device_io(device, CoordinateTarget.center_of(device, element).long_click)

    async def _set_text(self, device: u2.Device, locator: LocatorBundle, text: str) -> None:
        """Set text on an element."""
        field = await self._find_field(device, locator)
        await type_text(device, field, text)

    async def _clear(self, device: u2.Device, locator: LocatorBundle) -> None:
        """Clear text from an element."""
        field = await self._find_field(device, locator)
        await run_device_io(device, field.clear_text)

    async def _press_back(self, device: u2.Device) -> None:
        """Press back button."""
        await run_device_io(device, device.press, "back")

    async def _press_home(self, device: u2.Device) -> None:
        """Press home button."""
        await run_device_io(device, device.press, "home")

    async def _press_recents(self, device: u2.Device) -> None:
        """Press recents button."""
        await run_device_io(device, device.press, "recent")

    async def locate(self, device: u2.Device, locator: LocatorBundle) -> ElementNode:
        """Find a ref's element on the current screen, or fail if nothing looks like it now."""
        found = await run_device_io(device, find_on_screen, device, locator)
        if len(found) > 1:
            # Look-alikes, such as a "Delete" button in every row, differ only in their place.
            found = [element for element in found if element.bounds == locator.bounds] or found
        if not found:
            raise not_found_error(locator.ref, locator.to_dict())
        if len(found) > 1:
            raise ambiguous_selector_error(locator.ref, len(found))
        return found[0]

    async def _find_field(self, device: u2.Device, locator: LocatorBundle) -> Any:
        """Find a text field, as uiautomator2's own element if a selector can single it out.

        That types without switching the phone's keyboard, which a CoordinateTarget has to do.
        """
        if not locator.editable:
            raise not_editable_error(locator.ref, locator.class_name)
        element = await self.locate(device, locator)
        names = {
            "className": element.class_name,
            "resourceId": element.resource_id,
            "description": element.content_desc,
            "text": element.text,
        }
        field = device(**{key: value for key, value in names.items() if value})
        if int(await run_device_io(device, getattr, field, "count")) == 1:
            return field
        return CoordinateTarget.center_of(device, element)


class CoordinateTarget:
    """A point on the screen that takes the same actions as a uiautomator2 element."""

    def __init__(self, device: u2.Device, x: int, y: int) -> None:
        self._device = device
        self._x = x
        self._y = y

    @classmethod
    def center_of(cls, device: u2.Device, element: ElementNode) -> CoordinateTarget:
        """Aim at the middle of an element."""
        left, top, right, bottom = element.bounds
        return cls(device, (left + right) // 2, (top + bottom) // 2)

    def click(self) -> None:
        """Click at coordinates."""
        self._device.click(self._x, self._y)

    def long_click(self) -> None:
        """Long click at coordinates."""
        self._device.long_click(self._x, self._y)

    def set_text(self, text: str) -> None:
        """Focus the field and replace its text."""
        self._device.click(self._x, self._y)
        with _phone_keyboard_restored(self._device):
            if text:
                self._device.send_keys(text, clear=True)
            else:
                self._device.clear_text()

    def clear_text(self) -> None:
        """Focus the field and clear its text."""
        self.set_text("")


async def type_text(device: u2.Device, field: Any, text: str) -> None:
    """Type into a field, keeping the text out of the error if that fails.

    uiautomator2 repeats the text in its errors, and the daemon stores errors.
    """
    try:
        await run_device_io(device, field.set_text, text)
    except Exception as exc:
        raise RuntimeError(
            f"Typing failed with {type(exc).__name__}. "
            "Its message is left out because it can repeat the text."
        ) from None


@contextmanager
def _phone_keyboard_restored(device: u2.Device) -> Generator[None, None, None]:
    """Put the phone's keyboard back: uiautomator2 types with its own and leaves that one on."""
    keyboard = device.current_ime()
    try:
        yield
    finally:
        if device.current_ime() != keyboard:
            device.shell(["ime", "set", keyboard])
