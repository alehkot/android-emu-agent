"""Tests for action daemon endpoints."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest
from fastapi.testclient import TestClient

from android_emu_agent.actions.executor import ActionExecutor
from android_emu_agent.ui.ref_resolver import RefResolver
from tests.conftest import screen

FIELD_INFO = {"className": "android.widget.EditText"}
# A field in a popup: it is in the dump, but selectors only see the focused window.
UNSELECTABLE_FIELD = {
    "ref": "^g2a1",
    "resource_id": "missing:id/input",
    "class": "android.widget.EditText",
    "bounds": [100, 100, 500, 200],
}


@dataclass
class DummySession:
    """Minimal session payload for action endpoint tests."""

    device_serial: str
    generation: int


class DummySessionManager:
    def __init__(self, session: DummySession) -> None:
        self._session = session

    async def get_session(self, session_id: str) -> DummySession | None:
        if session_id != "s-abc123":
            return None
        return self._session


class DummyDeviceManager:
    def __init__(self, device: MagicMock) -> None:
        self._device = device

    async def get_u2_device(self, serial: str) -> MagicMock | None:
        if serial != "emulator-5554":
            return None
        return self._device


class DummyDatabase:
    async def get_ref_any_generation(
        self,
        _session_id: str,
        _ref: str,
    ) -> tuple[int, dict[str, Any]] | None:
        return None

    async def get_refs_for_generation(
        self,
        _session_id: str,
        _generation: int,
    ) -> list[dict[str, Any]]:
        return []


class DummyCore:
    session_manager: DummySessionManager
    device_manager: DummyDeviceManager
    action_executor: ActionExecutor
    ref_resolver: RefResolver
    database: DummyDatabase

    def __init__(self) -> None:
        self.session_manager = self.__class__.session_manager
        self.device_manager = self.__class__.device_manager
        self.action_executor = self.__class__.action_executor
        self.ref_resolver = self.__class__.ref_resolver
        self.database = self.__class__.database
        self._running = False

    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running


@contextmanager
def _client_with_core(device: MagicMock, generation: int = 2) -> Any:
    from android_emu_agent.daemon import server

    ref_resolver = RefResolver()
    DummyCore.session_manager = DummySessionManager(
        DummySession(device_serial="emulator-5554", generation=generation)
    )
    DummyCore.device_manager = DummyDeviceManager(device)
    DummyCore.action_executor = ActionExecutor()
    DummyCore.ref_resolver = ref_resolver
    DummyCore.database = DummyDatabase()

    with patch.object(server, "DaemonCore", DummyCore), TestClient(server.app) as client:
        yield client, ref_resolver


def test_swipe_uses_bounds_the_ref_container_has_now() -> None:
    """Swipe should stay inside the container ref, which may have moved since the snapshot."""
    container = {
        "ref": "^a1",
        "resource_id": "com.example:id/list",
        "class": "androidx.recyclerview.widget.RecyclerView",
        "bounds": [100, 0, 300, 500],
    }
    device = MagicMock()
    device.dump_hierarchy.return_value = screen({**container, "bounds": [100, 100, 300, 500]})

    with _client_with_core(device) as (client, ref_resolver):
        ref_resolver.store_refs("s-abc123", generation=2, elements=[container])

        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "container": "^a1",
                "distance": 0.5,
                "duration_ms": 400,
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "done"
    assert data["bounds"] == [100, 100, 300, 500]
    device.swipe.assert_called_once_with(200, 400, 200, 200, 0.4)


def test_swipe_does_nothing_when_the_ref_container_is_gone() -> None:
    """Swiping where a row was could delete the row that took its place."""
    row = {
        "ref": "^g2a1",
        "resource_id": "com.example:id/row",
        "label": "Alice",
        "class": "android.view.ViewGroup",
        "bounds": [0, 100, 300, 200],
    }
    device = MagicMock()
    device.dump_hierarchy.return_value = screen({**row, "label": "Bob"})

    with _client_with_core(device) as (client, ref_resolver):
        ref_resolver.store_refs("s-abc123", generation=2, elements=[row])
        resp = client.post(
            "/actions/swipe",
            json={"session_id": "s-abc123", "direction": "left", "container": "^g2a1"},
        )

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "ERR_NOT_FOUND"
    device.swipe.assert_not_called()


def test_screen_swipe_stays_clear_of_top_and_bottom_bars() -> None:
    """Without a container, the gesture must not start on a bottom navigation bar."""
    device = MagicMock()
    device.info = {"displayWidth": 1280, "displayHeight": 2856}

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={"session_id": "s-abc123", "direction": "up"},
        )

    assert resp.status_code == 200
    assert resp.json()["bounds"] == [0, 428, 1280, 2428]
    # 80% of the 2000-pixel band around the center, not 80% of the whole screen,
    # whose lowest 11% is a bottom navigation bar in a typical Material app.
    device.swipe.assert_called_once_with(640, 2228, 640, 628, 0.3)


def test_tap_tries_fallback_selectors_in_order() -> None:
    """Tap should try selector alternatives separated by ||."""
    device = MagicMock()
    missing = MagicMock()
    missing.count = 0
    found = MagicMock()
    found.count = 1
    device.side_effect = [missing, found]

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/tap",
            json={
                "session_id": "s-abc123",
                "ref": 'text:"Missing" || id:com.example:id/login',
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "done"
    assert data["matched_selector"] == "resourceId:com.example:id/login"
    assert device.call_args_list[0].kwargs == {"text": "Missing"}
    assert device.call_args_list[1].kwargs == {"resourceId": "com.example:id/login"}
    found.click.assert_called_once_with()


def test_tap_rejects_ambiguous_selector() -> None:
    """A single-target action must not click uiautomator2's arbitrary first match."""
    device = MagicMock()
    element = MagicMock()
    element.count = 2
    device.return_value = element

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/tap",
            json={
                "session_id": "s-abc123",
                "ref": 'text:"Delete"',
            },
        )

    assert resp.status_code == 409
    data = resp.json()
    assert data["error"]["code"] == "ERR_AMBIGUOUS_SELECTOR"
    assert data["error"]["context"]["match_count"] == 2
    element.click.assert_not_called()


def test_tap_fallback_does_not_skip_ambiguous_match() -> None:
    """Fallbacks should advance only on zero matches, not hide an ambiguous alternative."""
    device = MagicMock()
    ambiguous = MagicMock()
    ambiguous.count = 2
    unique = MagicMock()
    unique.count = 1
    device.side_effect = [ambiguous, unique]

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/tap",
            json={
                "session_id": "s-abc123",
                "ref": 'text:"Delete" || id:com.example:id/delete',
            },
        )

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ERR_AMBIGUOUS_SELECTOR"
    assert device.call_count == 1
    ambiguous.click.assert_not_called()
    unique.click.assert_not_called()


def test_tap_fallback_executes_preferred_ref_branch() -> None:
    """A valid ref in a fallback chain must not be silently skipped."""
    preferred = {
        "ref": "^g2a1",
        "resource_id": "com.example:id/preferred",
        "class": "android.widget.Button",
        "bounds": [100, 100, 300, 200],
    }
    device = MagicMock()
    device.dump_hierarchy.return_value = screen(preferred)

    with _client_with_core(device) as (client, ref_resolver):
        ref_resolver.store_refs("s-abc123", generation=2, elements=[preferred])
        resp = client.post(
            "/actions/tap",
            json={
                "session_id": "s-abc123",
                "ref": "^g2a1 || id:com.example:id/fallback",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["matched_selector"] == "^g2a1"
    device.click.assert_called_once_with(200, 150)
    device.assert_not_called()


@pytest.mark.parametrize("ref", ["^g1a1", "^g2a1"], ids=["stale", "current"])
@pytest.mark.parametrize("fallback_matches", [1, 0])
def test_tap_fallback_moves_on_from_a_ref_that_is_gone(ref: str, fallback_matches: int) -> None:
    """A chain is written for exactly this, so an old ref must not end it."""
    gone = {"class": "android.widget.Button", "text": "OK", "bounds": [0, 0, 90, 90]}
    device = MagicMock()
    device.dump_hierarchy.return_value = screen({**gone, "text": "Delete"})
    device.return_value.count = fallback_matches

    with _client_with_core(device) as (client, ref_resolver):
        ref_resolver.store_refs("s-abc123", generation=1, elements=[{**gone, "ref": "^g1a1"}])
        ref_resolver.store_refs("s-abc123", generation=2, elements=[{**gone, "ref": "^g2a1"}])
        # The latest snapshot no longer shows the stale ref's element.
        if ref == "^g1a1":
            ref_resolver.store_refs(
                "s-abc123", generation=2, elements=[{**gone, "ref": "^g2a1", "text": "Delete"}]
            )
        resp = client.post(
            "/actions/tap", json={"session_id": "s-abc123", "ref": f'{ref} || text:"Delete"'}
        )

    device.click.assert_not_called()
    if fallback_matches:
        assert resp.json()["matched_selector"] == "text:Delete"
        device.return_value.click.assert_called_once_with()
    else:
        expected = "ERR_STALE_REF" if ref == "^g1a1" else "ERR_NOT_FOUND"
        assert resp.json()["error"]["code"] == expected
        device.return_value.click.assert_not_called()


def test_forgotten_ref_is_reported_as_stale() -> None:
    """Only the latest generations are kept, but the ref itself says how old it is."""
    with _client_with_core(MagicMock(), generation=9) as (client, _ref_resolver):
        resp = client.post("/actions/tap", json={"session_id": "s-abc123", "ref": "^g2a1"})

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ERR_STALE_REF"


def test_clear_fallback_executes_preferred_ref_branch() -> None:
    """Ref branches should work for non-tap element actions too."""
    preferred = {
        "ref": "^g2a1",
        "resource_id": "com.example:id/preferred",
        "class": "android.widget.EditText",
        "bounds": [100, 100, 500, 200],
    }
    device = MagicMock()
    device.dump_hierarchy.return_value = screen(preferred)
    ref_element = MagicMock()
    ref_element.count = 1
    fallback_element = MagicMock()
    fallback_element.count = 1
    device.side_effect = lambda **kwargs: (
        ref_element if kwargs.get("resourceId") == "com.example:id/preferred" else fallback_element
    )

    with _client_with_core(device) as (client, ref_resolver):
        ref_resolver.store_refs("s-abc123", generation=2, elements=[preferred])
        resp = client.post(
            "/actions/clear",
            json={
                "session_id": "s-abc123",
                "ref": "^g2a1 || id:com.example:id/fallback",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["matched_selector"] == "^g2a1"
    ref_element.clear_text.assert_called_once_with()
    fallback_element.clear_text.assert_not_called()


@pytest.mark.parametrize("action", ["set_text", "clear"])
def test_typing_into_a_button_by_selector_does_not_press_it(action: str) -> None:
    """uiautomator2 taps an element before it types."""
    device = MagicMock()
    device.return_value.count = 1
    device.return_value.info = {"className": "android.widget.Button"}

    payload = {"session_id": "s-abc123", "ref": 'text:"Pay"'}
    if action == "set_text":
        payload["text"] = "x"

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(f"/actions/{action}", json=payload)

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ERR_NOT_EDITABLE"
    device.return_value.set_text.assert_not_called()
    device.return_value.clear_text.assert_not_called()


def test_set_text_accepts_unique_selector() -> None:
    """Set-text should honor the selector targets documented for task scripts."""
    device = MagicMock()
    element = MagicMock()
    element.count = 1
    element.info = FIELD_INFO
    device.return_value = element

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/set_text",
            json={
                "session_id": "s-abc123",
                "ref": "id:com.example:id/email",
                "text": "agent@example.com",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["status"] == "done"
    device.assert_called_once_with(resourceId="com.example:id/email")
    element.set_text.assert_called_once_with("agent@example.com")


def test_clear_tries_fallback_selectors_in_order() -> None:
    """Clear should advance through selector fallbacks only when a target is absent."""
    device = MagicMock()
    missing = MagicMock()
    missing.count = 0
    found = MagicMock()
    found.count = 1
    found.info = FIELD_INFO
    device.side_effect = [missing, found]

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/clear",
            json={
                "session_id": "s-abc123",
                "ref": 'text:"Missing" || id:com.example:id/search',
            },
        )

    assert resp.status_code == 200
    assert resp.json()["matched_selector"] == "resourceId:com.example:id/search"
    found.clear_text.assert_called_once_with()


def test_long_tap_accepts_coordinate_selector() -> None:
    """Long-tap should execute non-ref coordinate targets consistently with tap."""
    device = MagicMock()

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/long_tap",
            json={"session_id": "s-abc123", "ref": "coords:120,340"},
        )

    assert resp.status_code == 200
    assert resp.json()["status"] == "done"
    device.long_click.assert_called_once_with(120, 340)


def test_coordinate_tap_returns_structured_action_failure() -> None:
    """Coordinate transport failures should not escape as unhandled server exceptions."""
    device = MagicMock()
    device.click.side_effect = RuntimeError("device connection lost")

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/tap",
            json={"session_id": "s-abc123", "ref": "coords:120,340"},
        )

    assert resp.status_code == 500
    error = resp.json()["error"]
    assert error["code"] == "ERR_ACTION_FAILED"
    assert error["context"] == {"action": "tap", "target": "coords:120,340"}


def test_selector_set_text_returns_structured_action_failure() -> None:
    """Selector mutation failures should preserve the action error contract."""
    device = MagicMock()
    element = MagicMock()
    element.count = 1
    element.info = FIELD_INFO
    element.set_text.side_effect = RuntimeError("uiautomator service stopped")
    device.return_value = element

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/set_text",
            json={
                "session_id": "s-abc123",
                "ref": "id:com.example:id/email",
                "text": "agent@example.com",
            },
        )

    assert resp.status_code == 500
    error = resp.json()["error"]
    assert error["code"] == "ERR_ACTION_FAILED"
    assert error["context"] == {
        "action": "set_text",
        "target": "id:com.example:id/email",
    }


def test_swipe_rejects_ambiguous_container_selector() -> None:
    """Container bounds cannot come from an arbitrary first match."""
    device = MagicMock()
    element = MagicMock()
    element.count = 2
    device.return_value = element

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "container": "class:android.widget.ScrollView",
            },
        )

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ERR_AMBIGUOUS_SELECTOR"
    device.swipe.assert_not_called()


def test_swipe_tries_fallback_container_selectors_in_order() -> None:
    """Swipe containers should use the first fallback selector with one match."""
    device = MagicMock()
    missing = MagicMock()
    missing.count = 0
    found = MagicMock()
    found.count = 1
    found.info = {"bounds": {"left": 100, "top": 200, "right": 500, "bottom": 1000}}
    device.side_effect = [missing, found]

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "container": 'text:"Missing" || id:com.example:id/list',
            },
        )

    assert resp.status_code == 200
    assert resp.json()["bounds"] == [100, 200, 500, 1000]
    assert device.call_args_list[0].kwargs == {"text": "Missing"}
    assert device.call_args_list[1].kwargs == {"resourceId": "com.example:id/list"}
    device.swipe.assert_called_once()


def test_swipe_fallback_does_not_skip_ambiguous_container() -> None:
    """Swipe fallbacks must not hide an ambiguous earlier container selector."""
    device = MagicMock()
    ambiguous = MagicMock()
    ambiguous.count = 2
    unique = MagicMock()
    unique.count = 1
    device.side_effect = [ambiguous, unique]

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "container": 'text:"List" || id:com.example:id/list',
            },
        )

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ERR_AMBIGUOUS_SELECTOR"
    assert device.call_count == 1
    device.swipe.assert_not_called()


def test_swipe_rejects_invalid_distance() -> None:
    """Swipe should reject distances outside the supported range."""
    device = MagicMock()

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "distance": 1.5,
            },
        )

    assert resp.status_code == 400
    data = resp.json()
    assert data["status"] == "error"
    assert data["error"]["code"] == "ERR_INVALID_DISTANCE"
    device.swipe.assert_not_called()


def test_swipe_rejects_coordinate_container() -> None:
    """Swipe containers need bounds, so coords selectors are invalid."""
    device = MagicMock()

    with _client_with_core(device) as (client, _ref_resolver):
        resp = client.post(
            "/actions/swipe",
            json={
                "session_id": "s-abc123",
                "direction": "up",
                "container": "coords:10,20",
            },
        )

    assert resp.status_code == 400
    data = resp.json()
    assert data["status"] == "error"
    assert data["error"]["code"] == "ERR_INVALID_CONTAINER"
    device.swipe.assert_not_called()


def test_tap_and_long_tap_agree_on_coordinate_response_shape() -> None:
    """Tap must echo the caller's selector like every other action does."""
    device = MagicMock()

    with _client_with_core(device) as (client, _ref_resolver):
        tap = client.post(
            "/actions/tap",
            json={"session_id": "s-abc123", "ref": "coords:120,340"},
        )
        long_tap = client.post(
            "/actions/long_tap",
            json={"session_id": "s-abc123", "ref": "coords:120,340"},
        )

    assert tap.status_code == 200
    assert long_tap.status_code == 200
    assert tap.json()["selector"] == long_tap.json()["selector"] == "coords:120,340"
    device.click.assert_called_once_with(120, 340)
    device.long_click.assert_called_once_with(120, 340)


@pytest.mark.parametrize("target", ["coords:300,150", "^g2a1", 'text:"Missing" || coords:300,150'])
@pytest.mark.parametrize("text", ["replacement", "Привет 👋", ""])
def test_coordinate_set_text_replaces_existing_content(target: str, text: str) -> None:
    """Direct coordinates and ref fallbacks must replace, including repeated and empty sets."""
    device = MagicMock()
    device.return_value.count = 0
    device.dump_hierarchy.return_value = screen(UNSELECTABLE_FIELD)
    content = "existing content"

    def send_keys(value: str, clear: bool = False) -> None:
        nonlocal content
        content = value if clear else content + value

    def clear_text() -> None:
        nonlocal content
        content = ""

    device.send_keys.side_effect = send_keys
    device.clear_text.side_effect = clear_text
    with _client_with_core(device) as (client, resolver):
        resolver.store_refs("s-abc123", generation=2, elements=[UNSELECTABLE_FIELD])
        for _ in range(2):
            response = client.post(
                "/actions/set_text",
                json={
                    "session_id": "s-abc123",
                    "ref": target,
                    "text": text,
                },
            )
            assert response.status_code == 200
            assert response.json()["status"] == "done"
            assert content == text
    assert device.click.call_count == 2
    device.click.assert_called_with(300, 150)
    if text:
        device.send_keys.assert_called_with(text, clear=True)
    else:
        assert device.clear_text.call_count == 2
        device.send_keys.assert_not_called()
    device.send_action.assert_not_called()
    mutation = call.send_keys(text, clear=True) if text else call.clear_text()
    mutations = [
        item for item in device.mock_calls if item[0] in {"click", "send_keys", "clear_text"}
    ]
    assert mutations == [call.click(300, 150), mutation] * 2


@pytest.mark.parametrize("target", ["coords:300,150", "^g2a1", 'text:"Missing" || coords:300,150'])
def test_coordinate_clear_uses_supported_clear_api(target: str) -> None:
    """Clearing must empty the field without an unsupported IME editor action."""
    device = MagicMock()
    device.return_value.count = 0
    device.dump_hierarchy.return_value = screen(UNSELECTABLE_FIELD)
    content = "existing content"

    def clear_text() -> None:
        nonlocal content
        content = ""

    device.clear_text.side_effect = clear_text
    device.send_action.side_effect = ValueError("unsupported editor action")
    with _client_with_core(device) as (client, resolver):
        resolver.store_refs("s-abc123", generation=2, elements=[UNSELECTABLE_FIELD])
        response = client.post("/actions/clear", json={"session_id": "s-abc123", "ref": target})
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert content == ""
    device.click.assert_called_once_with(300, 150)
    device.clear_text.assert_called_once_with()
    device.send_action.assert_not_called()
    device.send_keys.assert_not_called()


@pytest.mark.parametrize("target", ["coords:300,150", "^g2a1"])
@pytest.mark.parametrize("action", ["set_text", "clear"])
@pytest.mark.parametrize("failed_step", ["click", "mutation"])
def test_coordinate_text_failures_are_not_reported_as_success(
    target: str, action: str, failed_step: str
) -> None:
    """Never mutate after a failed focus, and surface driver failures through both paths."""
    device = MagicMock()
    device.return_value.count = 0
    device.dump_hierarchy.return_value = screen(UNSELECTABLE_FIELD)
    mutation = device.send_keys if action == "set_text" else device.clear_text
    failing_call = device.click if failed_step == "click" else mutation
    failing_call.side_effect = RuntimeError("device input failed")
    with _client_with_core(device) as (client, resolver):
        resolver.store_refs("s-abc123", generation=2, elements=[UNSELECTABLE_FIELD])
        payload = {"session_id": "s-abc123", "ref": target}
        if action == "set_text":
            payload["text"] = "replacement"
        response = client.post(f"/actions/{action}", json=payload)
    assert response.json()["error"]["code"] == "ERR_ACTION_FAILED"
    assert response.json()["status"] != "done"
    device.click.assert_called_once_with(300, 150)
    if failed_step == "click":
        device.send_keys.assert_not_called()
        device.clear_text.assert_not_called()
    else:
        assert mutation.call_count == 1


@pytest.mark.parametrize(
    "distance_json",
    ['"NaN"', '"inf"', '"-Infinity"', '"1e999"', "NaN", "Infinity", "-Infinity", "1e999"],
)
def test_swipe_rejects_nonfinite_distance_before_device_access(distance_json: str) -> None:
    device = MagicMock()
    with _client_with_core(device) as (client, _ref_resolver):
        response = client.post(
            "/actions/swipe",
            content='{"session_id":"s-abc123","direction":"up","distance":' + distance_json + "}",
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "ERR_INVALID_DISTANCE"
    assert error["context"]["distance"] in ("nan", "inf", "-inf")
    assert "finite" in error["remediation"]
    assert device.mock_calls == []


@pytest.mark.parametrize("target", ['text:"James\'"', 'text:"James\'" || id:backup'])
def test_tap_preserves_trailing_apostrophe(target: str) -> None:
    device = MagicMock()
    device.return_value.count = 1
    with _client_with_core(device) as (client, _resolver):
        response = client.post("/actions/tap", json={"session_id": "s-abc123", "ref": target})
    assert response.status_code == 200
    device.assert_called_once_with(text="James'")
    device.return_value.click.assert_called_once()
