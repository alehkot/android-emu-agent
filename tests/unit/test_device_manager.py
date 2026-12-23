"""Tests for DeviceManager."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from android_emu_agent.device.manager import DeviceInfo
from android_emu_agent.errors import AgentError, snapshot_failed_error


class TestSetRotation:
    """Tests for set_rotation."""

    @pytest.mark.asyncio
    async def test_set_portrait(self) -> None:
        """Should set rotation to portrait."""
        from android_emu_agent.device.manager import DeviceManager, Orientation

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_rotation("emulator-5554", Orientation.PORTRAIT)

        # Should disable auto-rotate and set rotation
        calls = [str(c) for c in mock_device.shell2.call_args_list]
        assert any("accelerometer_rotation" in c and "0" in c for c in calls)
        assert any("user_rotation" in c and "0" in c for c in calls)

    @pytest.mark.asyncio
    async def test_set_landscape(self) -> None:
        """Should set rotation to landscape."""
        from android_emu_agent.device.manager import DeviceManager, Orientation

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_rotation("emulator-5554", Orientation.LANDSCAPE)

        calls = [str(c) for c in mock_device.shell2.call_args_list]
        assert any("user_rotation" in c and "1" in c for c in calls)

    @pytest.mark.asyncio
    async def test_set_auto(self) -> None:
        """Should enable auto-rotate."""
        from android_emu_agent.device.manager import DeviceManager, Orientation

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_rotation("emulator-5554", Orientation.AUTO)

        calls = [str(c) for c in mock_device.shell2.call_args_list]
        assert any("accelerometer_rotation" in c and "1" in c for c in calls)


class TestSetWifi:
    """Tests for set_wifi."""

    @pytest.mark.asyncio
    async def test_enable_wifi(self) -> None:
        """Should enable WiFi."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_wifi("emulator-5554", enabled=True)

        mock_device.shell2.assert_called_once()
        call_arg = mock_device.shell2.call_args[0][0]
        assert "svc wifi enable" in call_arg

    @pytest.mark.asyncio
    async def test_disable_wifi(self) -> None:
        """Should disable WiFi."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_wifi("emulator-5554", enabled=False)

        call_arg = mock_device.shell2.call_args[0][0]
        assert "svc wifi disable" in call_arg


class TestSetMobile:
    """Tests for set_mobile."""

    @pytest.mark.asyncio
    async def test_enable_mobile(self) -> None:
        """Should enable mobile data."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_mobile("emulator-5554", enabled=True)

        call_arg = mock_device.shell2.call_args[0][0]
        assert "svc data enable" in call_arg

    @pytest.mark.asyncio
    async def test_disable_mobile(self) -> None:
        """Should disable mobile data."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_mobile("emulator-5554", enabled=False)

        call_arg = mock_device.shell2.call_args[0][0]
        assert "svc data disable" in call_arg


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["animations", "stay_awake", "wifi", "mobile", "rotation"])
async def test_refused_setting_is_not_reported_as_done(setting: str) -> None:
    """Some vendors block 'settings put' from adb until a developer option is on."""
    from android_emu_agent.device.manager import DeviceManager, Orientation

    manager = DeviceManager()
    device = MagicMock()
    device.shell2.return_value.returncode = 255
    device.shell2.return_value.output = (
        "\nException occurred while executing 'put':\n"
        "java.lang.SecurityException: Permission denial\n\tat com.android.providers.settings"
    )

    with (
        patch.object(manager, "get_adb_device", return_value=device),
        pytest.raises(AgentError) as exc_info,
    ):
        value = Orientation.PORTRAIT if setting == "rotation" else True
        await getattr(manager, f"set_{setting}")("emulator-5554", value)

    assert exc_info.value.code == "ERR_ADB_COMMAND"
    assert "SecurityException: Permission denial" in exc_info.value.message


class TestSetDoze:
    """Tests for set_doze."""

    @pytest.mark.asyncio
    async def test_enable_doze(self) -> None:
        """Should force device into doze."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_doze("emulator-5554", enabled=True)

        call_arg = mock_device.shell.call_args[0][0]
        assert "deviceidle force-idle" in call_arg

    @pytest.mark.asyncio
    async def test_disable_doze(self) -> None:
        """Should exit doze mode."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.set_doze("emulator-5554", enabled=False)

        call_arg = mock_device.shell.call_args[0][0]
        assert "deviceidle unforce" in call_arg


class TestAppInstall:
    """Tests for app_install."""

    @pytest.mark.asyncio
    async def test_install_default_flags(self, tmp_path) -> None:
        """Should install APK with replace enabled by default."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        apk = tmp_path / "app-debug.apk"
        apk.write_text("fake-apk", encoding="utf-8")
        run_adb = AsyncMock(
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="Success\n",
                stderr="",
            )
        )

        with (
            patch.object(manager, "get_adb_device", return_value=mock_device),
            patch.object(manager, "_run_adb", run_adb),
        ):
            output = await manager.app_install("emulator-5554", str(apk))

        assert output == "Success"
        run_adb.assert_awaited_once_with("emulator-5554", ["install", "-r", str(apk)])

    @pytest.mark.asyncio
    async def test_install_optional_flags(self, tmp_path) -> None:
        """Should include optional install flags when requested."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        apk = tmp_path / "app-release.apk"
        apk.write_text("fake-apk", encoding="utf-8")
        run_adb = AsyncMock(
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="Success\n",
                stderr="",
            )
        )

        with (
            patch.object(manager, "get_adb_device", return_value=mock_device),
            patch.object(manager, "_run_adb", run_adb),
        ):
            await manager.app_install(
                "emulator-5554",
                str(apk),
                replace=False,
                grant_permissions=True,
                allow_downgrade=True,
            )

        run_adb.assert_awaited_once_with(
            "emulator-5554",
            ["install", "-g", "-d", str(apk)],
        )


class TestAppUninstall:
    """Tests for app_uninstall."""

    @pytest.mark.asyncio
    async def test_uninstall_default_flags(self) -> None:
        """Should uninstall package without keeping data by default."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        run_adb = AsyncMock(
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="Success\n",
                stderr="",
            )
        )

        with (
            patch.object(manager, "get_adb_device", return_value=mock_device),
            patch.object(manager, "_run_adb", run_adb),
        ):
            output = await manager.app_uninstall("emulator-5554", "com.example.app")

        assert output == "Success"
        run_adb.assert_awaited_once_with("emulator-5554", ["uninstall", "com.example.app"])

    @pytest.mark.asyncio
    async def test_uninstall_keep_data_flag(self) -> None:
        """Should include keep-data flag when requested."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        run_adb = AsyncMock(
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="Success\n",
                stderr="",
            )
        )

        with (
            patch.object(manager, "get_adb_device", return_value=mock_device),
            patch.object(manager, "_run_adb", run_adb),
        ):
            await manager.app_uninstall("emulator-5554", "com.example.app", keep_data=True)

        run_adb.assert_awaited_once_with(
            "emulator-5554",
            ["uninstall", "-k", "com.example.app"],
        )


class TestAppLaunch:
    """Tests for app_launch."""

    @pytest.mark.asyncio
    async def test_launch_with_activity(self) -> None:
        """Should launch app with explicit activity."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_launch(
                "emulator-5554", "com.example.app", activity=".MainActivity"
            )

        call_arg = mock_device.shell2.call_args[0][0]
        assert "am start" in call_arg
        assert "com.example.app/.MainActivity" in call_arg
        assert result == ".MainActivity"

    @pytest.mark.asyncio
    async def test_launch_quotes_component(self) -> None:
        """Should quote the activity component before passing it to adb shell."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_launch("emulator-5554", "com.example.app", activity="MainActivity;id")

        call_arg = mock_device.shell2.call_args[0][0]
        assert "'com.example.app/.MainActivity;id'" in call_arg

    @pytest.mark.asyncio
    async def test_launch_wait_for_debugger(self) -> None:
        """Should add -D when debugger wait is requested."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_launch(
                "emulator-5554",
                "com.example.app",
                activity=".MainActivity",
                wait_for_debugger=True,
            )

        call_arg = mock_device.shell2.call_args[0][0]
        assert "am start -D -n" in call_arg

    @pytest.mark.asyncio
    async def test_launch_resolve_activity(self) -> None:
        """Should resolve launcher activity when not specified."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = (
            "1 activities found:\n  Activity #0:\n    priority=0 preferredOrder=0\n"
            "    com.example.app/.LauncherActivity\n"
        )
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_launch("emulator-5554", "com.example.app")

        assert result == ".LauncherActivity"


class TestAppForceStop:
    """Tests for app_force_stop."""

    @pytest.mark.asyncio
    async def test_force_stop(self) -> None:
        """Should force stop app."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_force_stop("emulator-5554", "com.example.app")

        call_arg = mock_device.shell.call_args[0][0]
        assert "am force-stop" in call_arg
        assert "com.example.app" in call_arg


class TestAppReset:
    """Tests for app_reset."""

    @pytest.mark.asyncio
    async def test_reset_quotes_package(self) -> None:
        """Should quote package names before passing them to adb shell."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_reset("emulator-5554", "com.example.app;id")

        call_arg = mock_device.shell2.call_args[0][0]
        assert call_arg == "pm clear 'com.example.app;id'"


class TestAppDeeplink:
    """Tests for app_deeplink."""

    @pytest.mark.asyncio
    async def test_deeplink_custom_scheme(self) -> None:
        """Should open custom scheme deeplink."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = (
            "Starting: Intent { act=android.intent.action.VIEW ... }"
        )

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_deeplink("emulator-5554", "myapp://deep/link")

        call_arg = mock_device.shell2.call_args[0][0]
        assert "am start" in call_arg
        assert "android.intent.action.VIEW" in call_arg
        assert "myapp://deep/link" in call_arg

    @pytest.mark.asyncio
    async def test_deeplink_https(self) -> None:
        """Should open https deeplink."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_deeplink("emulator-5554", "https://example.com/path")

        call_arg = mock_device.shell2.call_args[0][0]
        assert "https://example.com/path" in call_arg

    @pytest.mark.asyncio
    async def test_deeplink_wait_for_debugger(self) -> None:
        """Should include debugger wait flag for deeplink launch."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_deeplink(
                "emulator-5554",
                "https://example.com/path",
                wait_for_debugger=True,
            )

        call_arg = mock_device.shell2.call_args[0][0]
        assert "am start -D" in call_arg


class TestAppIntent:
    """Tests for app_start_intent."""

    @pytest.mark.asyncio
    async def test_start_intent_with_component_and_action(self) -> None:
        """Should start explicit intent command."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell2.return_value.returncode = 0
        mock_device.shell2.return_value.output = "Starting: Intent { ... }"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.app_start_intent(
                "emulator-5554",
                action="android.intent.action.MAIN",
                component="com.example.app/.MainActivity",
                package="com.example.app",
            )

        call_arg = mock_device.shell2.call_args[0][0]
        assert "android.intent.action.MAIN" in call_arg
        assert "com.example.app/.MainActivity" in call_arg
        assert call_arg.endswith("com.example.app")


class TestListPackages:
    """Tests for list_packages."""

    @pytest.mark.asyncio
    async def test_list_packages_all(self) -> None:
        """Should list all packages."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = "package:com.example\npackage:com.sample\n"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            packages = await manager.list_packages("emulator-5554", scope="all")

        assert packages == ["com.example", "com.sample"]
        call_arg = mock_device.shell.call_args[0][0]
        assert call_arg == "pm list packages"

    @pytest.mark.asyncio
    async def test_list_packages_system(self) -> None:
        """Should list system packages."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = ""

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.list_packages("emulator-5554", scope="system")

        call_arg = mock_device.shell.call_args[0][0]
        assert call_arg == "pm list packages -s"

    @pytest.mark.asyncio
    async def test_list_packages_third_party(self) -> None:
        """Should list third-party packages."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = ""

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            await manager.list_packages("emulator-5554", scope="third-party")

        call_arg = mock_device.shell.call_args[0][0]
        assert call_arg == "pm list packages -3"


class TestEmulatorSnapshot:
    """Tests for emulator snapshot methods."""

    @pytest.mark.asyncio
    async def test_list_avds(self) -> None:
        """Should list AVD names from emulator CLI output."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="Pixel_8_API_34\nTablet_API_33\n",
            stderr="",
        )

        with (
            patch.object(
                manager,
                "_resolve_sdk_tool",
                return_value=Path("/sdk/emulator/emulator"),
            ),
            patch.object(
                manager,
                "_run_host_command",
                AsyncMock(return_value=completed),
            ) as mock_run_host,
        ):
            avds = await manager.emulator_list_avds()

        assert avds == ["Pixel_8_API_34", "Tablet_API_33"]
        mock_run_host.assert_awaited_once_with(
            ["/sdk/emulator/emulator", "-list-avds"],
            tool="emulator",
        )

    @pytest.mark.asyncio
    async def test_emulator_start(self) -> None:
        """Should build emulator CLI args and wait for boot by default."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        process = MagicMock()
        process.pid = 4321

        with (
            patch.object(
                manager,
                "emulator_list_avds",
                AsyncMock(return_value=["Pixel_8_API_34"]),
            ),
            patch.object(
                manager,
                "_resolve_sdk_tool",
                return_value=Path("/sdk/emulator/emulator"),
            ),
            patch.object(
                manager,
                "_list_running_emulator_serials",
                AsyncMock(return_value=set()),
            ),
            patch.object(
                manager,
                "_spawn_emulator_process",
                AsyncMock(return_value=process),
            ) as mock_spawn,
            patch.object(
                manager,
                "_wait_for_new_emulator_serial",
                AsyncMock(return_value="emulator-5554"),
            ) as mock_wait_serial,
            patch.object(manager, "_wait_for_emulator_ready", AsyncMock()) as mock_wait_ready,
        ):
            result = await manager.emulator_start(
                "Pixel_8_API_34",
                snapshot="clean",
                no_snapshot_save=True,
                read_only=True,
                no_window=True,
                port=5554,
            )

        mock_spawn.assert_awaited_once_with(
            [
                "/sdk/emulator/emulator",
                "-avd",
                "Pixel_8_API_34",
                "-port",
                "5554",
                "-snapshot",
                "clean",
                "-no-snapshot-save",
                "-read-only",
                "-no-window",
            ],
            "Pixel_8_API_34",
        )
        mock_wait_serial.assert_awaited_once_with(
            "Pixel_8_API_34",
            set(),
            expected_serial="emulator-5554",
            process=process,
        )
        mock_wait_ready.assert_awaited_once_with("emulator-5554", timeout_s=180.0)
        assert result == {
            "avd_name": "Pixel_8_API_34",
            "serial": "emulator-5554",
            "pid": 4321,
            "wait_boot": True,
        }

    @pytest.mark.asyncio
    async def test_emulator_start_cleans_process_when_boot_fails(self) -> None:
        """A failed readiness check must not leave the spawned emulator running."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        process = MagicMock(pid=4321)

        with (
            patch.object(
                manager,
                "emulator_list_avds",
                AsyncMock(return_value=["Pixel_8_API_34"]),
            ),
            patch.object(
                manager,
                "_resolve_sdk_tool",
                return_value=Path("/sdk/emulator/emulator"),
            ),
            patch.object(
                manager,
                "_list_running_emulator_serials",
                AsyncMock(return_value=set()),
            ),
            patch.object(
                manager,
                "_spawn_emulator_process",
                AsyncMock(return_value=process),
            ),
            patch.object(
                manager,
                "_wait_for_new_emulator_serial",
                AsyncMock(return_value="emulator-5554"),
            ),
            patch.object(
                manager,
                "_wait_for_emulator_ready",
                AsyncMock(side_effect=RuntimeError("boot failed")),
            ),
            patch.object(
                manager,
                "_terminate_emulator_process",
                AsyncMock(),
            ) as terminate,
            pytest.raises(RuntimeError, match="boot failed"),
        ):
            await manager.emulator_start("Pixel_8_API_34")

        terminate.assert_awaited_once_with(process, "Pixel_8_API_34")

    @pytest.mark.asyncio
    async def test_emulator_start_rejects_unsupported_fixed_port(self) -> None:
        """Invalid ports should fail before querying AVDs or spawning a process."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        with (
            patch.object(manager, "emulator_list_avds", AsyncMock()) as list_avds,
            patch.object(manager, "_spawn_emulator_process", AsyncMock()) as spawn,
            pytest.raises(AgentError) as exc_info,
        ):
            await manager.emulator_start("Pixel_8_API_34", port=5555)

        assert exc_info.value.code == "ERR_INVALID_EMULATOR_PORT"
        list_avds.assert_not_awaited()
        spawn.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fixed_port_wait_ignores_other_new_emulators(self) -> None:
        """A concurrent emulator must not be mistaken for the requested fixed-port instance."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        process = MagicMock()
        process.poll.return_value = None
        running_serials = AsyncMock(
            side_effect=[
                {"emulator-5556"},
                {"emulator-5554", "emulator-5556"},
            ]
        )

        with (
            patch.object(manager, "_list_running_emulator_serials", running_serials),
            patch("asyncio.sleep", AsyncMock()),
        ):
            serial = await manager._wait_for_new_emulator_serial(
                "Pixel_8_API_34",
                set(),
                expected_serial="emulator-5554",
                process=process,
                timeout_s=1.0,
            )

        assert serial == "emulator-5554"
        assert running_serials.await_count == 2

    @pytest.mark.asyncio
    async def test_failed_emulator_cleanup_escalates_to_kill(self) -> None:
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        process = MagicMock(pid=4321)
        process.poll.return_value = None
        with patch(
            "asyncio.to_thread",
            AsyncMock(
                side_effect=[
                    subprocess.TimeoutExpired(cmd="emulator", timeout=5.0),
                    0,
                ]
            ),
        ) as to_thread:
            await manager._terminate_emulator_process(process, "Pixel_8_API_34")

        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        assert to_thread.await_count == 2

    @pytest.mark.asyncio
    async def test_emulator_stop(self) -> None:
        """Should stop a running emulator through adb emu kill."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        with (
            patch.object(manager, "evict_device", AsyncMock()) as mock_evict,
            patch.object(manager, "_run_adb", AsyncMock()) as mock_run_adb,
            patch.object(
                manager,
                "_wait_for_emulator_disconnect",
                AsyncMock(),
            ) as mock_wait_disconnect,
        ):
            await manager.emulator_stop("emulator-5554")

        mock_evict.assert_awaited_once_with("emulator-5554")
        mock_run_adb.assert_awaited_once_with("emulator-5554", ["emu", "kill"])
        mock_wait_disconnect.assert_awaited_once_with("emulator-5554")

    @pytest.mark.asyncio
    async def test_snapshot_save(self) -> None:
        """Should save emulator snapshot."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        with patch("asyncio.open_connection") as mock_conn:
            mock_reader = AsyncMock()
            mock_writer = MagicMock()
            mock_writer.drain = AsyncMock()
            mock_writer.wait_closed = AsyncMock()
            # Simulate console responses
            mock_reader.readline.side_effect = [
                b"Android Console: type 'help' for a list of commands\r\n",
                b"OK\r\n",
                b"OK\r\n",
            ]
            mock_conn.return_value = (mock_reader, mock_writer)

            await manager.emulator_snapshot_save("emulator-5554", "baseline")

            # Verify command was sent
            write_calls = [str(c) for c in mock_writer.write.call_args_list]
            assert any("avd snapshot save baseline" in c for c in write_calls)

    @pytest.mark.asyncio
    async def test_console_reads_until_exact_terminal_status(self) -> None:
        """Text containing OK must not be mistaken for the final protocol status."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console\r\n",
            b"OK\r\n",
            b"LOOKING for snapshot\r\n",
            b"still working\r\n",
            b"OK\r\n",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))):
            response = await manager._send_console_command(5554, "avd snapshot save baseline")

        assert response == "LOOKING for snapshot\nstill working\nOK"
        assert reader.readline.await_count == 5

    @pytest.mark.asyncio
    async def test_console_shapes_snapshot_failure_with_snapshot_name(self) -> None:
        """Snapshot console failures should retain the snapshot-specific error contract."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console\r\n",
            b"OK\r\n",
            b"KO: snapshot does not exist\r\n",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            pytest.raises(AgentError) as exc_info,
        ):
            await manager._send_console_command(5554, "avd snapshot load baseline")

        assert exc_info.value.code == "ERR_SNAPSHOT_FAILED"
        assert exc_info.value.context["name"] == "baseline"

    @pytest.mark.asyncio
    async def test_console_shapes_non_snapshot_failure_as_emulator_command(self) -> None:
        """AVD lifecycle failures must not masquerade as snapshot failures."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console\r\n",
            b"OK\r\n",
            b"KO: emulator cannot stop\r\n",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            pytest.raises(AgentError) as exc_info,
        ):
            await manager._send_console_command(5554, "avd stop")

        assert exc_info.value.code == "ERR_EMULATOR_COMMAND"
        assert exc_info.value.context["command"] == "avd stop"

    @pytest.mark.asyncio
    async def test_console_authenticates_when_required(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Authenticated consoles should receive the local token before the requested command."""
        from android_emu_agent.device import manager as manager_module
        from android_emu_agent.device.manager import DeviceManager

        token_path = tmp_path / ".emulator_console_auth_token"
        token_path.write_text("secret-token\n", encoding="utf-8")
        monkeypatch.setattr(manager_module, "EMULATOR_CONSOLE_AUTH_TOKEN_PATH", token_path)
        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console: Authentication required\r\n",
            b"OK\r\n",
            b"Android Console: type 'help' for a list of commands\r\n",
            b"OK\r\n",
            b"OK\r\n",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))):
            await manager._send_console_command(5554, "avd snapshot save baseline")

        assert [call.args[0] for call in writer.write.call_args_list] == [
            b"auth secret-token\n",
            b"avd snapshot save baseline\n",
        ]

    @pytest.mark.asyncio
    async def test_console_rejects_multiline_auth_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed credential must not be written to the line-oriented console."""
        from android_emu_agent.device import manager as manager_module
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        token_path = tmp_path / ".emulator_console_auth_token"
        token_path.write_text("secret\navd kill\n", encoding="utf-8")
        monkeypatch.setattr(manager_module, "EMULATOR_CONSOLE_AUTH_TOKEN_PATH", token_path)
        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console: Authentication required\r\n",
            b"OK\r\n",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            pytest.raises(AgentError) as exc_info,
        ):
            await manager._send_console_command(5554, "avd snapshot save baseline")

        assert exc_info.value.code == "ERR_CONSOLE_AUTH"
        writer.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_console_rejects_eof_before_terminal_status(self) -> None:
        """A partial response must fail instead of being accepted or silently truncated."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        reader = AsyncMock()
        reader.readline.side_effect = [
            b"Android Console\r\n",
            b"OK\r\n",
            b"saving snapshot\r\n",
            b"",
        ]
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            pytest.raises(AgentError) as exc_info,
        ):
            await manager._send_console_command(5554, "avd snapshot save baseline")

        assert exc_info.value.code == "ERR_EMULATOR_COMMAND"
        writer.close.assert_called_once_with()
        writer.wait_closed.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_snapshot_save_rejects_console_command_injection(self) -> None:
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        with (
            patch("asyncio.open_connection", AsyncMock()) as open_connection,
            pytest.raises(AgentError) as exc_info,
        ):
            await manager.emulator_snapshot_save("emulator-5554", "baseline\navd kill")

        assert exc_info.value.code == "ERR_INVALID_SNAPSHOT_NAME"
        open_connection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_console_rejects_multiline_command(self) -> None:
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()
        with (
            patch("asyncio.open_connection", AsyncMock()) as open_connection,
            pytest.raises(AgentError) as exc_info,
        ):
            await manager._send_console_command(5554, "avd snapshot save ok\navd kill")

        assert exc_info.value.code == "ERR_EMULATOR_COMMAND"
        open_connection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_snapshot_restore(self) -> None:
        """Should restore emulator snapshot via stop/load/start by default."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        with (
            patch.object(manager, "evict_device", AsyncMock()) as mock_evict,
            patch.object(manager, "_send_console_command", AsyncMock()) as mock_console,
            patch.object(manager, "_wait_for_emulator_ready", AsyncMock()) as mock_wait,
        ):
            await manager.emulator_snapshot_restore("emulator-5554", "baseline")

        mock_evict.assert_awaited_once_with("emulator-5554")
        assert mock_console.await_args_list == [
            call(5554, "avd stop"),
            call(5554, "avd snapshot load baseline"),
            call(5554, "avd start"),
        ]
        mock_wait.assert_awaited_once_with("emulator-5554")

    @pytest.mark.asyncio
    async def test_failed_snapshot_restore_does_not_leave_the_emulator_stopped(self) -> None:
        """A wrong snapshot name used to freeze the emulator until someone ran 'avd start'."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        error = snapshot_failed_error("typo", "KO: no such snapshot")
        with (
            patch.object(manager, "evict_device", AsyncMock()),
            patch.object(
                manager, "_send_console_command", AsyncMock(side_effect=[None, error, None])
            ) as mock_console,
            pytest.raises(AgentError) as exc_info,
        ):
            await manager.emulator_snapshot_restore("emulator-5554", "typo")

        assert exc_info.value is error
        assert mock_console.await_args_list[-1] == call(5554, "avd start")

    @pytest.mark.asyncio
    async def test_snapshot_restore_without_restart(self) -> None:
        """Should support live snapshot load without restarting."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        with (
            patch.object(manager, "evict_device", AsyncMock()) as mock_evict,
            patch.object(manager, "_send_console_command", AsyncMock()) as mock_console,
            patch.object(manager, "_wait_for_emulator_ready", AsyncMock()) as mock_wait,
            patch.object(manager, "refresh", AsyncMock()) as mock_refresh,
        ):
            await manager.emulator_snapshot_restore("emulator-5554", "baseline", restart=False)

        mock_evict.assert_awaited_once_with("emulator-5554")
        mock_console.assert_awaited_once_with(5554, "avd snapshot load baseline")
        mock_wait.assert_not_awaited()
        mock_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_wait_for_emulator_ready(self) -> None:
        """Should wait for ADB and boot completion after restart."""
        from android_emu_agent.device.manager import DeviceInfo, DeviceManager

        manager = DeviceManager()
        completed = [
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="0\n", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="1\n", stderr=""),
        ]

        target = DeviceInfo("emulator-5554", "Target", 35, False, True)
        discover = AsyncMock(return_value=target)
        with (
            patch.object(manager, "_run_adb", AsyncMock(side_effect=completed)) as mock_run_adb,
            patch.object(manager, "_discover_devices", discover),
            patch("asyncio.sleep", AsyncMock()) as mock_sleep,
        ):
            await manager._wait_for_emulator_ready("emulator-5554", timeout_s=5.0)

        assert [c.args for c in mock_run_adb.await_args_list] == [
            ("emulator-5554", ["wait-for-device"]),
            ("emulator-5554", ["shell", "getprop", "sys.boot_completed"]),
            ("emulator-5554", ["shell", "getprop", "sys.boot_completed"]),
        ]
        # All ADB calls share the monotonic readiness deadline and get short thread cleanup grace.
        budgets = [c.kwargs["timeout_s"] for c in mock_run_adb.await_args_list]
        assert budgets == sorted(budgets, reverse=True)
        assert all(5.0 < seconds <= 10.0 for seconds in budgets)
        discover.assert_awaited_once_with(only_serial="emulator-5554")
        mock_sleep.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_snapshot_not_emulator(self) -> None:
        """Should reject non-emulator serial."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()

        with pytest.raises(AgentError) as exc_info:
            await manager.emulator_snapshot_save("device-123", "baseline")

        assert exc_info.value.code == "ERR_NOT_EMULATOR"


class TestEvictDevice:
    """Tests for evict_device."""

    @pytest.mark.asyncio
    async def test_evict_clears_connections(self) -> None:
        """Should clear cached adb and u2 connections."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        # Simulate cached connections
        manager._adb_devices["emulator-5554"] = MagicMock()
        manager._u2_devices["emulator-5554"] = MagicMock()

        await manager.evict_device("emulator-5554")

        assert "emulator-5554" not in manager._adb_devices
        assert "emulator-5554" not in manager._u2_devices

    @pytest.mark.asyncio
    async def test_evict_preserves_device_info(self) -> None:
        """Should preserve device info dict."""
        from android_emu_agent.device.manager import DeviceInfo, DeviceManager

        manager = DeviceManager()
        info = DeviceInfo(
            serial="emulator-5554",
            model="sdk_phone",
            sdk_version=30,
            is_rooted=False,
            is_emulator=True,
        )
        manager._devices["emulator-5554"] = info
        manager._adb_devices["emulator-5554"] = MagicMock()

        await manager.evict_device("emulator-5554")

        assert "emulator-5554" in manager._devices
        assert manager._devices["emulator-5554"] == info

    @pytest.mark.asyncio
    async def test_evict_nonexistent_device(self) -> None:
        """Should handle evicting device with no cached connections."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        # Should not raise
        await manager.evict_device("nonexistent-device")


class TestAppCurrent:
    """Tests for app_current."""

    @pytest.mark.asyncio
    async def test_app_current_parses_android_36_top_resumed_activity(self) -> None:
        """Should parse Android 36's topResumedActivity field."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = (
            "topResumedActivity=ActivityRecord{123 u0 com.example.app/.MainActivity t77}"
        )

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_current("emulator-5554")

        assert result["package"] == "com.example.app"
        assert result["activity"] == ".MainActivity"
        assert result["component"] == "com.example.app/.MainActivity"
        assert "-m 1" not in mock_device.shell.call_args.args[0]

    @pytest.mark.asyncio
    async def test_app_current_returns_one_clean_line(self) -> None:
        """Should select one component line from multi-field dumpsys output."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = "\n".join(
            [
                "topResumedActivity=ActivityRecord{123 u0 com.example.app/.MainActivity t77}",
                "mFocusedApp=ActivityRecord{123 u0 com.example.app/.MainActivity t77}",
            ]
        )

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_current("emulator-5554")

        assert result["line"] == (
            "topResumedActivity=ActivityRecord{123 u0 com.example.app/.MainActivity t77}"
        )

    @pytest.mark.asyncio
    async def test_app_current_falls_back_to_window_focus(self) -> None:
        """Should use the focused window when activity fields are unavailable."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.side_effect = [
            "",
            "mCurrentFocus=Window{abc u0 com.example.app/com.example.app.MainActivity}",
        ]

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_current("emulator-5554")

        assert result["package"] == "com.example.app"
        assert result["activity"] == "com.example.app.MainActivity"
        assert result["component"] == "com.example.app/com.example.app.MainActivity"


class TestAppTaskStack:
    """Tests for app_task_stack."""

    @pytest.mark.asyncio
    async def test_app_task_stack_runs_dumpsys_activity_activities(self) -> None:
        """Should query task stack using dumpsys activity activities."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = "TASK 77: com.example.app/.MainActivity"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            output = await manager.app_task_stack("emulator-5554")

        assert "TASK 77" in output
        call_arg = mock_device.shell.call_args[0][0]
        assert call_arg == "dumpsys activity activities"


class TestAppResolveIntent:
    """Tests for app_resolve_intent."""

    @pytest.mark.asyncio
    async def test_app_resolve_intent_parses_component(self) -> None:
        """Should parse resolved component from resolve-activity output."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = (
            "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
            "com.example.app/.DeepLinkActivity"
        )

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_resolve_intent(
                "emulator-5554",
                action="android.intent.action.VIEW",
                data_uri="https://example.com/item",
                package="com.example.app",
            )

        assert result.component == "com.example.app/.DeepLinkActivity"
        call_arg = mock_device.shell.call_args[0][0]
        assert "cmd package resolve-activity --brief" in call_arg
        assert "android.intent.action.VIEW" in call_arg
        assert "https://example.com/item" in call_arg

    @pytest.mark.asyncio
    async def test_app_resolve_intent_handles_not_found(self) -> None:
        """Should keep resolved component empty when nothing matches."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        mock_device = MagicMock()
        mock_device.shell.return_value = "No activity found"

        with patch.object(manager, "get_adb_device", return_value=mock_device):
            result = await manager.app_resolve_intent(
                "emulator-5554",
                action="android.intent.action.VIEW",
            )

        assert result.component is None


class TestDiscoverDevices:
    """Tests for device discovery orchestration."""

    @staticmethod
    def _fake_adb(serials: list[str]) -> MagicMock:
        """Build a fake adbutils client listing the given serials."""
        devices = []
        for serial in serials:
            device = MagicMock()
            device.serial = serial
            devices.append(device)
        adb = MagicMock()
        adb.device_list.return_value = devices
        return adb

    @staticmethod
    def _info(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            model="Pixel",
            sdk_version=34,
            is_rooted=False,
            is_emulator=True,
        )

    @pytest.mark.asyncio
    async def test_probe_does_not_hold_state_lock(self) -> None:
        """A slow probe must leave the state lock free for other callers."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        probing = asyncio.Event()
        release = asyncio.Event()

        async def _slow_probe(device: MagicMock) -> object:
            probing.set()
            await release.wait()
            return self._info(device.serial)

        with (
            patch("adbutils.adb", self._fake_adb(["emulator-5556"])),
            patch.object(manager, "_build_device_info", side_effect=_slow_probe),
        ):
            task = asyncio.create_task(manager._discover_devices())
            await asyncio.wait_for(probing.wait(), timeout=2)

            # The probe is in flight; the state lock must still be acquirable.
            await asyncio.wait_for(manager._lock.acquire(), timeout=2)
            manager._lock.release()

            release.set()
            await asyncio.wait_for(task, timeout=2)

        assert "emulator-5556" in manager._devices

    @pytest.mark.asyncio
    async def test_probes_run_concurrently(self) -> None:
        """One slow device must not delay probing of its peers."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        started: list[str] = []
        both_started = asyncio.Event()

        async def _probe(device: MagicMock) -> object:
            started.append(device.serial)
            if len(started) == 2:
                both_started.set()
            # Deadlocks unless both probes are in flight at the same time.
            await asyncio.wait_for(both_started.wait(), timeout=2)
            return self._info(device.serial)

        with (
            patch("adbutils.adb", self._fake_adb(["emulator-5554", "emulator-5556"])),
            patch.object(manager, "_build_device_info", side_effect=_probe),
        ):
            await asyncio.wait_for(manager._discover_devices(), timeout=3)

        assert sorted(started) == ["emulator-5554", "emulator-5556"]
        assert sorted(manager._devices) == ["emulator-5554", "emulator-5556"]

    @pytest.mark.asyncio
    async def test_frozen_device_blocks_neither_the_start_nor_its_peers(self) -> None:
        """One frozen emulator used to keep the daemon from starting for up to ten minutes."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        async def _probe(device: MagicMock) -> object:
            if device.serial == "frozen":
                await asyncio.Event().wait()
            return self._info(device.serial)

        with (
            patch("adbutils.adb", self._fake_adb(["frozen", "emulator-5554"])),
            patch.object(manager, "_build_device_info", side_effect=_probe),
        ):
            await asyncio.wait_for(manager.start(), timeout=2)
            info = await asyncio.wait_for(manager.refresh("emulator-5554"), timeout=2)
            assert info is not None
            assert info.serial == "emulator-5554"
            async with asyncio.timeout(2):
                while "emulator-5554" not in manager._devices:
                    await asyncio.sleep(0)
            await manager.stop()

    @pytest.mark.asyncio
    async def test_failed_probe_skips_only_that_device(self) -> None:
        """A device that fails probing must not block registration of the others."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        async def _probe(device: MagicMock) -> object:
            if device.serial == "emulator-5556":
                raise RuntimeError("device wedged")
            return self._info(device.serial)

        with (
            patch("adbutils.adb", self._fake_adb(["emulator-5554", "emulator-5556"])),
            patch.object(manager, "_build_device_info", side_effect=_probe),
        ):
            await manager._discover_devices()

        assert "emulator-5554" in manager._devices
        assert "emulator-5556" not in manager._devices
        assert "emulator-5556" not in manager._adb_devices

    @pytest.mark.asyncio
    async def test_disconnected_devices_are_evicted(self) -> None:
        """Devices missing from the listing must be dropped from all caches."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        manager._devices["emulator-9999"] = self._info("emulator-9999")
        manager._adb_devices["emulator-9999"] = MagicMock()
        manager._u2_devices["emulator-9999"] = MagicMock()

        with (
            patch("adbutils.adb", self._fake_adb(["emulator-5554"])),
            patch.object(manager, "_build_device_info", side_effect=lambda d: self._info(d.serial)),
        ):
            await manager._discover_devices()

        assert "emulator-9999" not in manager._devices
        assert "emulator-9999" not in manager._adb_devices
        assert "emulator-9999" not in manager._u2_devices

    @pytest.mark.asyncio
    async def test_root_check_uses_bounded_timeout(self) -> None:
        """Root detection must bound the shell call so a prompting device cannot hang."""
        from android_emu_agent.device.manager import DEVICE_ROOT_CHECK_TIMEOUT_S, DeviceManager

        manager = DeviceManager()
        device = MagicMock()
        device.shell.return_value = "uid=0(root) gid=0(root)"

        assert await manager._check_root(device) is True
        assert device.shell.call_args.kwargs["timeout"] == DEVICE_ROOT_CHECK_TIMEOUT_S

    @pytest.mark.asyncio
    async def test_root_check_survives_timeout(self) -> None:
        """A timing-out root check reports unrooted instead of propagating."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        device = MagicMock()
        device.shell.side_effect = TimeoutError("su timed out")

        assert await manager._check_root(device) is False

    @pytest.mark.asyncio
    async def test_root_check_accepts_aosp_su_syntax(self) -> None:
        """AOSP su on emulator images rejects -c; detection must retry as su 0."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        device = MagicMock()
        device.shell.side_effect = ["su: invalid uid/gid '-c'", "uid=0(root) gid=0(root)"]

        assert await manager._check_root(device) is True
        assert device.shell.call_args.args[0] == "su 0 sh -c id"

    @pytest.mark.asyncio
    async def test_root_check_does_not_retry_denied_su(self) -> None:
        """A denied su -c is unrooted; only the AOSP syntax rejection retries."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        device = MagicMock()
        device.shell.return_value = "Permission denied"

        assert await manager._check_root(device) is False
        device.shell.assert_called_once()

    @pytest.mark.asyncio
    async def test_props_use_bounded_timeout(self) -> None:
        """Property reads must bound the shell call rather than inherit adbutils' 600s."""
        from android_emu_agent.device.manager import DEVICE_PROP_TIMEOUT_S, DeviceManager

        manager = DeviceManager()
        device = MagicMock()
        device.serial = "emulator-5554"
        device.shell.return_value = "34"

        with patch.object(manager, "_check_root", return_value=False):
            info = await manager._build_device_info(device)

        assert info.sdk_version == 34
        assert device.shell.call_args.kwargs["timeout"] == DEVICE_PROP_TIMEOUT_S
        assert all(
            c.kwargs.get("timeout") == DEVICE_PROP_TIMEOUT_S for c in device.shell.call_args_list
        )


class TestConnectionCaching:
    """Tests for cache-first device accessors."""

    @staticmethod
    def _info(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            model="Pixel",
            sdk_version=34,
            is_rooted=False,
            is_emulator=True,
        )

    @pytest.mark.asyncio
    async def test_cached_device_skips_discovery(self) -> None:
        """A known, connected device must not trigger an ADB discovery round trip."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        manager._devices["emulator-5554"] = self._info("emulator-5554")
        connection = MagicMock()
        manager._u2_devices["emulator-5554"] = connection

        with patch.object(manager, "_discover_devices", new=AsyncMock()) as discover:
            result = await manager.get_u2_device("emulator-5554")

        assert result is connection
        discover.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_serial_triggers_discovery(self) -> None:
        """An unknown serial must still refresh before reporting the device missing."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()

        with patch.object(manager, "_discover_devices", new=AsyncMock()) as discover:
            result = await manager.get_u2_device("emulator-9999")

        assert result is None
        discover.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_misses_connect_once(self) -> None:
        """Concurrent cache misses must share a single connection attempt."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        manager._devices["emulator-5554"] = self._info("emulator-5554")
        connects = 0

        def _connect(_serial: str) -> MagicMock:
            nonlocal connects
            connects += 1
            return MagicMock()

        fake_u2 = MagicMock()
        fake_u2.connect.side_effect = _connect

        with (
            patch.dict("sys.modules", {"uiautomator2": fake_u2}),
            patch.object(manager, "_discover_devices", new=AsyncMock()),
        ):
            results = await asyncio.gather(
                *(manager.get_u2_device("emulator-5554") for _ in range(5))
            )

        assert connects == 1
        assert all(result is results[0] for result in results)

    @pytest.mark.asyncio
    async def test_device_lost_during_connect_returns_none(self) -> None:
        """A device evicted while connecting must not be cached."""
        from android_emu_agent.device.manager import DeviceManager

        manager = DeviceManager()
        manager._devices["emulator-5554"] = self._info("emulator-5554")

        def _connect(_serial: str) -> MagicMock:
            manager._devices.pop("emulator-5554", None)
            return MagicMock()

        fake_u2 = MagicMock()
        fake_u2.connect.side_effect = _connect

        with (
            patch.dict("sys.modules", {"uiautomator2": fake_u2}),
            patch.object(manager, "_discover_devices", new=AsyncMock()),
        ):
            result = await manager.get_u2_device("emulator-5554")

        assert result is None
        assert "emulator-5554" not in manager._u2_devices


class TestSubprocessTimeouts:
    """Tests that host-side processes are bounded."""

    @pytest.mark.asyncio
    async def test_run_adb_passes_timeout(self) -> None:
        """adb runs must carry an explicit timeout rather than blocking forever."""
        from android_emu_agent.device.manager import ADB_COMMAND_TIMEOUT_S, DeviceManager

        manager = DeviceManager()
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with (
            patch("shutil.which", return_value="/usr/bin/adb"),
            patch("subprocess.run", return_value=completed) as run,
        ):
            await manager._run_adb("emulator-5554", ["shell", "echo"])

        assert run.call_args.kwargs["timeout"] == ADB_COMMAND_TIMEOUT_S

    @pytest.mark.asyncio
    async def test_run_adb_timeout_raises_actionable_error(self) -> None:
        """A timed-out adb run surfaces ERR_TIMEOUT instead of leaking TimeoutExpired."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()

        with (
            patch("shutil.which", return_value="/usr/bin/adb"),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="adb", timeout=1.0)),
            pytest.raises(AgentError) as excinfo,
        ):
            await manager._run_adb("emulator-5554", ["shell", "echo"])

        assert excinfo.value.code == "ERR_TIMEOUT"
        assert excinfo.value.context["operation"] == "adb shell echo"

    @pytest.mark.asyncio
    async def test_run_host_command_passes_timeout(self) -> None:
        """SDK tool runs must carry an explicit timeout."""
        from android_emu_agent.device.manager import SDK_TOOL_TIMEOUT_S, DeviceManager

        manager = DeviceManager()
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with patch("subprocess.run", return_value=completed) as run:
            await manager._run_host_command(["emulator", "-list-avds"], tool="emulator")

        assert run.call_args.kwargs["timeout"] == SDK_TOOL_TIMEOUT_S

    @pytest.mark.asyncio
    async def test_run_host_command_timeout_raises_actionable_error(self) -> None:
        """A hung SDK tool surfaces ERR_TIMEOUT."""
        from android_emu_agent.device.manager import DeviceManager
        from android_emu_agent.errors import AgentError

        manager = DeviceManager()

        with (
            patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="emulator", timeout=1.0),
            ),
            pytest.raises(AgentError) as excinfo,
        ):
            await manager._run_host_command(["emulator", "-list-avds"], tool="emulator")

        assert excinfo.value.code == "ERR_TIMEOUT"
