"""Tests for task harness manager."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from android_emu_agent.errors import AgentError
from android_emu_agent.tasks import TaskCall, TaskManager

EXAMPLES = sorted((Path(__file__).parents[2] / "examples" / "tasks").glob("*.aea"))


def test_task_script_parses_to_existing_task_spec_shape() -> None:
    """Script format should compile into the JSON task harness shape."""
    manager = TaskManager()

    spec = manager.parse_script(
        """
        name "login script"
        session s-abc123
        launch com.example.app
        wait exists text:"Sign in" timeout_ms=5000
        tap text:"Sign in" || id:com.example:id/login
        verify exists text:"Email"
        set-text id:com.example:id/email "alice@example.com"
        expect activity MainActivity
        """,
        source_name="login.aea",
    )

    assert spec["name"] == "login script"
    assert spec["session_id"] == "s-abc123"
    assert spec["steps"][0] == {"app": "launch", "package": "com.example.app"}
    assert spec["steps"][1] == {
        "wait": "exists",
        "ref": 'text:"Sign in"',
        "timeout_ms": 5000,
    }
    assert spec["steps"][2]["action"] == "tap"
    assert spec["steps"][2]["ref"] == 'text:"Sign in" || id:com.example:id/login'
    assert spec["steps"][2]["verify"] == [{"type": "exists", "ref": 'text:"Email"'}]
    assert spec["verifiers"] == [{"type": "activity", "activity": "MainActivity"}]

    plan = manager.validate(spec)
    assert plan["status"] == "done"
    assert plan["step_count"] == 4


def test_task_script_rejects_unknown_commands() -> None:
    """Invalid script commands should fail with task script-specific errors."""
    manager = TaskManager()

    with pytest.raises(AgentError) as exc_info:
        manager.parse_script("pinch text:Map", source_name="bad.aea")

    assert exc_info.value.code == "ERR_TASK_SCRIPT_INVALID"
    assert "bad.aea:1" in exc_info.value.message


def test_task_validate_normalizes_steps_and_verifiers() -> None:
    """Validation should return a compact execution plan."""
    manager = TaskManager()
    spec = {
        "name": "login smoke",
        "steps": [
            {
                "name": "tap login",
                "action": "tap",
                "ref": 'text:"Log in"',
                "verify": [{"type": "exists", "text": "Email"}],
            }
        ],
        "verifiers": [{"type": "activity", "activity": "MainActivity"}],
    }

    plan = manager.validate(spec)

    assert plan["status"] == "done"
    assert plan["task"]["name"] == "login smoke"
    assert plan["step_count"] == 1
    assert plan["verifier_count"] == 2
    assert plan["steps"][0] == {
        "index": 1,
        "name": "tap login",
        "kind": "action",
        "operation": "tap",
        "verifier_count": 1,
    }


@pytest.mark.asyncio
async def test_task_run_executes_steps_and_verifiers() -> None:
    """Run should dispatch steps, step verifiers, and task verifiers in order."""
    manager = TaskManager()
    calls: list[TaskCall] = []

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        calls.append(call)
        return {"status": "done", "operation": call.operation}

    result = await manager.run(
        {
            "steps": [
                {
                    "action": "set_text",
                    "ref": "^g1a1",
                    "text": "alice@example.com",
                    "verify": [{"type": "exists", "text_contains": "alice"}],
                }
            ],
            "verifiers": [{"type": "idle", "timeout_ms": 1000}],
        },
        session_id="s-abc123",
        dispatcher=dispatcher,
    )

    assert result["status"] == "done"
    assert result["passed"] is True
    assert [(call.kind, call.operation) for call in calls] == [
        ("action", "set_text"),
        ("wait", "exists"),
        ("wait", "idle"),
    ]
    assert calls[0].payload == {
        "session_id": "s-abc123",
        "ref": "^g1a1",
        "text": "alice@example.com",
    }
    assert calls[1].payload["selector"] == {"textContains": "alice"}


@pytest.mark.asyncio
async def test_task_run_accepts_structured_snapshot_response() -> None:
    """Snapshot payloads are successful even though they have no generic status field."""
    manager = TaskManager()

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        assert (call.kind, call.operation) == ("ui", "snapshot")
        return {
            "schema_version": 2,
            "session_id": "s-abc123",
            "generation": 4,
            "elements": [],
        }

    result = await manager.run(
        {"steps": [{"ui": "snapshot"}]},
        session_id="s-abc123",
        dispatcher=dispatcher,
    )

    assert result["status"] == "done"
    assert result["passed"] is True
    assert result["steps"][0]["passed"] is True


@pytest.mark.asyncio
async def test_task_run_stops_on_failed_verifier() -> None:
    """The first failed verifier should fail the task and stop by default."""
    manager = TaskManager()
    calls: list[TaskCall] = []

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        calls.append(call)
        if call.operation == "exists":
            return {"status": "timeout", "error": {"code": "ERR_TIMEOUT"}}
        return {"status": "done"}

    result = await manager.run(
        {
            "steps": [
                {
                    "action": "tap",
                    "ref": "^g1a1",
                    "verify": [{"type": "exists", "text": "Checkout"}],
                },
                {"action": "tap", "ref": "^g1a2"},
            ]
        },
        session_id="s-abc123",
        dispatcher=dispatcher,
    )

    assert result["status"] == "failed"
    assert result["passed"] is False
    assert result["failure"]["kind"] == "step"
    assert result["failure"]["verifier"]["operation"] == "exists"
    assert result["failure"]["verifier"]["response"]["error"]["code"] == "ERR_TIMEOUT"
    assert len(calls) == 2


def test_task_validate_rejects_unsupported_operations() -> None:
    """Unsupported operations should fail with a task-specific AgentError."""
    manager = TaskManager()

    with pytest.raises(AgentError) as exc_info:
        manager.validate({"steps": [{"action": "pinch", "ref": "^g1a1"}]})

    assert exc_info.value.code == "ERR_TASK_UNSUPPORTED_STEP"


@pytest.mark.parametrize(
    ("spec", "where"),
    [
        ({"steps": [{"action": "home"}], "verifers": []}, "task: unknown key 'verifers'"),
        ({"steps": [{"action": "home", "verfy": []}]}, "steps[1]: unknown key 'verfy'"),
        ({"steps": [{"wait": "idle", "timeout": 9}]}, "steps[1]: unknown key 'timeout'"),
        (
            {"verifiers": [{"type": "idle", "timout_ms": 9}]},
            "verifiers[1]: unknown key 'timout_ms'",
        ),
        ({"steps": [{"action": "home", "verify": [], "verifiers": []}]}, "steps[1]: use either"),
        ("swipe up speed=3", "steps[1]: unknown key 'speed'"),
    ],
)
def test_misspelled_keys_are_rejected(spec: dict[str, Any] | str, where: str) -> None:
    """A dropped check or timeout would let the task pass."""
    manager = TaskManager()
    with pytest.raises(AgentError) as exc_info:
        manager.validate(manager.parse_script(spec) if isinstance(spec, str) else spec)
    assert exc_info.value.code == "ERR_TASK_INVALID"
    assert exc_info.value.message.startswith(where)


def test_text_with_an_equals_sign_must_be_in_quotes() -> None:
    """Typing only "hello" would be wrong, and a stored error may not repeat the rest."""
    with pytest.raises(AgentError) as exc_info:
        TaskManager().parse_script("set-text id:x hello user=bob")
    message = "<script>:1: unknown option: put text that contains '=' in quotes"
    assert exc_info.value.message == message


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.name)
def test_example_scripts_are_valid(path: Path) -> None:
    manager = TaskManager()
    assert manager.validate(manager.parse_script(path.read_text()))["status"] == "done"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ({"ref": 'text:"Ready" enabled:true'}, {"selector": {"text": "Ready", "enabled": True}}),
        (
            {"ref": "text:Ready", "selector": {"text": "Ignored"}, "text": "Also ignored"},
            {"selector": {"text": "Ready"}},
        ),
        (
            {"ref": "^g1a1", "selector": {"text": "Fallback"}},
            {"ref": "^g1a1", "selector": {"text": "Fallback"}},
        ),
        (
            {"selector": {"text": "Ready", "enabled": False}},
            {"selector": {"text": "Ready", "enabled": False}},
        ),
        ({"text_contains": "Ready"}, {"selector": {"textContains": "Ready"}}),
    ],
)
async def test_task_condition_selector_payloads(
    source: dict[str, Any], expected: dict[str, Any]
) -> None:
    calls: list[TaskCall] = []

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        calls.append(call)
        return {"status": "done"}

    spec = {"steps": [{"wait": "exists", **source}]}
    result = await TaskManager().run(spec, session_id="s-test", dispatcher=dispatcher)
    assert result["passed"] is True
    assert calls[0].payload == {"session_id": "s-test", **expected}


@pytest.mark.parametrize("stop_on_failure", [True, False])
async def test_attached_verifiers_honor_stop_on_failure(stop_on_failure: bool) -> None:
    """Continue mode collects sibling verifiers but retains the first failure."""
    calls: list[str] = []

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        calls.append(call.label)
        if call.label in {"first failure", "second failure"}:
            return {"status": "error", "error": {"code": "ERR_TIMEOUT", "message": call.label}}
        return {"status": "done"}

    result = await TaskManager().run(
        {
            "steps": [
                {
                    "action": "home",
                    "name": "first step",
                    "verify": [
                        {"type": "text", "text": "Ready", "name": "first failure"},
                        {"type": "text", "text": "Loaded", "name": "second failure"},
                        {"type": "idle", "name": "passing verifier"},
                    ],
                },
                {"action": "back", "name": "next step"},
            ],
            "verifiers": [{"type": "idle", "name": "final verifier"}],
        },
        session_id="s-test",
        dispatcher=dispatcher,
        stop_on_failure=stop_on_failure,
    )

    expected_calls = ["first step", "first failure"]
    if not stop_on_failure:
        expected_calls += ["second failure", "passing verifier", "next step", "final verifier"]
    assert calls == expected_calls
    assert result["status"] == "failed"
    assert result["passed"] is False
    assert result["steps"][0]["passed"] is False
    assert result["steps"][0]["failed_verifier"]["name"] == "first failure"
    assert result["failure"]["verifier"]["name"] == "first failure"
    assert [item["passed"] for item in result["steps"][0]["verifiers"]] == (
        [False] if stop_on_failure else [False, False, True]
    )
    assert len(result["steps"]) == (1 if stop_on_failure else 2)
    assert len(result["verifiers"]) == (0 if stop_on_failure else 1)


@pytest.mark.parametrize("stop_on_failure", [True, False])
async def test_failed_action_still_skips_attached_verifiers(stop_on_failure: bool) -> None:
    """Continuing does not verify a step whose action did not succeed."""
    calls: list[str] = []

    async def dispatcher(call: TaskCall) -> dict[str, Any]:
        calls.append(call.label)
        if call.label == "failed action":
            return {"status": "error", "error": {"code": "ERR_DEVICE_OFFLINE"}}
        return {"status": "done"}

    result = await TaskManager().run(
        {
            "steps": [
                {
                    "action": "home",
                    "name": "failed action",
                    "verify": [{"type": "idle", "name": "skipped verifier"}],
                },
                {"action": "back", "name": "next step"},
            ],
            "verifiers": [{"type": "idle", "name": "final verifier"}],
        },
        session_id="s-test",
        dispatcher=dispatcher,
        stop_on_failure=stop_on_failure,
    )

    assert calls == (
        ["failed action"] if stop_on_failure else ["failed action", "next step", "final verifier"]
    )
    assert result["status"] == "failed"
    assert result["steps"][0]["verifiers"] == []
    assert result["steps"][0]["failed_verifier"] is None
    assert "verifier" not in result["failure"]
