"""UI observation CLI commands."""

from __future__ import annotations

from typing import Any

import typer

from android_emu_agent.cli.daemon_client import DaemonClient
from android_emu_agent.cli.utils import (
    handle_response,
    handle_response_with_pull,
    require_target,
    resolve_session_id,
)

app = typer.Typer(help="UI observation commands")
REFS_OPTION = typer.Option(None, "--ref", help="Limit to one or more refs")


def _validate_snapshot_flags(full: bool, raw: bool) -> str:
    """Validate and determine snapshot mode from CLI flags.

    Args:
        full: True if --full flag was provided
        raw: True if --raw flag was provided

    Returns:
        The mode string: "compact", "full", or "raw"

    Raises:
        typer.BadParameter: If both --full and --raw are provided
    """
    if full and raw:
        raise typer.BadParameter("--full and --raw are mutually exclusive")
    if raw:
        return "raw"
    if full:
        return "full"
    return "compact"


def _snapshot_text(data: dict[str, Any]) -> str:
    """Render a snapshot with one line per element, naming only the states that apply."""
    elements = data.get("elements", [])
    context = data.get("context") or {}
    header = (
        f"session={data.get('session_id')} generation={data.get('generation')} "
        f"elements={len(elements)}"
    )
    if context.get("package"):
        header += f" app={context['package']}/{context.get('activity') or ''}"
    if context.get("system_dialogs"):
        header += f" dialogs={','.join(context['system_dialogs'])}"
    if context.get("ime_visible"):
        header += " keyboard=visible"

    lines = [header]
    for elem in elements:
        state = elem.get("state") or {}
        text = elem.get("text") or ""
        label = elem.get("label") or text
        line = (
            f"{elem['ref']} {elem.get('role') or 'element'} '{label}' "
            f"id={elem.get('resource_id') or '-'} bounds={elem.get('bounds')}"
        )
        if state.get("editable") and text != label:
            line += f" text='{text}'"
        flags = [name for name in ("checked", "selected", "focused") if state.get(name)]
        if state.get("enabled") is False:
            flags.append("disabled")
        # Text on the screen can contain line breaks. Escaped, it cannot pass for another element.
        lines.append("\\n".join(" ".join([line, *flags]).splitlines()))
    return "\n".join(lines)


@app.command("snapshot")
def ui_snapshot(
    session_id: str = typer.Argument(..., help="Session ID"),
    full: bool = typer.Option(False, "--full", help="Include all nodes"),
    raw: bool = typer.Option(False, "--raw", help="Return raw XML hierarchy"),
    format_: str = typer.Option("json", "--format", "-f", help="Output format: json|text"),
    json_output: bool = typer.Option(False, "--json", help="Output JSON (the default)"),
) -> None:
    """Take a UI snapshot.

    Modes (mutually exclusive):
    - Default (compact): Interactive elements only
    - --full: All elements
    - --raw: Original XML hierarchy string

    Structured daemon errors retain their JSON output and exit 1 in every mode.

    Examples:

    ```bash
    # Interactive elements with ^refs, one line each; far shorter than JSON
    android-emu-agent ui snapshot s-abc123 --format text

    # The same elements as JSON
    android-emu-agent ui snapshot s-abc123

    # Include labels and containers when a target is missing
    android-emu-agent ui snapshot s-abc123 --full --format text
    ```
    """
    try:
        mode = _validate_snapshot_flags(full, raw)
    except typer.BadParameter as exc:
        typer.echo(f"Error: {exc}")
        raise typer.Exit(code=1) from None

    client = DaemonClient()
    resp = client.request(
        "POST",
        "/ui/snapshot",
        json_body={"session_id": session_id, "mode": mode},
    )
    client.close()

    content_type = resp.headers.get("content-type", "")
    if "application/xml" in content_type:
        typer.echo(resp.text)
        return

    data = resp.json()
    if format_ == "text" and not json_output and not data.get("error"):
        typer.echo(_snapshot_text(data))
        return

    handle_response(resp, json_output=True)


@app.command("screenshot")
def ui_screenshot(
    session_id: str | None = typer.Argument(None, help="Session ID"),
    device: str | None = typer.Option(None, "--device", "-d", help="Device serial"),
    session: str | None = typer.Option(None, "--session", "-s", help="Session ID"),
    pull: bool = typer.Option(False, "--pull", help="Copy screenshot to local path"),
    output: str | None = typer.Option(
        None, "--output", "-o", help="Output path (file or directory)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Capture a screenshot."""
    try:
        resolved_session = resolve_session_id(session_id, session)
    except typer.BadParameter as exc:
        typer.echo(f"Error: {exc}")
        raise typer.Exit(code=1) from None

    payload = require_target(device, resolved_session)
    client = DaemonClient()
    resp = client.request("POST", "/ui/screenshot", json_body=payload)
    client.close()
    handle_response_with_pull(resp, json_output=json_output, pull=pull, output=output)


@app.command("ground")
def ui_ground(
    session_id: str = typer.Argument(..., help="Session ID"),
    refs: list[str] | None = REFS_OPTION,
    screenshot: bool = typer.Option(
        True,
        "--screenshot/--no-screenshot",
        help="Capture a screenshot alongside grounding metadata",
    ),
    pull: bool = typer.Option(False, "--pull", help="Copy grounding JSON to local path"),
    output: str | None = typer.Option(
        None, "--output", "-o", help="Output path (file or directory)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Create screenshot-to-ref grounding metadata from the latest snapshot."""
    client = DaemonClient()
    resp = client.request(
        "POST",
        "/ui/ground",
        json_body={
            "session_id": session_id,
            "refs": refs,
            "screenshot": screenshot,
        },
    )
    client.close()
    handle_response_with_pull(resp, json_output=json_output, pull=pull, output=output)
