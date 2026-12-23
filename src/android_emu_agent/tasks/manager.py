"""Task harness with verifier execution."""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from pydantic import ValidationError

from android_emu_agent.actions.selector import (
    CoordsSelector,
    FallbackSelector,
    RefSelector,
    parse_selector,
)
from android_emu_agent.daemon.models import (
    ActionRequest,
    AppDeeplinkRequest,
    AppForceStopRequest,
    AppLaunchRequest,
    RequestModel,
    SessionRequest,
    SetTextRequest,
    SnapshotRequest,
    SwipeRequest,
    WaitActivityRequest,
    WaitIdleRequest,
    WaitSelectorRequest,
    WaitTextRequest,
)
from android_emu_agent.errors import AgentError
from android_emu_agent.tasks.dsl import parse_task_script

TaskDispatcher = Callable[["TaskCall"], Awaitable[dict[str, Any]]]

ACTION_OPERATIONS = {"tap", "long_tap", "set_text", "clear", "back", "home", "recents", "swipe"}
WAIT_OPERATIONS = {"idle", "activity", "text", "exists", "gone"}
APP_OPERATIONS = {"launch", "force_stop", "deeplink"}
UI_OPERATIONS = {"snapshot"}
STEP_KINDS = {"action", "wait", "app", "ui"}

# Use the same request schemas as the daemon dispatcher, including its coercions.
_TASK_REQUEST_MODELS: dict[tuple[str, str], type[RequestModel]] = {
    ("action", "tap"): ActionRequest,
    ("action", "long_tap"): ActionRequest,
    ("action", "set_text"): SetTextRequest,
    ("action", "clear"): ActionRequest,
    ("action", "back"): SessionRequest,
    ("action", "home"): SessionRequest,
    ("action", "recents"): SessionRequest,
    ("action", "swipe"): SwipeRequest,
    ("wait", "idle"): WaitIdleRequest,
    ("wait", "activity"): WaitActivityRequest,
    ("wait", "text"): WaitTextRequest,
    ("wait", "exists"): WaitSelectorRequest,
    ("wait", "gone"): WaitSelectorRequest,
    ("app", "launch"): AppLaunchRequest,
    ("app", "force_stop"): AppForceStopRequest,
    ("app", "deeplink"): AppDeeplinkRequest,
    ("ui", "snapshot"): SnapshotRequest,
}

_TASK_KEYS = {"name", "description", "session_id", "steps", "verifiers"}
_STEP_KEYS = {"name", "kind", "operation", "op", "verify", "verifiers"}
_VERIFIER_KEYS = {"name", "type"}
# Spellings that _payload_for accepts besides the fields of the request model.
_SELECTOR_KEYS = {
    *("text", "text_contains", "textContains"),
    *("id", "resource_id", "resourceId", "id_matches", "resourceIdMatches"),
    *("desc", "description", "desc_contains", "descriptionContains"),
    *("class", "class_name", "className"),
}
_SHORTHAND_KEYS = {
    ("action", "swipe"): {"duration"},
    ("wait", "exists"): _SELECTOR_KEYS,
    ("wait", "gone"): _SELECTOR_KEYS,
}


@dataclass(frozen=True)
class TaskCall:
    """A normalized daemon operation requested by a task step or verifier."""

    kind: str
    operation: str
    payload: dict[str, Any]
    label: str


class TaskManager:
    """Validates and runs JSON task specs through a daemon dispatcher."""

    def parse_script(self, script: str, *, source_name: str = "<script>") -> dict[str, Any]:
        """Parse a human-editable task script into a JSON task spec."""
        return parse_task_script(script, source_name=source_name)

    def validate(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Validate a task spec and return a normalized execution plan."""
        normalized = self._normalize_spec(spec)
        steps = normalized["steps"]
        verifiers = normalized["verifiers"]
        return {
            "status": "done",
            "task": self._task_metadata(normalized),
            "step_count": len(steps),
            "verifier_count": len(verifiers) + sum(len(step["verifiers"]) for step in steps),
            "steps": [
                {
                    "index": step["index"],
                    "name": step["name"],
                    "kind": step["kind"],
                    "operation": step["operation"],
                    "verifier_count": len(step["verifiers"]),
                }
                for step in steps
            ],
            "verifiers": [
                {
                    "index": verifier["index"],
                    "name": verifier["name"],
                    "operation": verifier["operation"],
                }
                for verifier in verifiers
            ],
        }

    async def run(
        self,
        spec: Mapping[str, Any],
        *,
        session_id: str,
        dispatcher: TaskDispatcher,
        stop_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Run a task spec and verifier set through a dispatcher."""
        normalized = self._normalize_spec(spec)
        started = time.perf_counter()
        step_results: list[dict[str, Any]] = []
        task_verifier_results: list[dict[str, Any]] = []
        failure: dict[str, Any] | None = None

        for step in normalized["steps"]:
            result = await self._run_step(
                step,
                session_id=session_id,
                dispatcher=dispatcher,
                stop_on_failure=stop_on_failure,
            )
            step_results.append(result)
            if not result["passed"] and failure is None:
                failure = self._failure_payload("step", result)
                if stop_on_failure:
                    break

        if failure is None or not stop_on_failure:
            for verifier in normalized["verifiers"]:
                result = await self._run_verifier(
                    verifier,
                    session_id=session_id,
                    dispatcher=dispatcher,
                    scope="task",
                )
                task_verifier_results.append(result)
                if not result["passed"] and failure is None:
                    failure = self._failure_payload("verifier", result)
                    if stop_on_failure:
                        break

        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        passed = failure is None
        return {
            "status": "done" if passed else "failed",
            "passed": passed,
            "task": self._task_metadata(normalized),
            "session_id": session_id,
            "elapsed_ms": elapsed_ms,
            "stop_on_failure": stop_on_failure,
            "step_count": len(step_results),
            "steps": step_results,
            "verifiers": task_verifier_results,
            "failure": failure,
        }

    async def _run_step(
        self,
        step: dict[str, Any],
        *,
        session_id: str,
        dispatcher: TaskDispatcher,
        stop_on_failure: bool,
    ) -> dict[str, Any]:
        call = self._call_for_step(step, session_id=session_id)
        started = time.perf_counter()
        response = await dispatcher(call)
        verifier_results: list[dict[str, Any]] = []
        passed = self._response_passed(response)
        failed_verifier: dict[str, Any] | None = None

        if passed:
            for verifier in step["verifiers"]:
                verifier_result = await self._run_verifier(
                    verifier,
                    session_id=session_id,
                    dispatcher=dispatcher,
                    scope="step",
                )
                verifier_results.append(verifier_result)
                if not verifier_result["passed"]:
                    passed = False
                    if failed_verifier is None:
                        failed_verifier = verifier_result
                    if stop_on_failure:
                        break

        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "index": step["index"],
            "name": step["name"],
            "kind": step["kind"],
            "operation": step["operation"],
            "passed": passed,
            "elapsed_ms": elapsed_ms,
            "response": response,
            "verifiers": verifier_results,
            "failed_verifier": failed_verifier,
        }

    async def _run_verifier(
        self,
        verifier: dict[str, Any],
        *,
        session_id: str,
        dispatcher: TaskDispatcher,
        scope: str,
    ) -> dict[str, Any]:
        call = self._call_for_verifier(verifier, session_id=session_id)
        started = time.perf_counter()
        response = await dispatcher(call)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "index": verifier["index"],
            "name": verifier["name"],
            "scope": scope,
            "operation": verifier["operation"],
            "passed": self._response_passed(response),
            "elapsed_ms": elapsed_ms,
            "response": response,
        }

    def _normalize_spec(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(spec, Mapping):
            raise self._invalid("Task spec must be a JSON object")
        self._reject_unknown_keys(spec, _TASK_KEYS, source_label="task")

        steps_value = spec.get("steps", [])
        verifiers_value = spec.get("verifiers", [])
        if not isinstance(steps_value, Sequence) or isinstance(steps_value, (str, bytes)):
            raise self._invalid("'steps' must be a list")
        if not isinstance(verifiers_value, Sequence) or isinstance(verifiers_value, (str, bytes)):
            raise self._invalid("'verifiers' must be a list")
        if not steps_value and not verifiers_value:
            raise self._invalid("Task spec must include at least one step or verifier")

        steps = [
            self._normalize_step(self._as_mapping(step, f"steps[{index}]"), index=index)
            for index, step in enumerate(steps_value, start=1)
        ]
        verifiers = [
            self._normalize_verifier(
                self._as_mapping(verifier, f"verifiers[{index}]"),
                index=index,
                source_label=f"verifiers[{index}]",
            )
            for index, verifier in enumerate(verifiers_value, start=1)
        ]
        return {
            "name": self._optional_string(spec, "name") or "unnamed task",
            "description": self._optional_string(spec, "description"),
            "steps": steps,
            "verifiers": verifiers,
        }

    def _normalize_step(self, step: Mapping[str, Any], *, index: int) -> dict[str, Any]:
        kind, operation = self._step_kind_operation(step)
        keys = {kind, *_STEP_KEYS, *self._operation_keys(kind, operation)}
        self._reject_unknown_keys(step, keys, source_label=f"steps[{index}]")
        if "verify" in step and "verifiers" in step:
            raise self._invalid(f"steps[{index}]: use either 'verify' or 'verifiers'")
        verifiers_value = step.get("verify", step.get("verifiers", []))
        if not isinstance(verifiers_value, Sequence) or isinstance(verifiers_value, (str, bytes)):
            raise self._invalid(f"steps[{index}].verify must be a list")

        normalized = {
            "index": index,
            "name": self._optional_string(step, "name") or f"{kind}:{operation}",
            "kind": kind,
            "operation": operation,
            "source": dict(step),
            "verifiers": [
                self._normalize_verifier(
                    self._as_mapping(verifier, f"steps[{index}].verify[{verifier_index}]"),
                    index=verifier_index,
                    source_label=f"steps[{index}].verify[{verifier_index}]",
                )
                for verifier_index, verifier in enumerate(verifiers_value, start=1)
            ],
        }
        self._validate_call_source(normalized, source_label=f"steps[{index}]")
        self._validate_request(normalized, kind=kind, source_label=f"steps[{index}]")
        return normalized

    def _normalize_verifier(
        self, verifier: Mapping[str, Any], *, index: int, source_label: str
    ) -> dict[str, Any]:
        operation = self._required_string(verifier, "type", source_label=source_label)
        if operation not in WAIT_OPERATIONS:
            raise self._unsupported(f"Unsupported verifier type: {operation}")
        keys = _VERIFIER_KEYS | self._operation_keys("wait", operation)
        self._reject_unknown_keys(verifier, keys, source_label=source_label)
        normalized = {
            "index": index,
            "name": self._optional_string(verifier, "name") or f"verify:{operation}",
            "operation": operation,
            "source": dict(verifier),
        }
        self._validate_wait_source(normalized, source_label=source_label)
        self._validate_request(normalized, kind="wait", source_label=source_label)
        return normalized

    @staticmethod
    def _operation_keys(kind: str, operation: str) -> set[str]:
        """Return the keys that an operation takes."""
        fields = _TASK_REQUEST_MODELS[kind, operation].model_fields.keys() - {"session_id"}
        return fields | _SHORTHAND_KEYS.get((kind, operation), set())

    @staticmethod
    def _reject_unknown_keys(
        source: Mapping[str, Any], known: set[str], *, source_label: str
    ) -> None:
        """Refuse a misspelled key: a check or timeout that is ignored makes the task pass."""
        if unknown := sorted(source.keys() - known):
            raise AgentError(
                code="ERR_TASK_INVALID",
                message=f"{source_label}: unknown key '{unknown[0]}'",
                context={"unknown": unknown, "supported": sorted(known)},
                remediation=(
                    f"Use one of: {', '.join(sorted(known))}. In an .aea script, word=value is "
                    "an option; put it in quotes to use it as text."
                ),
            )

    def _validate_request(
        self, normalized: dict[str, Any], *, kind: str, source_label: str
    ) -> None:
        """Reject malformed payloads before running any step or verifier."""
        operation = cast(str, normalized["operation"])
        source = cast(dict[str, Any], normalized["source"])
        # Validation needs no real session or device. The session is supplied at run time.
        payload = self._payload_for(kind, operation, source, session_id="task-validation")
        try:
            request = _TASK_REQUEST_MODELS[kind, operation].model_validate(payload)
        except ValidationError as exc:
            error = exc.errors(include_url=False, include_context=False, include_input=False)[0]
            field = ".".join(str(part) for part in error["loc"])
            location = f"{source_label}.{field}" if field else source_label
            raise self._invalid(f"{location}: {error['msg']}") from exc
        if isinstance(request, SwipeRequest) and not math.isfinite(request.distance):
            raise self._invalid(f"{source_label}.distance: Input should be a finite number")

        # Selector syntax is static: reject malformed later targets before earlier
        # actions run. Do not resolve refs or check whether elements exist here.
        target: str | None = None
        field = "ref"
        if isinstance(request, (ActionRequest, SetTextRequest)):
            target = request.ref
        elif isinstance(request, SwipeRequest):
            target = request.container
            field = "container"
        if target:
            try:
                selector = parse_selector(target)
            except AgentError as exc:
                raise self._invalid(f"{source_label}.{field}: Invalid selector expression") from exc
            if isinstance(request, SwipeRequest):
                options = selector.options if isinstance(selector, FallbackSelector) else [selector]
                if any(isinstance(option, CoordsSelector) for option in options):
                    raise self._invalid(
                        f"{source_label}.container: Swipe containers cannot be coordinate selectors"
                    )

    def _step_kind_operation(self, step: Mapping[str, Any]) -> tuple[str, str]:
        explicit_kind = self._optional_string(step, "kind")
        explicit_operation = self._optional_string(step, "operation") or self._optional_string(
            step, "op"
        )
        shorthand = [(kind, step[kind]) for kind in STEP_KINDS if kind in step]

        if explicit_kind or explicit_operation:
            if not explicit_kind or not explicit_operation:
                raise self._invalid("Both 'kind' and 'operation' are required together")
            if shorthand:
                raise self._invalid("Use either kind/operation or shorthand step syntax")
            kind = explicit_kind
            operation = explicit_operation
        else:
            if len(shorthand) != 1:
                raise self._invalid("Step must specify exactly one of action, wait, app, or ui")
            kind, raw_operation = shorthand[0]
            if not isinstance(raw_operation, str) or not raw_operation:
                raise self._invalid(f"Step field '{kind}' must be a non-empty string")
            operation = raw_operation

        self._validate_operation(kind, operation)
        return kind, operation

    def _validate_operation(self, kind: str, operation: str) -> None:
        allowed = {
            "action": ACTION_OPERATIONS,
            "wait": WAIT_OPERATIONS,
            "app": APP_OPERATIONS,
            "ui": UI_OPERATIONS,
        }.get(kind)
        if allowed is None:
            raise self._unsupported(f"Unsupported task step kind: {kind}")
        if operation not in allowed:
            raise self._unsupported(f"Unsupported {kind} operation: {operation}")

    def _validate_call_source(self, step: dict[str, Any], *, source_label: str) -> None:
        kind = cast(str, step["kind"])
        if kind == "wait":
            self._validate_wait_source(step, source_label=source_label)
        elif kind == "action":
            self._validate_action_source(step, source_label=source_label)
        elif kind == "app":
            self._validate_app_source(step, source_label=source_label)

    def _validate_action_source(self, step: dict[str, Any], *, source_label: str) -> None:
        source = cast(dict[str, Any], step["source"])
        operation = cast(str, step["operation"])
        if operation in {"tap", "long_tap", "clear"}:
            self._required_string(source, "ref", source_label=source_label)
        elif operation == "set_text":
            self._required_string(source, "ref", source_label=source_label)
            self._required_string(source, "text", source_label=source_label)
        elif operation == "swipe":
            self._required_string(source, "direction", source_label=source_label)

    def _validate_wait_source(self, step: dict[str, Any], *, source_label: str) -> None:
        source = cast(dict[str, Any], step["source"])
        operation = cast(str, step["operation"])
        if operation == "activity":
            self._required_string(source, "activity", source_label=source_label)
        elif operation == "text":
            self._required_string(source, "text", source_label=source_label)
        elif operation in {"exists", "gone"}:
            try:
                payload = self._selector_payload(source)
            except AgentError as exc:
                raise self._invalid(f"{source_label}.ref: {exc.message}") from exc
            if not payload:
                raise self._invalid(f"{source_label} requires ref, selector, text, id, or desc")

    def _validate_app_source(self, step: dict[str, Any], *, source_label: str) -> None:
        source = cast(dict[str, Any], step["source"])
        operation = cast(str, step["operation"])
        if operation in {"launch", "force_stop"}:
            self._required_string(source, "package", source_label=source_label)
        elif operation == "deeplink":
            self._required_string(source, "uri", source_label=source_label)

    def _call_for_step(self, step: dict[str, Any], *, session_id: str) -> TaskCall:
        kind = cast(str, step["kind"])
        operation = cast(str, step["operation"])
        source = cast(dict[str, Any], step["source"])
        payload = self._payload_for(kind, operation, source, session_id=session_id)
        return TaskCall(
            kind=kind, operation=operation, payload=payload, label=cast(str, step["name"])
        )

    def _call_for_verifier(self, verifier: dict[str, Any], *, session_id: str) -> TaskCall:
        operation = cast(str, verifier["operation"])
        source = cast(dict[str, Any], verifier["source"])
        payload = self._payload_for("wait", operation, source, session_id=session_id)
        return TaskCall(
            kind="wait",
            operation=operation,
            payload=payload,
            label=cast(str, verifier["name"]),
        )

    def _payload_for(
        self,
        kind: str,
        operation: str,
        source: dict[str, Any],
        *,
        session_id: str,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"session_id": session_id}
        if kind == "action":
            if operation in {"tap", "long_tap", "clear"}:
                payload["ref"] = source["ref"]
            elif operation == "set_text":
                payload["ref"] = source["ref"]
                payload["text"] = source["text"]
            elif operation == "swipe":
                payload["direction"] = source["direction"]
                payload["container"] = source.get("container")
                payload["distance"] = source.get("distance", 0.8)
                payload["duration_ms"] = source.get("duration_ms", source.get("duration", 300))
        elif kind == "wait":
            if operation == "activity":
                payload["activity"] = source["activity"]
            elif operation == "text":
                payload["text"] = source["text"]
            elif operation in {"exists", "gone"}:
                payload.update(self._selector_payload(source))
            if "timeout_ms" in source:
                payload["timeout_ms"] = source["timeout_ms"]
        elif kind == "app":
            if operation == "launch":
                payload["package"] = source["package"]
                payload["activity"] = source.get("activity")
                payload["wait_debugger"] = source.get("wait_debugger", False)
            elif operation == "force_stop":
                payload["package"] = source["package"]
            elif operation == "deeplink":
                payload["uri"] = source["uri"]
                payload["wait_debugger"] = source.get("wait_debugger", False)
        elif kind == "ui":
            payload["mode"] = source.get("mode", "compact")
            payload["full"] = source.get("full", False)
        return payload

    def _selector_payload(self, source: Mapping[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        selector = source.get("selector")
        if isinstance(selector, Mapping):
            payload["selector"] = dict(selector)

        inline_selector: dict[str, str] = {}
        text = source.get("text")
        text_contains = source.get("text_contains") or source.get("textContains")
        resource_id = source.get("id") or source.get("resource_id") or source.get("resourceId")
        resource_id_matches = source.get("id_matches") or source.get("resourceIdMatches")
        desc = source.get("desc") or source.get("description")
        desc_contains = source.get("desc_contains") or source.get("descriptionContains")
        class_name = source.get("class") or source.get("class_name") or source.get("className")
        if isinstance(text, str) and text:
            inline_selector["text"] = text
        if isinstance(text_contains, str) and text_contains:
            inline_selector["textContains"] = text_contains
        if isinstance(resource_id, str) and resource_id:
            inline_selector["resourceId"] = resource_id
        if isinstance(resource_id_matches, str) and resource_id_matches:
            inline_selector["resourceIdMatches"] = resource_id_matches
        if isinstance(desc, str) and desc:
            inline_selector["description"] = desc
        if isinstance(desc_contains, str) and desc_contains:
            inline_selector["descriptionContains"] = desc_contains
        if isinstance(class_name, str) and class_name:
            inline_selector["className"] = class_name
        if inline_selector and "selector" not in payload:
            payload["selector"] = inline_selector

        ref = source.get("ref")
        if isinstance(ref, str) and ref:
            try:
                target = parse_selector(ref)
            except AgentError as exc:
                raise self._invalid("Invalid wait selector expression") from exc
            if isinstance(target, RefSelector):
                payload["ref"] = target.ref
            elif isinstance(target, (CoordsSelector, FallbackSelector)):
                raise self._invalid(
                    "Wait conditions require a snapshot ref or a single element selector; "
                    "coordinate selectors and fallback chains are not supported"
                )
            else:
                # Like snapshot refs, a direct target takes precedence over selector fields.
                payload["selector"] = target.to_u2_kwargs()
        return payload

    @staticmethod
    def _response_passed(response: Mapping[str, Any]) -> bool:
        if "error" in response:
            return False
        if response.get("status") == "done":
            return True
        return all(
            key in response for key in ("schema_version", "session_id", "generation", "elements")
        )

    @staticmethod
    def _failure_payload(kind: str, result: Mapping[str, Any]) -> dict[str, Any]:
        failure = {
            "kind": kind,
            "index": result.get("index"),
            "name": result.get("name"),
            "operation": result.get("operation"),
            "response": result.get("response"),
        }
        if result.get("failed_verifier"):
            failure["verifier"] = result["failed_verifier"]
        return failure

    @staticmethod
    def _task_metadata(spec: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "name": spec.get("name"),
            "description": spec.get("description"),
        }

    def _required_string(
        self,
        source: Mapping[str, Any],
        key: str,
        *,
        source_label: str,
    ) -> str:
        value = source.get(key)
        if not isinstance(value, str) or not value:
            raise self._invalid(f"{source_label}.{key} must be a non-empty string")
        return value

    @staticmethod
    def _optional_string(source: Mapping[str, Any], key: str) -> str | None:
        value = source.get(key)
        return value if isinstance(value, str) and value else None

    def _as_mapping(self, value: Any, source_label: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise self._invalid(f"{source_label} must be a JSON object")
        return value

    @staticmethod
    def _invalid(message: str) -> AgentError:
        return AgentError(
            code="ERR_TASK_INVALID",
            message=message,
            context={},
            remediation="Fix the task file and run 'task validate' before running it.",
        )

    @staticmethod
    def _unsupported(message: str) -> AgentError:
        return AgentError(
            code="ERR_TASK_UNSUPPORTED_STEP",
            message=message,
            context={},
            remediation="Use supported action, wait, app, or ui task operations.",
        )
