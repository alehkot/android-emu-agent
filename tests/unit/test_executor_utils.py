"""Tests for executor utilities (RetryPolicy, SwipeDirection, swipe coords)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from android_emu_agent.actions.executor import (
    ActionExecutor,
    ActionType,
    CoordinateTarget,
    RetryPolicy,
    SwipeDirection,
)
from android_emu_agent.ui.ref_resolver import LocatorBundle
from tests.conftest import screen


class TestRetryPolicyDefaults:
    """Tests for RetryPolicy default values."""

    def test_default_values(self) -> None:
        """Should have expected default values."""
        policy = RetryPolicy()

        assert policy.max_attempts == 3
        assert policy.base_delay_ms == 300
        assert policy.backoff_multiplier == 2.0
        assert policy.max_delay_ms == 2000


class TestRetryPolicyGetDelay:
    """Tests for RetryPolicy.get_delay method."""

    def test_get_delay_first_attempt(self) -> None:
        """First attempt (0) should return base delay."""
        policy = RetryPolicy()

        delay = policy.get_delay(0)

        assert delay == 300  # base_delay_ms

    def test_get_delay_with_backoff(self) -> None:
        """Subsequent attempts should apply exponential backoff."""
        policy = RetryPolicy()

        # attempt 0: 300 * 2^0 = 300
        assert policy.get_delay(0) == 300
        # attempt 1: 300 * 2^1 = 600
        assert policy.get_delay(1) == 600
        # attempt 2: 300 * 2^2 = 1200
        assert policy.get_delay(2) == 1200

    def test_get_delay_respects_max(self) -> None:
        """Delay should be capped at max_delay_ms."""
        policy = RetryPolicy()

        # attempt 3: 300 * 2^3 = 2400, but capped at 2000
        assert policy.get_delay(3) == 2000
        # attempt 4: 300 * 2^4 = 4800, but capped at 2000
        assert policy.get_delay(4) == 2000


class TestRetryPolicyCustom:
    """Tests for custom RetryPolicy configurations."""

    def test_custom_policy(self) -> None:
        """Should respect custom configuration."""
        policy = RetryPolicy(
            max_attempts=5,
            base_delay_ms=100,
            backoff_multiplier=1.5,
            max_delay_ms=500,
        )

        assert policy.max_attempts == 5
        assert policy.base_delay_ms == 100
        assert policy.backoff_multiplier == 1.5
        assert policy.max_delay_ms == 500

        # attempt 0: 100 * 1.5^0 = 100
        assert policy.get_delay(0) == 100
        # attempt 1: 100 * 1.5^1 = 150
        assert policy.get_delay(1) == 150
        # attempt 2: 100 * 1.5^2 = 225
        assert policy.get_delay(2) == 225
        # attempt 3: 100 * 1.5^3 = 337.5 -> 337
        assert policy.get_delay(3) == 337
        # attempt 4: 100 * 1.5^4 = 506.25 -> capped at 500
        assert policy.get_delay(4) == 500


class TestSwipeDirection:
    """Tests for SwipeDirection enum."""

    def test_directions_exist(self) -> None:
        """Should have all four directions."""
        assert SwipeDirection.UP.value == "up"
        assert SwipeDirection.DOWN.value == "down"
        assert SwipeDirection.LEFT.value == "left"
        assert SwipeDirection.RIGHT.value == "right"

    def test_from_string(self) -> None:
        """Should parse from string."""
        assert SwipeDirection("up") == SwipeDirection.UP
        assert SwipeDirection("down") == SwipeDirection.DOWN
        assert SwipeDirection("left") == SwipeDirection.LEFT
        assert SwipeDirection("right") == SwipeDirection.RIGHT

    def test_iteration(self) -> None:
        """Should be iterable with exactly four members."""
        directions = list(SwipeDirection)
        assert len(directions) == 4
        assert SwipeDirection.UP in directions
        assert SwipeDirection.DOWN in directions
        assert SwipeDirection.LEFT in directions
        assert SwipeDirection.RIGHT in directions


class TestCalculateSwipeCoords:
    """Tests for ActionExecutor._calculate_swipe_coords method."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.executor = ActionExecutor()
        # Standard test bounds: [left, top, right, bottom]
        # Creates a 200x400 container centered at (200, 300)
        self.bounds = [100, 100, 300, 500]

    def test_swipe_up_coords(self) -> None:
        """Swipe UP should start below center, end above center."""
        start, end = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.UP, distance=0.5
        )

        # Center: (200, 300), height=400, offset_y = 400 * 0.5 / 2 = 100
        # Start: (200, 300 + 100) = (200, 400)
        # End: (200, 300 - 100) = (200, 200)
        assert start == (200, 400)
        assert end == (200, 200)
        # X should stay constant
        assert start[0] == end[0]
        # Y should decrease (swipe up)
        assert start[1] > end[1]

    def test_swipe_down_coords(self) -> None:
        """Swipe DOWN should start above center, end below center."""
        start, end = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.DOWN, distance=0.5
        )

        # Center: (200, 300), height=400, offset_y = 400 * 0.5 / 2 = 100
        # Start: (200, 300 - 100) = (200, 200)
        # End: (200, 300 + 100) = (200, 400)
        assert start == (200, 200)
        assert end == (200, 400)
        # X should stay constant
        assert start[0] == end[0]
        # Y should increase (swipe down)
        assert start[1] < end[1]

    def test_swipe_left_coords(self) -> None:
        """Swipe LEFT should start right of center, end left of center."""
        start, end = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.LEFT, distance=0.5
        )

        # Center: (200, 300), width=200, offset_x = 200 * 0.5 / 2 = 50
        # Start: (200 + 50, 300) = (250, 300)
        # End: (200 - 50, 300) = (150, 300)
        assert start == (250, 300)
        assert end == (150, 300)
        # Y should stay constant
        assert start[1] == end[1]
        # X should decrease (swipe left)
        assert start[0] > end[0]

    def test_swipe_right_coords(self) -> None:
        """Swipe RIGHT should start left of center, end right of center."""
        start, end = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.RIGHT, distance=0.5
        )

        # Center: (200, 300), width=200, offset_x = 200 * 0.5 / 2 = 50
        # Start: (200 - 50, 300) = (150, 300)
        # End: (200 + 50, 300) = (250, 300)
        assert start == (150, 300)
        assert end == (250, 300)
        # Y should stay constant
        assert start[1] == end[1]
        # X should increase (swipe right)
        assert start[0] < end[0]

    def test_swipe_with_custom_distance(self) -> None:
        """Distance parameter should control swipe length."""
        # Full distance (1.0) - covers entire container
        start_full, end_full = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.UP, distance=1.0
        )
        # Center: (200, 300), height=400, offset_y = 400 * 1.0 / 2 = 200
        # Start: (200, 300 + 200) = (200, 500)
        # End: (200, 300 - 200) = (200, 100)
        assert start_full == (200, 500)
        assert end_full == (200, 100)

        # Small distance (0.25) - quarter swipe
        start_small, end_small = self.executor._calculate_swipe_coords(
            self.bounds, SwipeDirection.UP, distance=0.25
        )
        # offset_y = 400 * 0.25 / 2 = 50
        # Start: (200, 300 + 50) = (200, 350)
        # End: (200, 300 - 50) = (200, 250)
        assert start_small == (200, 350)
        assert end_small == (200, 250)

        # Verify full swipe covers more distance than small swipe
        full_distance = abs(start_full[1] - end_full[1])
        small_distance = abs(start_small[1] - end_small[1])
        assert full_distance > small_distance


BUTTON = {"class": "android.widget.Button", "bounds": [100, 200, 300, 400]}
FIELD = {"class": "android.widget.EditText", "bounds": [48, 726, 1232, 918]}


def _device(*elements: dict[str, Any], selector_matches: int = 0) -> MagicMock:
    device = MagicMock()
    device.dump_hierarchy.return_value = screen(*elements)
    device.return_value.count = selector_matches
    return device


def _ref(element: dict[str, Any]) -> LocatorBundle:
    return LocatorBundle.from_dict({"ref": "^g1a1", **element}, generation=1)


class TestRefLookup:
    """A ref action finds its element on the screen as it is now, or does nothing."""

    @pytest.mark.parametrize(
        ("seen", "now", "point"),
        [
            pytest.param(
                {**BUTTON, "text": "Save"},
                [{**BUTTON, "text": "Edit"}, {**BUTTON, "text": "Save", "bounds": [0, 0, 80, 60]}],
                (40, 30),
                id="moved",
            ),
            pytest.param(
                {**BUTTON, "resource_id": "app:id/row", "content_desc": "Bob"},
                [
                    {**BUTTON, "resource_id": "app:id/row", "content_desc": "Alice"},
                    {
                        **BUTTON,
                        "resource_id": "app:id/row",
                        "content_desc": "Bob",
                        "bounds": [0, 0, 80, 60],
                    },
                ],
                (40, 30),
                id="row-with-a-shared-id",
            ),
            pytest.param(
                {**BUTTON, "text": "Delete"},
                [
                    {**BUTTON, "text": "Delete", "bounds": [0, 0, 80, 60]},
                    {**BUTTON, "text": "Delete"},
                ],
                (200, 300),
                id="lookalikes-differ-in-place",
            ),
        ],
    )
    async def test_tap_presses_the_element_where_it_is_now(
        self, seen: dict[str, Any], now: list[dict[str, Any]], point: tuple[int, int]
    ) -> None:
        device = _device(*now)

        result = await ActionExecutor().execute(device, ActionType.TAP, _ref(seen))

        assert result.success is True
        device.click.assert_called_once_with(*point)

    @pytest.mark.parametrize(
        ("now", "code"),
        [
            pytest.param([], "ERR_NOT_FOUND", id="gone"),
            pytest.param(
                [{**BUTTON, "resource_id": "android:id/button1", "text": "Delete"}],
                "ERR_NOT_FOUND",
                id="other-dialog-with-the-same-id",
            ),
            pytest.param(
                [
                    {**BUTTON, "resource_id": "android:id/button1", "text": "OK", "bounds": bounds}
                    for bounds in ([0, 0, 80, 60], [0, 60, 80, 120])
                ],
                "ERR_AMBIGUOUS_SELECTOR",
                id="several-elsewhere",
            ),
        ],
    )
    async def test_tap_presses_nothing_without_a_sure_match(
        self, now: list[dict[str, Any]], code: str
    ) -> None:
        # A selector for the id alone would match, as it did when this pressed "Delete".
        device = _device(*now, selector_matches=1)
        ok = _ref({**BUTTON, "resource_id": "android:id/button1", "text": "OK"})

        result = await ActionExecutor().execute(device, ActionType.TAP, ok)

        assert result.error is not None
        assert result.error.code == code
        device.click.assert_not_called()
        device.return_value.click.assert_not_called()

    async def test_set_text_types_into_field_instead_of_its_borrowed_label(self) -> None:
        """A Compose field's floating label is a TextView; typing into that changes nothing."""
        device = _device({**FIELD, "hint": "Name"})
        label_view = MagicMock()
        label_view.count = 1
        no_match = MagicMock()
        no_match.count = 0
        device.side_effect = lambda **kwargs: label_view if kwargs == {"text": "Name"} else no_match
        locator = _ref({**FIELD, "hint": "Name", "label": "Name"})

        for action in (ActionType.SET_TEXT, ActionType.CLEAR):
            assert (await ActionExecutor().execute(device, action, locator, text="Water")).success

        label_view.set_text.assert_not_called()
        label_view.clear_text.assert_not_called()
        device.click.assert_called_with(640, 822)
        device.send_keys.assert_called_once_with("Water", clear=True)
        device.clear_text.assert_called_once_with()

    async def test_set_text_leaves_the_keyboard_alone_when_a_selector_finds_the_field(self) -> None:
        device = _device(
            {**FIELD, "resource_id": "app:id/name", "text": "Milk"}, selector_matches=1
        )
        locator = _ref({**FIELD, "resource_id": "app:id/name", "text": ""})

        result = await ActionExecutor().execute(device, ActionType.SET_TEXT, locator, text="Water")

        assert result.success is True
        device.assert_called_once_with(
            className="android.widget.EditText", resourceId="app:id/name", text="Milk"
        )
        device.return_value.set_text.assert_called_once_with("Water")
        device.send_keys.assert_not_called()

    @pytest.mark.parametrize("action", [ActionType.SET_TEXT, ActionType.CLEAR])
    async def test_typing_into_a_button_does_not_press_it(self, action: ActionType) -> None:
        """uiautomator2 taps an element before it types."""
        device = _device({**BUTTON, "text": "Pay"}, selector_matches=1)

        result = await ActionExecutor().execute(
            device, action, _ref({**BUTTON, "text": "Pay"}), text="x"
        )

        assert result.error is not None
        assert result.error.code == "ERR_NOT_EDITABLE"
        assert device.mock_calls == []

    async def test_typing_at_a_point_restores_the_phone_keyboard(self) -> None:
        """uiautomator2 types with its own keyboard and leaves that one selected."""
        device = _device()
        device.current_ime.side_effect = ["latin/.LatinIME", "adb/.AdbKeyboard"]
        device.send_keys.side_effect = RuntimeError("typing failed")

        with pytest.raises(RuntimeError, match="typing failed"):
            CoordinateTarget(device, 10, 20).set_text("Water")

        device.shell.assert_called_once_with(["ime", "set", "latin/.LatinIME"])
