"""Typed text can be a password, so no failure may leave it in a file that the daemon keeps."""

from __future__ import annotations

import zipfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from adbutils import AdbError
from fastapi.testclient import TestClient
from uiautomator2.exceptions import UiObjectNotFoundError

from android_emu_agent.actions.executor import ActionExecutor
from android_emu_agent.daemon import server
from android_emu_agent.daemon.diagnostics import RequestDiagnostics
from android_emu_agent.tasks import TaskManager
from android_emu_agent.tracing.manager import TraceManager
from android_emu_agent.ui.ref_resolver import RefResolver
from tests.conftest import screen

SECRET = "hunter2"
FIELD = {
    "ref": "^g2a1",
    "resource_id": "com.example:id/password",
    "class": "android.widget.EditText",
    "bounds": [100, 100, 500, 200],
}
STEP = {"action": "set_text", "ref": "^g2a1", "text": SECRET}


def _stored_after(
    tmp_path: Path, path: str, body: dict[str, Any], connect_error: Exception | None = None
) -> str:
    """Send a request to a daemon whose device fails to type, and return what is on disk."""
    # uiautomator2 repeats the arguments of a failed call in its error.
    failure = UiObjectNotFoundError(-32002, "UiObjectNotFoundException", [{"mask": 1}, SECRET])
    field = MagicMock(count=1, info={"className": FIELD["class"]})
    field.set_text.side_effect = failure
    device = MagicMock(return_value=field)
    device.dump_hierarchy.return_value = screen(FIELD)
    device.send_keys.side_effect = failure
    session = SimpleNamespace(session_id="s-1", device_serial="emulator-5554", generation=2)

    traces = TraceManager(tmp_path / "traces")
    core = MagicMock(
        start=partial(traces.start, "s-1"),
        stop=partial(traces.stop, "s-1", str(tmp_path / "trace.zip")),
        diagnostics=RequestDiagnostics(tmp_path / "diagnostics"),
        trace_manager=traces,
        session_manager=MagicMock(get_session=AsyncMock(return_value=session)),
        device_manager=MagicMock(
            get_u2_device=AsyncMock(return_value=device, side_effect=connect_error)
        ),
        action_executor=ActionExecutor(),
        ref_resolver=RefResolver(),
        task_manager=TaskManager(),
    )
    core.ref_resolver.store_refs("s-1", generation=2, elements=[FIELD])

    with (
        patch.object(server, "DaemonCore", return_value=core),
        TestClient(server.app) as client,
    ):
        client.post(path, json={"session_id": "s-1", **body})

    with zipfile.ZipFile(tmp_path / "trace.zip") as archive:
        trace = "".join(archive.read(name).decode() for name in archive.namelist())
    diagnostics = core.diagnostics.path.read_text(encoding="utf-8")
    assert path in trace
    assert path in diagnostics
    return trace + diagnostics


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param("/actions/set_text", {"ref": "^g2a1", "text": SECRET}, id="ref"),
        pytest.param(
            "/actions/set_text",
            {"ref": f"id:{FIELD['resource_id']}", "text": SECRET},
            id="selector",
        ),
        pytest.param("/actions/set_text", {"ref": "coords:300,150", "text": SECRET}, id="coords"),
        pytest.param("/tasks/run", {"task": {"steps": [STEP]}}, id="task"),
        pytest.param("/tasks/script/run", {"script": f"set-text ^g2a1 {SECRET}"}, id="script"),
        # Refused requests: there the text can be in any place.
        pytest.param("/actions/set_text", {"ref": "^g2a1", "value": SECRET}, id="unknown-field"),
        pytest.param(
            "/tasks/run", {"task": {"steps": [{**STEP, "action": "type"}]}}, id="unknown-action"
        ),
        pytest.param(
            "/tasks/run",
            {"task": {"steps": [{"action": "set_text", "ref": "^g2a1", "value": SECRET}]}},
            id="unknown-key",
        ),
        pytest.param(
            "/tasks/script/run", {"script": f"set-text ^g2a1 my {SECRET}=x"}, id="text-with-equals"
        ),
    ],
)
def test_text_is_not_stored_when_typing_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str, body: dict[str, Any]
) -> None:
    """The diagnostics, the trace and the log should show the failure without the text."""
    assert SECRET not in _stored_after(tmp_path, path, body)
    assert SECRET not in "".join(capsys.readouterr())


def test_logged_traceback_does_not_show_the_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Local variables in a traceback would log the text, whatever the failure is about."""
    body = {"ref": "^g2a1", "text": SECRET}
    _stored_after(tmp_path, "/actions/set_text", body, connect_error=AdbError("closed"))

    log = "".join(capsys.readouterr())
    assert SECRET not in log
    assert "AdbError: closed" in log
