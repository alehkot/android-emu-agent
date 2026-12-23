"""A failed logcat must never become a successful (possibly empty) artifact."""

from unittest.mock import MagicMock

import pytest
from uiautomator2.abstract import ShellResponse

from android_emu_agent.artifacts.manager import ArtifactManager
from android_emu_agent.errors import AgentError


@pytest.mark.asyncio
@pytest.mark.parametrize("package", [None, "com.example.app"])
@pytest.mark.parametrize("output", ["logcat: Invalid time specified", "", "partial log data"])
async def test_failed_logcat_preserves_existing_destination(tmp_path, package, output):
    manager = ArtifactManager(tmp_path)
    destination = tmp_path / "logs.txt"
    destination.write_text("previous evidence")
    device = MagicMock()
    device.shell.return_value = ShellResponse(output, 1)

    with pytest.raises(AgentError) as error:
        await manager.pull_logs(device, "s-test", package=package, filename="logs.txt")

    assert error.value.code == "ERR_LOGCAT_FAILED"
    assert error.value.context["exit_code"] == 1
    assert error.value.context["output"] == output
    assert error.value.remediation
    assert destination.read_text() == "previous evidence"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["", "logcat: Invalid time specified", "normal log line"])
async def test_successful_logcat_preserves_output_even_when_it_looks_like_error(tmp_path, output):
    manager = ArtifactManager(tmp_path)
    device = MagicMock()
    device.shell.return_value = ShellResponse(output, 0)
    path = await manager.pull_logs(device, "s-test")
    assert path.read_text() == output


LOG = """\
--------- beginning of main
12-23 11:01:25.623  1000  1000 I ActivityManager: Start proc 21534:com.example.app/u0a224 for next
12-23 11:01:26.000 21534 21534 D Checkout: the cart is empty
12-23 11:01:26.001 21600 21600 D Checkout: another app
12-23 11:01:27.106 21534 21534 E AndroidRuntime: FATAL EXCEPTION: main
12-23 11:01:27.106 21534 21534 E AndroidRuntime: Process: com.example.app, PID: 21534
12-23 11:01:27.106 21534 21534 E AndroidRuntime: java.lang.IllegalStateException: boom
12-23 11:01:27.118  1000  1000 I ActivityManager: Process com.example.app (pid 21534) has died: fg TOP
12-23 11:01:27.200  1000  1000 I ActivityManager: Start proc 21700:com.example.app2/u0a225 for next
12-23 11:01:27.300 21700 21700 D Checkout: an app with a longer name
12-23 11:01:30.070 21582 21582 F libc    : Fatal signal 11 (SIGSEGV), code 0 in tid 21582
12-23 11:01:30.197 21613 21613 F DEBUG   : pid: 21582, tid: 21582, name: app  >>> com.example.app <<<
12-23 11:01:30.197 21613 21613 F DEBUG   : backtrace:
12-23 11:01:33.400 21629 21634 I Checkout: relaunched"""


def _device_with(log):
    device = MagicMock()
    device.shell.side_effect = lambda cmd: ShellResponse(
        f"21582 21629\n{log}" if cmd.startswith("pidof") else log, 0
    )
    return device


@pytest.mark.asyncio
async def test_package_logs_include_the_processes_that_crashed(tmp_path):
    """The crash is what the caller looks for, and the app has a new process by then."""
    path = await ArtifactManager(tmp_path).pull_logs(
        _device_with(LOG), "s-test", package="com.example.app"
    )
    kept = path.read_text().splitlines()
    other = ("beginning of", "another app", "a longer name")
    assert kept == [line for line in LOG.splitlines() if not any(text in line for text in other)]


@pytest.mark.asyncio
async def test_line_count_counts_the_lines_of_the_package(tmp_path):
    device = _device_with(LOG)
    path = await ArtifactManager(tmp_path).pull_logs(
        device, "s-test", package="com.example.app", since=2
    )
    assert path.read_text().splitlines() == LOG.splitlines()[-2:]
    assert " -t " not in device.shell.call_args_list[0].args[0]
