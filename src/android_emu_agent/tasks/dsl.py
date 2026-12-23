"""Line-oriented task script parser."""

from __future__ import annotations

import math
import re
import shlex
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from android_emu_agent.errors import AgentError

SCRIPT_SUFFIXES = {".aea", ".aea-task", ".aea-replay"}
_OPTION_PREFIX = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*=")
_QUOTED_SELECTOR_PREFIX = re.compile(
    r"((?:text(?:-contains|-matches)?|label|id(?:-matches)?|"
    r"desc(?:-contains|-matches)?|class):)([\"'])"
)


class _Token(NamedTuple):
    value: str
    is_option: bool
    raw: str


def _selector_token_value(token: _Token) -> str:
    """Restore selector-value delimiters without undoing shlex's data decoding.

    ``text:"Sign in"`` needs its quotes when a state filter is appended. A
    whole-token wrapper such as ``'text:"Sign in" enabled:true'`` is already
    decoded correctly, as are escaped unquoted spaces like ``text:Sign\\ in``.
    """
    if "\\'" in token.raw:
        # Shell single quotes treat backslashes literally, unlike the selector
        # grammar. Avoid changing the meaning of ambiguous quote concatenation.
        return token.value
    parts = _split_fallbacks(token.raw)
    if len(parts) > 1:
        try:
            decoded_parts = ["".join(shlex.split(part)) for part in parts]
        except ValueError:
            # Selector and shell quoting differ for escapes inside single quotes.
            # The original token already passed shlex; keep it if a split cannot.
            return token.value
        return "||".join(
            _selector_token_value(_Token(value, False, raw))
            for value, raw in zip(decoded_parts, parts, strict=True)
        )
    match = _QUOTED_SELECTOR_PREFIX.match(token.raw)
    if match is None:
        return token.value
    prefix, quote = match.groups()
    value = token.value[len(prefix) :]
    if (len(value) - len(value.rstrip("\\"))) % 2:
        # An unmatched trailing escape would consume the new closing delimiter.
        return token.value
    if quote in value:
        # Reusing an embedded delimiter could expose literal || as a fallback.
        # The selector parser does not decode escaped quotes, so use the other
        # delimiter when possible and otherwise retain the existing decoded form.
        quote = "'" if quote == '"' else '"'
        if quote in value:
            return token.value
    return f"{prefix}{quote}{value}{quote}"


def _split_fallbacks(target: str) -> list[str]:
    """Split a raw token at each || outside shell quotes."""
    parts: list[str] = []
    start = 0
    in_single = False
    in_double = False
    escaped = False
    index = 0
    while index < len(target):
        char = target[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\":
            escaped = True
            index += 1
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "|" and not in_single and not in_double and target[index : index + 2] == "||":
            parts.append(target[start:index])
            start = index + 2
            index += 1
        index += 1
    parts.append(target[start:])
    return parts


def _tokenize(line: str) -> list[_Token]:
    """Keep option-key quoting while delegating value decoding to shlex."""
    stream = StringIO(line)
    lexer = shlex.shlex(stream, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens: list[_Token] = []
    while True:
        start = stream.tell()
        value = lexer.get_token()
        if value is None:
            return tokens
        # With whitespace splitting and no punctuation tokens, shlex consumes one
        # token plus its delimiter. Inspect its original spelling before quotes
        # and escapes disappear: "x=y" is data, but timeout_ms="500" is an option.
        raw = line[start : stream.tell()].lstrip()
        tokens.append(_Token(value, _OPTION_PREFIX.match(raw) is not None, raw))


def is_task_script_path(path: str | Path) -> bool:
    """Return whether a path should be parsed as a task script."""
    return Path(path).suffix.lower() in SCRIPT_SUFFIXES


def parse_task_script(script: str, *, source_name: str = "<script>") -> dict[str, Any]:
    """Parse a human-editable task script into the JSON task spec shape.

    The format is intentionally small and maps directly onto the existing task harness:

    - `name "Login smoke"` and `description "..."`
    - `session s-abc123`
    - action lines: `tap`, `long-tap`, `set-text`, `clear`, `back`, `home`, `recents`, `swipe`
    - app lines: `launch`, `force-stop`, `deeplink`
    - wait lines: `wait idle|activity|text|exists|gone ...`
    - verifier lines: `verify ...` attaches to the previous step, `expect ...` is task-level
    - `snapshot [mode=compact|full|raw]`
    """
    spec: dict[str, Any] = {"name": "unnamed script task", "steps": []}
    task_verifiers: list[dict[str, Any]] = []

    for line_number, raw_line in enumerate(script.splitlines(), start=1):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue

        try:
            tokens = _tokenize(line)
        except ValueError as exc:
            raise _script_error(source_name, line_number, str(exc)) from exc
        if not tokens:
            continue

        keyword = tokens[0].value.lower()
        args = tokens[1:]
        if keyword == "name":
            spec["name"] = _joined_value([arg.value for arg in args], source_name, line_number)
        elif keyword == "description":
            spec["description"] = _joined_value(
                [arg.value for arg in args], source_name, line_number
            )
        elif keyword == "session":
            spec["session_id"] = _single_arg([arg.value for arg in args], source_name, line_number)
        elif keyword == "expect":
            task_verifiers.append(_parse_verifier(args, source_name, line_number))
        elif keyword == "verify":
            if not spec["steps"]:
                raise _script_error(source_name, line_number, "verify requires a previous step")
            step = spec["steps"][-1]
            verify = step.setdefault("verify", [])
            if not isinstance(verify, list):
                raise _script_error(
                    source_name, line_number, "previous step has invalid verify list"
                )
            verify.append(_parse_verifier(args, source_name, line_number))
        else:
            spec["steps"].append(_parse_step(keyword, args, source_name, line_number))

    if task_verifiers:
        spec["verifiers"] = task_verifiers
    if not spec["steps"] and not spec.get("verifiers"):
        raise _script_error(source_name, 1, "script must include at least one step or verifier")
    return spec


def _parse_step(
    keyword: str,
    args: list[_Token],
    source_name: str,
    line_number: int,
) -> dict[str, Any]:
    options, value_tokens = _split_options(args)
    values = [token.value for token in value_tokens]
    if keyword in {"tap", "long-tap", "clear"}:
        ref = _selector_arg(value_tokens, source_name, line_number)
        return {"action": keyword.replace("-", "_"), "ref": ref, **options}
    if keyword == "set-text":
        if len(values) < 2:
            raise _script_error(source_name, line_number, "set-text requires selector and text")
        if options.keys() - {"name"}:
            # Do not repeat the word: it is a part of the text to type, and errors are stored.
            message = "unknown option: put text that contains '=' in quotes"
            raise _script_error(source_name, line_number, message)
        return {
            "action": "set_text",
            "ref": _selector_token_value(value_tokens[0]),
            "text": " ".join(values[1:]),
            **options,
        }
    if keyword in {"back", "home", "recents"}:
        _no_values(values, source_name, line_number)
        return {"action": keyword, **options}
    if keyword == "swipe":
        direction = _single_value(values, source_name, line_number, "swipe requires a direction")
        step = {"action": "swipe", "direction": direction, **options}
        _normalize_numeric_options(step, source_name, line_number)
        return step
    if keyword == "launch":
        package = _single_value(values, source_name, line_number, "launch requires a package")
        return {"app": "launch", "package": package, **options}
    if keyword == "force-stop":
        package = _single_value(values, source_name, line_number, "force-stop requires a package")
        return {"app": "force_stop", "package": package, **options}
    if keyword == "deeplink":
        uri = _single_value(values, source_name, line_number, "deeplink requires a URI")
        return {"app": "deeplink", "uri": uri, **options}
    if keyword == "wait":
        return _parse_wait(value_tokens, options, source_name, line_number)
    if keyword == "snapshot":
        _no_values(values, source_name, line_number)
        return {"ui": "snapshot", **options}
    raise _script_error(source_name, line_number, f"unsupported script command: {keyword}")


def _parse_verifier(
    args: list[_Token],
    source_name: str,
    line_number: int,
) -> dict[str, Any]:
    options, values = _split_options(args)
    return _parse_wait(values, options, source_name, line_number, verifier=True)


def _parse_wait(
    values: list[_Token],
    options: dict[str, Any],
    source_name: str,
    line_number: int,
    *,
    verifier: bool = False,
) -> dict[str, Any]:
    if not values:
        raise _script_error(source_name, line_number, "wait/verify requires an operation")
    operation = values[0].value.replace("-", "_")
    args = [token.value for token in values[1:]]
    payload: dict[str, Any] = {"type" if verifier else "wait": operation, **options}

    if operation == "idle":
        _no_values(args, source_name, line_number)
    elif operation == "activity":
        payload["activity"] = _single_value(
            args, source_name, line_number, "activity wait requires an activity"
        )
    elif operation == "text":
        payload["text"] = _joined_value(args, source_name, line_number)
    elif operation in {"exists", "gone"}:
        payload["ref"] = _selector_arg(values[1:], source_name, line_number)
    else:
        raise _script_error(source_name, line_number, f"unsupported wait operation: {operation}")

    _normalize_numeric_options(payload, source_name, line_number)
    return payload


def _split_options(args: list[_Token]) -> tuple[dict[str, Any], list[_Token]]:
    options: dict[str, Any] = {}
    values: list[_Token] = []
    for arg in args:
        if arg.is_option:
            key, raw_value = arg.value.split("=", 1)
            if key.replace("-", "_") == "container":
                raw_value = _selector_token_value(
                    _Token(raw_value, False, arg.raw.split("=", 1)[1])
                )
            options[key.replace("-", "_")] = _option_value(raw_value)
        else:
            values.append(arg)
    return options, values


def _option_value(value: str) -> Any:
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return value


def _normalize_numeric_options(payload: dict[str, Any], source_name: str, line_number: int) -> None:
    for key in ("timeout_ms", "duration_ms", "duration", "distance"):
        value = payload.get(key)
        if not isinstance(value, str):
            continue
        expected = "a finite number" if key == "distance" else "an integer"
        try:
            converted = float(value) if key == "distance" else int(value)
        except ValueError as exc:
            raise _script_error(source_name, line_number, f"{key} must be {expected}") from exc
        if isinstance(converted, float) and not math.isfinite(converted):
            raise _script_error(source_name, line_number, f"{key} must be {expected}")
        payload[key] = converted


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            return line[:index]
    return line


def _single_arg(args: list[str], source_name: str, line_number: int) -> str:
    return _single_value(args, source_name, line_number, "expected exactly one argument")


def _single_value(
    values: list[str],
    source_name: str,
    line_number: int,
    message: str,
) -> str:
    if len(values) != 1:
        raise _script_error(source_name, line_number, message)
    return values[0]


def _selector_arg(values: list[_Token], source_name: str, line_number: int) -> str:
    if not values:
        raise _script_error(source_name, line_number, "selector argument is required")
    return " ".join(_selector_token_value(token) for token in values)


def _joined_value(args: list[str], source_name: str, line_number: int) -> str:
    if not args:
        raise _script_error(source_name, line_number, "value is required")
    return " ".join(args)


def _no_values(values: list[str], source_name: str, line_number: int) -> None:
    if values:
        raise _script_error(source_name, line_number, "unexpected argument")


def _script_error(source_name: str, line_number: int, message: str) -> AgentError:
    return AgentError(
        code="ERR_TASK_SCRIPT_INVALID",
        message=f"{source_name}:{line_number}: {message}",
        context={"source": source_name, "line": line_number},
        remediation="Fix the .aea task script and run 'task validate' again.",
    )
