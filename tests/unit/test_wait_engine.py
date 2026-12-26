"""Tests for wait engine synchronization behavior."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from uiautomator2 import Selector

from android_emu_agent.actions.wait import WaitEngine


@pytest.mark.asyncio
async def test_wait_text_reuses_selectors_but_checks_each_poll() -> None:
    device = MagicMock()
    device.return_value.exists.side_effect = [False, False, True]

    result = await WaitEngine(poll_interval=0).wait_text(device, "Ready", timeout=1)

    assert result.success
    first, fallback, second = [call.kwargs["selector"] for call in device.call_args_list]
    assert first == Selector(text="Ready")
    assert fallback == Selector(textContains="Ready")
    assert first is second


@pytest.mark.asyncio
async def test_wait_gone_rejects_unknown_selector_instead_of_reporting_absence() -> None:
    device = MagicMock()

    result = await WaitEngine().wait_gone(device, {"txt": "Ready"}, timeout=0.5)

    assert not result.success
    assert result.error is not None
    assert result.error.code == "ERR_INVALID_SELECTOR"
    device.assert_not_called()


def test_wait_idle_uses_device_primitive_when_available() -> None:
    """A device-specific idle primitive should remain the preferred path."""
    calls: list[float] = []

    class Device:
        def wait_idle(self, *, timeout: float) -> bool:
            calls.append(timeout)
            return True

    result = asyncio.run(WaitEngine().wait_idle(cast(Any, Device()), timeout=0.25))

    assert result.success is True
    assert calls == [0.25]


def test_wait_idle_falls_back_to_stable_hierarchy_not_wait_activity() -> None:
    """uiautomator2 devices should use hierarchy stability, not an invalid activity call."""

    class Device:
        def __init__(self) -> None:
            self.dumps = iter(["<first />", "<stable />", "<stable />"])
            self.wait_activity_called = False

        def wait_activity(self, activity: str, timeout: float = 10) -> bool:
            self.wait_activity_called = True
            raise AssertionError((activity, timeout))

        def dump_hierarchy(self, *, compressed: bool) -> str:
            assert compressed is True
            return next(self.dumps)

    device = Device()
    result = asyncio.run(WaitEngine(poll_interval=0.001).wait_idle(cast(Any, device), timeout=0.1))

    assert result.success is True
    assert device.wait_activity_called is False


def test_wait_idle_times_out_when_hierarchy_never_stabilizes() -> None:
    """A changing hierarchy should produce the normal timeout result."""

    class Device:
        def __init__(self) -> None:
            self.counter = 0

        def dump_hierarchy(self, *, compressed: bool) -> str:
            assert compressed is True
            self.counter += 1
            return f"<hierarchy generation='{self.counter}' />"

    result = asyncio.run(
        WaitEngine(poll_interval=0.001).wait_idle(cast(Any, Device()), timeout=0.01)
    )

    assert result.success is False
    assert result.error is not None
    assert result.error.code == "ERR_TIMEOUT"
    assert result.error.context == {"timeout_ms": 10.0}


def test_wait_idle_polls_through_a_failed_hierarchy_dump() -> None:
    """A dump failing mid-transition must not end the wait as an instant timeout."""

    class Device:
        def __init__(self) -> None:
            self.dumps: list[str | Exception] = [
                "<before />",
                RuntimeError("rpc reset"),
                "<before />",
                "<before />",
            ]

        def dump_hierarchy(self, *, compressed: bool) -> str:
            assert compressed is True
            item = self.dumps.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    device = Device()
    result = asyncio.run(WaitEngine(poll_interval=0.001).wait_idle(cast(Any, device), timeout=1.0))

    assert result.success is True
    # The dumps around the failure are not compared with each other.
    assert device.dumps == []


def test_wait_idle_timeout_reports_the_last_dump_failure() -> None:
    """If dumps keep failing, the timeout should say why instead of hiding the cause."""

    class Device:
        def __init__(self) -> None:
            self.calls = 0

        def dump_hierarchy(self, *, compressed: bool) -> str:
            assert compressed is True
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("uiautomator server is not running")
            # Later stalls end in the I/O helper's empty timeout, which must not
            # replace the informative failure.
            raise TimeoutError

    result = asyncio.run(
        WaitEngine(poll_interval=0.001).wait_idle(cast(Any, Device()), timeout=0.05)
    )

    assert result.success is False
    assert result.elapsed_ms >= 50
    assert result.error is not None
    assert result.error.code == "ERR_TIMEOUT"
    assert result.error.context["last_error"] == "uiautomator server is not running"
    assert result.to_dict()["error"]["last_error"] == "uiautomator server is not running"


def test_wait_idle_normalizes_asyncio_deadline_timeout() -> None:
    """The wait_for deadline race should produce the standard timeout payload."""
    engine = WaitEngine()

    with patch.object(
        engine,
        "_wait_for_stable_hierarchy",
        AsyncMock(side_effect=TimeoutError),
    ):
        result = asyncio.run(engine.wait_idle(cast(Any, object()), timeout=0.01))

    assert result.success is False
    assert result.error is not None
    assert result.error.message == "UI did not become idle before the timeout"
    assert result.error.context == {"timeout_ms": 10.0}


class TestPollConditionClock:
    """Tests that polling deadlines do not depend on the wall clock."""

    @pytest.mark.asyncio
    async def test_deadline_survives_wall_clock_jump(self, monkeypatch) -> None:
        """A backward system clock step must not extend the wait past its timeout."""
        from android_emu_agent.actions import wait as wait_module

        engine = wait_module.WaitEngine(default_timeout=0.3, poll_interval=0.05)
        device = MagicMock()
        device.serial = "emulator-5554"

        # Simulate NTP stepping the wall clock backwards by an hour mid-wait.
        monkeypatch.setattr(wait_module.time, "time", lambda: 0.0)

        result = await asyncio.wait_for(
            engine._poll_condition(
                device,
                predicate=lambda: False,
                timeout=0.3,
                error_message="never",
                remediation="none",
            ),
            timeout=5.0,
        )

        assert result.success is False
        assert result.error is not None
        assert result.error.code == "ERR_TIMEOUT"


class TestPollConditionErrorReporting:
    """Tests that polling failures reach the caller instead of being swallowed."""

    @staticmethod
    def _engine() -> WaitEngine:
        return WaitEngine(default_timeout=0.3, poll_interval=0.05)

    @staticmethod
    def _device() -> MagicMock:
        device = MagicMock()
        device.serial = "emulator-5554"
        return device

    @pytest.mark.asyncio
    async def test_timeout_surfaces_last_polling_error(self) -> None:
        """An eventual timeout must explain what kept failing."""
        engine = self._engine()

        def _boom() -> bool:
            raise RuntimeError("ATX server unresponsive")

        result = await engine._poll_condition(
            self._device(),
            predicate=_boom,
            timeout=0.2,
            error_message="Element not found",
            remediation="Check selector",
        )

        assert result.success is False
        assert result.error is not None
        assert result.error.code == "ERR_TIMEOUT"
        assert result.error.context["last_error"] == "ATX server unresponsive"
        assert "ATX server unresponsive" in result.error.remediation
        assert result.to_dict()["error"]["last_error"] == "ATX server unresponsive"

    @pytest.mark.asyncio
    async def test_invalid_selector_fails_fast(self) -> None:
        """A selector that can never match must not burn the whole timeout."""
        engine = self._engine()

        def _bad_selector() -> bool:
            raise TypeError("got an unexpected keyword argument 'txt'")

        start = asyncio.get_running_loop().time()
        result = await engine._poll_condition(
            self._device(),
            predicate=_bad_selector,
            timeout=5.0,
            error_message="Element not found",
            remediation="Check selector",
        )
        elapsed = asyncio.get_running_loop().time() - start

        assert result.success is False
        assert result.error is not None
        assert result.error.code == "ERR_INVALID_SELECTOR"
        assert elapsed < 1.0, "fatal selector error should not wait out the timeout"

    @pytest.mark.asyncio
    async def test_hard_failure_is_not_reported_as_timeout_status(self) -> None:
        """A hard failure must not look like an unmet expectation."""
        engine = self._engine()

        def _bad_selector() -> bool:
            raise AttributeError("no attribute 'exists'")

        result = await engine._poll_condition(
            self._device(),
            predicate=_bad_selector,
            timeout=1.0,
            error_message="Element not found",
            remediation="Check selector",
        )

        assert result.to_dict()["status"] == "failed"

    @pytest.mark.asyncio
    async def test_transient_error_then_success_still_passes(self) -> None:
        """A recoverable blip must not fail the wait."""
        engine = self._engine()
        calls = {"n": 0}

        def _flaky() -> bool:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("device busy")
            return True

        result = await engine._poll_condition(
            self._device(),
            predicate=_flaky,
            timeout=2.0,
            error_message="Element not found",
            remediation="Check selector",
        )

        assert result.success is True
