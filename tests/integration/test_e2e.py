"""End-to-end checks on a running emulator, using the small app in ``app/``.

Run with ``./scripts/dev.sh test-integration``. Needs adb, the Android SDK build tools and a JDK.
Uses $ANDROID_SERIAL, or else the first running emulator. The daemon gets its own home and socket,
so your own sessions are left alone.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from android_emu_agent.device.manager import DeviceManager

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

APP = Path(__file__).parent / "app"
PACKAGE = "dev.androidemu.fixture"
CLI = str(Path(sys.executable).with_name("android-emu-agent"))


class Phone:
    """The test app, driven through the real CLI."""

    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.session = ""

    def run(self, *command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=60)

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run(CLI, *args)

    def ok(self, *args: str) -> dict[str, Any]:
        """Run a command that has to succeed and return its JSON."""
        result = self.cli(*args)
        if result.returncode != 0:
            raise RuntimeError(f"{args} failed:\n{result.stdout}{result.stderr}")
        return json.loads(result.stdout)

    def act(self, action: str, *args: str) -> subprocess.CompletedProcess[str]:
        return self.cli("action", action, self.session, *args)

    def open(self, page: int, option: str = "-W") -> None:
        activity = f"{PACKAGE}/.MainActivity"
        start = ["am", "start", "-S", option, "-n", activity, "--ei", "page", str(page)]
        self.run("adb", "shell", *start).check_returncode()

    def refs(self) -> dict[str, str]:
        """Take a snapshot and return each element's ref by label."""
        elements = self.ok("ui", "snapshot", self.session)["elements"]
        return {element["label"]: element["ref"] for element in elements}

    def last_pressed(self) -> str:
        prefix = "Last: "
        return next(
            label[len(prefix) :] for label in self.refs() if (label or "").startswith(prefix)
        )

    def debug(self, *args: str) -> dict[str, Any]:
        return self.ok("debug", *args, "--session", self.session, "--json")

    def stopped_in(self) -> str:
        """Wait until the debugger stops the app and return the method it stopped in."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for event in self.debug("events")["events"]:
                if event["type"] in {"breakpoint_hit", "exception_hit"}:
                    return event["method"]
        raise AssertionError("the debugger did not stop the app")


@pytest.fixture(scope="module")
def phone(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Phone]:
    if shutil.which("adb") is None:
        pytest.skip("adb is not on PATH")
    listed = subprocess.run(["adb", "devices"], capture_output=True, text=True, check=True).stdout
    emulators = re.findall(r"^(emulator-\d+)\tdevice$", listed, re.MULTILINE)
    serial = os.environ.get("ANDROID_SERIAL") or next(iter(emulators), None)
    if serial is None:
        pytest.skip("no emulator is running")

    sdks = [root for root in DeviceManager()._sdk_roots() if (root / "build-tools").is_dir()]
    if not sdks:
        pytest.skip("no Android SDK with build-tools found")

    build = tmp_path_factory.mktemp("app")
    subprocess.run([APP / "build.sh", sdks[0], build], check=True)

    # Not tmp_path: a Unix socket path has to stay under about 100 characters.
    home = Path(tempfile.mkdtemp(prefix="aea-", dir="/tmp"))
    isolated = {"HOME": str(home), "ANDROID_EMU_AGENT_SOCKET": str(home / "sock")}
    phone = Phone({**os.environ, **isolated, "ANDROID_SERIAL": serial})
    try:
        phone.run("adb", "uninstall", PACKAGE)  # Left behind by a run that was interrupted.
        phone.run("adb", "install", str(build / "app.apk")).check_returncode()
        phone.session = phone.ok("session", "start", "--device", serial, "--json")["session_id"]
        yield phone
    finally:
        phone.cli("daemon", "stop")
        phone.run("adb", "uninstall", PACKAGE)
        shutil.rmtree(home)


def test_login_flow(phone: Phone) -> None:
    phone.open(0)
    refs = phone.refs()
    phone.act("set-text", refs["Email"], "user@example.com").check_returncode()
    phone.act("set-text", refs["Password"], "secret").check_returncode()
    refs = phone.refs()
    assert {"user@example.com", "secret"} <= refs.keys()
    phone.act("tap", refs["Sign In"]).check_returncode()
    assert phone.last_pressed() == "Sign In"


def test_wait_selectors_match_text_and_button_state(phone: Phone, tmp_path: Path) -> None:
    phone.open(0)
    script = tmp_path / "wait.aea"
    script.write_text(
        'wait text "Sign" timeout_ms=3000\n'
        'wait exists text:"Sign In" enabled:true timeout_ms=3000\n'
        'wait gone text:"Sign In" enabled:false timeout_ms=3000\n'
    )
    report = phone.ok("task", "run", str(script), "--session", phone.session, "--json")
    assert report["passed"]


def test_stale_ref_still_presses_a_button_that_is_on_screen(phone: Phone) -> None:
    phone.open(1)
    ref = phone.refs()["Next"]
    phone.refs()
    phone.act("tap", ref).check_returncode()
    assert phone.last_pressed() == "Next"


@pytest.mark.parametrize("resnapshot", [False, True], ids=["current-ref", "stale-ref"])
@pytest.mark.parametrize("label", ["Next", "Cancel"], ids=["shared-id", "no-id"])
def test_ref_to_a_vanished_button_presses_nothing(
    phone: Phone, label: str, resnapshot: bool
) -> None:
    phone.open(1)
    ref = phone.refs()[label]
    phone.open(2)
    if resnapshot:
        phone.refs()
    phone.act("tap", ref)
    assert phone.last_pressed() == "none"


def test_set_text_on_a_button_does_not_press_it(phone: Phone) -> None:
    phone.open(0)
    phone.act("set-text", phone.refs()["Sign In"], "hello")
    assert phone.last_pressed() == "none"


def test_app_logs_keep_a_crash_after_relaunch(phone: Phone) -> None:
    phone.open(0)
    phone.act("tap", 'text:"Crash"').check_returncode()
    phone.open(0)
    filters = ["--app", PACKAGE, "--type", "errors", "--since", "5m ago"]
    log = phone.ok("artifact", "logs", "--session", phone.session, *filters, "--json")["path"]
    assert "IllegalStateException: fixture crash" in Path(log).read_text()


def test_snapshot_of_a_hung_app_does_not_end_in_a_traceback(phone: Phone) -> None:
    phone.open(0)
    phone.act("tap", 'text:"Hang"').check_returncode()
    phone.refs()


@pytest.fixture(scope="module")
def bridge() -> None:
    """Build the debugger bridge from this checkout."""
    project = Path(__file__).parents[2] / "jdi-bridge"
    subprocess.run([project / "gradlew", "-p", project, "-q", "shadowJar"], check=True)


@pytest.mark.usefixtures("bridge")
def test_breakpoints_stop_the_app_at_startup_and_on_a_click(phone: Phone) -> None:
    source = (APP / "MainActivity.java").read_text().splitlines()

    def set_breakpoint(code: str) -> None:
        line = next(number for number, text in enumerate(source, 1) if code in text)
        phone.debug("break", "set", f"{PACKAGE}.MainActivity", str(line))

    phone.ok("app", "launch", phone.session, PACKAGE, "--wait-debugger", "--json")
    phone.debug("attach", "--package", PACKAGE, "--keep-suspended")
    set_breakpoint("super.onCreate")
    set_breakpoint('button("Sign In"')
    phone.debug("resume")
    assert phone.stopped_in() == "onCreate"
    assert "last" in phone.debug("inspect", "this")["value"]["fields"]
    phone.debug("resume")
    assert phone.stopped_in() == "onCreate"  # The line that creates the listener,
    phone.debug("resume")
    phone.act("tap", 'text:"Sign In"').check_returncode()
    assert phone.stopped_in().startswith("lambda")  # and the listener on the same line.
    phone.debug("detach")


@pytest.mark.usefixtures("bridge")
def test_debugger_stops_where_the_app_crashes(phone: Phone) -> None:
    """Android catches what onCreate throws and throws it again, so it looks caught."""
    phone.open(3, "-D")
    phone.debug("attach", "--package", PACKAGE, "--keep-suspended")
    phone.debug("break-exception", "set", "--class", "*", "--no-caught", "--uncaught")
    phone.debug("resume")
    assert phone.stopped_in() == "onCreate"
    phone.debug("detach")
