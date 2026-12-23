"""Tests for ArtifactManager."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from uiautomator2.abstract import ShellResponse

from android_emu_agent.errors import AgentError


def test_default_output_dir_uses_android_emu_agent_home(tmp_path) -> None:
    """Default artifacts should live under ~/.android-emu-agent."""
    from android_emu_agent.artifacts.manager import ArtifactManager

    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = ArtifactManager()

    assert manager.output_dir == tmp_path / ".android-emu-agent" / "artifacts"


class TestPullLogs:
    """Tests for pull_logs."""

    @pytest.mark.asyncio
    async def test_pull_logs_uses_since_datetime(self, tmp_path) -> None:
        """Should use bounded -t capture when --since resolves to datetime."""
        from android_emu_agent.artifacts.manager import ArtifactManager

        manager = ArtifactManager(output_dir=tmp_path)
        mock_device = MagicMock()
        mock_device.shell.return_value = ShellResponse("log", 0)

        await manager.pull_logs(
            mock_device,
            session_id="s-abc123",
            package=None,
            level=None,
            since="10m ago",
            follow=False,
        )

        command = mock_device.shell.call_args_list[0][0][0]
        assert " -t " in f" {command} "
        assert " -T " not in f" {command} "

    @pytest.mark.asyncio
    async def test_pull_logs_rejects_follow_before_shelling(self, tmp_path) -> None:
        """The buffered artifact API must not launch a non-terminating logcat command."""
        from android_emu_agent.artifacts.manager import ArtifactManager

        manager = ArtifactManager(output_dir=tmp_path)
        mock_device = MagicMock()

        with pytest.raises(AgentError) as exc_info:
            await manager.pull_logs(mock_device, session_id="s-abc123", follow=True)

        assert exc_info.value.code == "ERR_LOG_FOLLOW_UNSUPPORTED"
        mock_device.shell.assert_not_called()


def test_resolve_logcat_since_supports_short_relative_form() -> None:
    """Should support shorthand relative time without explicit 'ago'."""
    from android_emu_agent.artifacts.manager import resolve_logcat_since

    resolved, is_datetime = resolve_logcat_since("10m")
    assert isinstance(resolved, str)
    seconds, milliseconds = resolved.split(".")
    assert seconds.isdigit()
    assert len(milliseconds) == 3
    assert is_datetime is True


def test_resolve_logcat_since_rejects_invalid_value() -> None:
    """Should raise actionable error when since value is invalid."""
    from android_emu_agent.artifacts.manager import resolve_logcat_since

    with pytest.raises(AgentError) as exc:
        resolve_logcat_since("yesterday-ish")

    assert exc.value.code == "ERR_INVALID_LOGCAT_SINCE"
