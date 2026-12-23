# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this
repository.

## Project Overview

Android Emu Agent (`android-emu-agent`) is a CLI + daemon system for LLM-driven Android UI control
on emulators and rooted devices. The architecture follows a daemon-first design where the CLI is a
thin client that communicates with a persistent daemon process via Unix socket.

Core workflow: **Observe** (snapshot UI) → **Act** (execute commands via ephemeral refs) →
**Verify** (re-snapshot).

## Development Commands

```bash
# Setup
uv sync                    # Install dependencies
uv sync --all-extras       # Install with dev dependencies

# Run the CLI
uv run android-emu-agent --help
uv run android-emu-agent <command>

# Testing
uv run pytest tests/unit -v                    # Unit tests only
uv run pytest tests/integration -v -m integration  # Integration tests (requires emulator)
uv run pytest tests/unit/test_snapshotter.py   # Single test file
uv run pytest -k test_ref_resolver             # Single test by name

# Code quality
uv run ruff check .        # Lint
uv run ruff format .       # Format
uv run mypy src/           # Type check with mypy
uv run pyright             # Type check with pyright

# Convenience script (./scripts/dev.sh)
./scripts/dev.sh setup            # Install dependencies
./scripts/dev.sh check            # Run all checks (lint + typecheck + unit tests + docs)
./scripts/dev.sh test             # Run all tests
./scripts/dev.sh test-unit        # Run unit tests only
./scripts/dev.sh test-integration # Run integration tests (requires emulator)
./scripts/dev.sh lint             # Run linter
./scripts/dev.sh format           # Format code
./scripts/dev.sh format-md        # Format Markdown
./scripts/dev.sh lint-md          # Lint Markdown
./scripts/dev.sh md               # Format + lint Markdown
./scripts/dev.sh hooks            # Install git hooks
./scripts/dev.sh typecheck        # Run type checkers (mypy + pyright)
./scripts/dev.sh daemon           # Start the daemon server
./scripts/dev.sh bump-version     # Interactively bump version, refresh lock, optionally tag
./scripts/dev.sh release          # Build artifacts and publish GitHub release assets
./scripts/dev.sh release --bump   # Patch bump, tag, then publish GitHub release assets
./scripts/dev.sh verify-release   # Verify release bridge JAR/checksum assets exist
./scripts/dev.sh publish-pypi     # Rebuild checked Python dist and upload with Twine
./scripts/dev.sh publish-testpypi # Same gate, uploading to TestPyPI (needs TWINE_TEST_* env vars)
./scripts/dev.sh verify-testpypi  # Install current version from TestPyPI and smoke-test the CLI
./scripts/dev.sh docs             # Build documentation (mkdocs)
./scripts/dev.sh docs-serve       # Serve documentation locally
./scripts/dev.sh docs-gen         # Regenerate CLI reference from Typer app
./scripts/dev.sh skills [target]  # Symlink skills to agent dirs (codex|claude|vscode|all)
./scripts/dev.sh skills-validate  # Validate bundled Agent Skills
./scripts/dev.sh skills-codex     # Symlink skills into ~/.codex/skills
./scripts/dev.sh skills-vscode    # Symlink skills into this repo's .agents/skills
./scripts/dev.sh skills-claude    # Symlink skills into ~/.claude/skills
```

## Architecture

### Component Hierarchy

The system is organized into these layers:

1. **CLI Layer** (`src/android_emu_agent/cli/`)
   - `main.py`: Typer CLI entry point
   - `commands/`: Command groups (daemon, device, session, ui, action, wait, expect, app, system,
     artifact, trace, task, reliability, debug, file, emulator, skills)
   - `daemon_client.py`: Unix socket client for communicating with daemon
   - `utils.py`: Shared CLI helpers and timeout constants

2. **Daemon Layer** (`src/android_emu_agent/daemon/`)
   - `core.py`: Central coordinator (`DaemonCore`) that manages all subsystems
   - `server.py`: FastAPI server that exposes daemon functionality over Unix socket
   - `models.py`: Pydantic request/response models
   - `health.py`: `HealthMonitor` for device/daemon health checks

3. **Core Subsystems** (all instantiated in `DaemonCore`)
   - `device/manager.py`: Device discovery and management (via adbutils)
   - `device/session.py`: Session lifecycle and state (`SessionManager`)
   - `ui/snapshotter.py`: UI hierarchy parsing and snapshot generation
   - `ui/ref_resolver.py`: Ephemeral ref (`^g1a1`, `^g1a2`, etc.) to locator bundle mapping
   - `ui/context.py`: `ContextResolver` for activity/package/window/IME/dialog detection
   - `actions/executor.py`: Action dispatch (tap, swipe, text input)
   - `actions/wait.py`: Wait conditions (idle, text, element existence)
   - `actions/selector.py`: Selector types (RefSelector, TextSelector, IDSelector, DescSelector,
     CoordsSelector) for target resolution
   - `artifacts/manager.py`: Debug artifact collection (logs, screenshots, bundles)
   - `files/manager.py`: File transfer operations
   - `reliability/manager.py`: Advanced reliability/debugging commands
   - `debugger/manager.py`: Debugger sessions; `debugger/bridge_client.py` talks to the Kotlin JDI
     bridge (`jdi-bridge/`) over JSON-RPC
   - `tasks/manager.py`: JSON and `.aea` task scripts (`tasks/dsl.py` parses `.aea`)
   - `tracing/`: Trace archives, replay plans, and exports
   - `db/models.py`: SQLite-based session persistence (via aiosqlite)
   - `validation.py`: Input validation helpers (package names, URIs, emulator checks)
   - `errors.py`: Error definitions with remediation codes

### Key Architectural Concepts

**Ephemeral Refs**: The system generates element handles like `^g1a1`, `^g1a2` for each snapshot;
`g1` is the generation. `RefResolver` maps each ref to a `LocatorBundle`. A ref from an older
generation works, with a warning, only while its element is still in the latest snapshot.

**Snapshot Generations**: Each session maintains a `generation` counter that increments with each UI
snapshot. This enables:

- Stale ref detection (refs from old generations)
- Cleanup of old ref mappings (keeps last 3 generations)
- Debugging and time-travel capabilities

**Locator Bundles**: A bundle stores what the snapshot showed of an element (class, ID, content
description, text, label, bounds). Before an action, `ActionExecutor.locate()` looks for that
element on the current screen. Every stored name has to match (`LocatorBundle.matches()`), and the
action runs only if exactly one element is left. There is no fallback to a single name or to the old
position: that pressed the wrong button.

**Session State**: Sessions persist across daemon restarts via SQLite. Each session tracks:

- Device serial
- Current generation counter
- Last snapshot (in-memory for debugging)

**Communication Flow**: CLI → Unix Socket (`/tmp/android-emu-agent.sock`) → FastAPI daemon →
`DaemonCore` → Subsystem managers → Device (via ATX Server on port 7912)

## Code Patterns

### Style Conventions

- Python 3.11 target version
- Line length is 100 (enforced by ruff)
- Prefer `pathlib` over `os.path` (ruff PTH rules enabled)
- `snake_case` for modules/functions/vars, `PascalCase` for classes, tests as `test_*.py`
- Do not create, amend, or rewrite commits unless the user explicitly asks you to do so
- Commit messages follow Conventional Commits: `feat:`, `fix:`, `docs:`, etc.

### Error Handling

All errors are actionable with remediation codes. When adding new errors:

- Define in `src/android_emu_agent/errors.py`
- Include error code (e.g., `ERR_STALE_REF`)
- Provide remediation guidance in the error message

### Logging

Uses `structlog` for structured logging:

```python
import structlog
logger = structlog.get_logger()
logger.info("event_name", key=value, other_key=other_value)
```

### Async/Await

Daemon subsystems are async. Use `async def` for daemon methods, synchronous code for CLI commands.

### Type Checking

Strict type checking is enabled:

- All function signatures must have type annotations
- Use `from __future__ import annotations` for forward references
- Use `TYPE_CHECKING` guard for import-time circular dependencies
- External deps without types (uiautomator2, adbutils) are ignored in mypy overrides

### Pydantic Models

Request/response models in `daemon/models.py` use Pydantic for validation and serialization.

## Testing Strategy

- **Unit tests** (`tests/unit/`): Test individual components in isolation. Mock external
  dependencies (adbutils, uiautomator2).
- **Integration tests** (`tests/integration/`): Require running Android emulator. Mark with
  `@pytest.mark.integration`.
- Use `pytest-asyncio` for testing async code with `@pytest.mark.asyncio`.

## Dependencies

Core runtime:

- `fastapi` + `uvicorn`: Daemon server
- `typer`: CLI framework
- `httpx`: HTTP client for daemon communication over Unix socket
- `adbutils`: ADB protocol communication
- `uiautomator2`: Android UI automation (requires ATX Server on device)
- `lxml`: XML parsing for UI hierarchy
- `aiosqlite`: Async SQLite for session persistence
- `structlog`: Structured logging
- `pydantic`: Data validation

Dev-only:

- `pytest` + `pytest-asyncio` + `pytest-cov`: Testing
- `ruff`: Linting and formatting
- `mypy` + `pyright`: Type checking
- `lxml-stubs`: Type stubs for lxml
- `mkdocs`: Documentation site generation

## Project Structure Conventions

- `src/android_emu_agent/`: All source code (importable as `android_emu_agent` package)
- `tests/unit/`: Fast, isolated tests (no emulator required)
- `tests/integration/`: Tests requiring real Android emulator (`app/` is the small app they install)
- `scripts/`: Development helper scripts
- `skills/android-emu-agent/`: Agent skill for Codex, Claude Code, VS Code, and similar tools
- `docs/`: MkDocs source files for auto-generated CLI reference
- `AGENTS.md`: Companion guidelines (coding style, commit conventions, environment tips)

## Agent Skills Guidelines

Skills live in `skills/android-emu-agent/` and are consumed by coding agents (Claude Code, Codex,
etc.). Every line costs tokens and competes for the agent's context window. Write skills for agent
consumption, not human marketing.

Run `./scripts/dev.sh skills-validate` after changing skill frontmatter, routing, references, or
use-case documentation.

### Current Structure

```text
skills/android-emu-agent/
  SKILL.md                              # Entry point, quick start, decision guide
  agents/openai.yaml                    # Optional Codex UI metadata
  references/
    command-reference.md                # CLI command syntax and selectors
    core-loop.md                        # Observe-Act-Verify loop
    ui-automation-patterns.md           # UI interaction patterns (permissions, login, forms, etc.)
    behavioral-protocols.md             # Agent decision protocols (confirmation, inquiry vs. action)
    recovery.md                         # 3-level action failure recovery
    reliability.md                      # Crash/ANR triage workflows
    troubleshooting.md                  # Error reference and debug tips
    debugging.md                        # Debugger workflows (breakpoints, inspection, stepping)
    examples.md                         # End-to-end task walkthroughs
    workflow-examples.md                # Short workflow examples per feature (traces, grounding, etc.)
    files.md                            # File transfer workflows
```

### Keeping Skills in Sync

- When adding or modifying CLI commands, update `references/command-reference.md`.
- When adding new UI patterns (e.g., handling a new dialog type), add to
  `references/ui-automation-patterns.md`.
- When adding new behavioral rules, add to `references/behavioral-protocols.md`.
- When adding new reliability commands, update both `references/command-reference.md` (syntax) and
  `references/reliability.md` (triage workflows with output interpretation).
- Update `SKILL.md` decision guide if a new file is added or an existing file's scope changes.

### Writing Principles

These principles prevent the problems that required a full skills audit to fix:

**Write for agent retrieval, not human reading.**

- Every reference file must start with a `> **Read this file when**` header that tells the agent
  exactly when to load it.
- Section names must be descriptive and searchable. Use "Exit Info (Process Death Reasons)", not
  "Why Did It Die?". Use "Memory Pressure Simulation", not "Chaos Testing". Avoid marketing labels
  ("Hidden Gems"), conversational names, poetic names, or dramatic names.
- File names must signal content clearly. Use `ui-automation-patterns.md`, not `patterns.md`.

**One canonical location per concept.**

- Each piece of knowledge lives in exactly one file. Other files cross-reference it.
- `command-reference.md` owns command syntax. `reliability.md` owns triage workflows. Don't
  duplicate command syntax in workflow files.
- `ui-automation-patterns.md` owns UI interaction patterns. `examples.md` shows composed multi-step
  flows that use those patterns — it cross-references patterns, not copies them.
- If content appears in 2+ places, pick the canonical source and replace the others with a
  cross-reference line.

**No template files.**

- Templates (copy-pasteable flows with placeholders) are pure redundancy when the reference file
  already contains the same flow with concrete examples. Agents substitute values regardless.
- Instead, put the pattern in the reference file with a concrete example. The agent will adapt it.

**Provide decision context, not just command syntax.**

- For every group of commands, include _when_ to use them — not just _how_.
- For diagnostic commands (reliability, troubleshooting), provide a triage decision tree or ordered
  steps so the agent knows which command to run first.
- For commands with non-obvious output, add "Output interpretation" notes explaining what the key
  fields mean and what to do based on them.
- Replace vague labels like "Advanced (when needed)" with specific trigger conditions: "Use `--full`
  when the target element is not in the default interactive-only snapshot."

**Separate concerns into focused files.**

- Each file should serve one agent need. Don't mix UI interaction patterns with behavioral decision
  protocols in one file — an agent loading "how to handle a permission dialog" doesn't need 200
  lines about write-action confirmation.
- `examples.md` is for composed multi-step E2E walkthroughs only. Don't put behavioral protocol
  demonstrations there — those belong in `behavioral-protocols.md`.

**Use consistent syntax in all examples.**

- Refs always use the full form: `^g1a1`, `^<new_ref>`. Never `@ref` or `@submit`.
- Ordered lists use `1.` for every item (markdownlint MD029 rule in this repo).
- Run `./scripts/dev.sh md` after editing skills files to catch formatting issues.

## Important Notes

- Sessions persist across daemon restarts (stored in SQLite)
- Ref maps are kept in memory and in SQLite (last 3 generations per session)
- Artifacts are written to `~/.android-emu-agent/artifacts` by default
- Integration tests must be marked with `@pytest.mark.integration`
- All daemon communication happens over Unix socket at `/tmp/android-emu-agent.sock`
- Device communication uses ATX Server (uiautomator2) on port 7912
