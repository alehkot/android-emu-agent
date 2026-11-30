"""ADB shutdown confirmation must not depend on unrelated device metadata."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from android_emu_agent.device.manager import DeviceInfo, DeviceManager
from android_emu_agent.errors import AgentError


@pytest.mark.asyncio
async def test_disconnect_checks_target_serial_without_probing_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adbutils

    manager = DeviceManager()
    target = "emulator-5554"
    peer = "emulator-5556"
    manager._devices[target] = DeviceInfo(target, "Target", 34, False, True)
    manager._adb_devices[target] = MagicMock()
    manager._u2_devices[target] = MagicMock()
    list_devices = MagicMock(return_value=[SimpleNamespace(serial=peer)])
    monkeypatch.setattr(adbutils.adb, "device_list", list_devices)

    async def stall_probe(_device: object) -> None:
        await asyncio.Future()

    probe = AsyncMock(side_effect=stall_probe)
    monkeypatch.setattr(manager, "_build_device_info", probe)

    run_adb = AsyncMock()
    monkeypatch.setattr(manager, "_run_adb", run_adb)
    await asyncio.wait_for(manager.emulator_stop(target), timeout=0.5)

    run_adb.assert_awaited_once_with(target, ["emu", "kill"])
    assert target not in manager._devices
    assert target not in manager._adb_devices
    assert target not in manager._u2_devices
    assert peer not in manager._devices
    probe.assert_not_awaited()
    list_devices.assert_called_once_with()


@pytest.mark.asyncio
async def test_disconnect_waits_for_target_then_preserves_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adbutils

    manager = DeviceManager()
    target = "emulator-5554"
    peer = "emulator-5556"
    target_info = DeviceInfo(target, "Target", 34, False, True)
    peer_info = DeviceInfo(peer, "Peer", 34, False, True)
    manager._devices.update({target: target_info, peer: peer_info})
    peer_connection = MagicMock()
    manager._adb_devices[peer] = peer_connection

    def list_serials() -> list[object]:
        if list_devices.call_count == 1:
            return [SimpleNamespace(serial=target), SimpleNamespace(serial=peer)]
        assert manager._devices[target] is target_info
        return [SimpleNamespace(serial=peer)]

    list_devices = MagicMock(side_effect=list_serials)
    monkeypatch.setattr(adbutils.adb, "device_list", list_devices)
    monkeypatch.setattr("android_emu_agent.device.manager.EMULATOR_BOOT_POLL_INTERVAL_S", 0)

    await asyncio.wait_for(manager._wait_for_emulator_disconnect(target, timeout_s=0.5), 1.0)

    assert manager._devices == {peer: peer_info}
    assert manager._adb_devices[peer] is peer_connection
    assert list_devices.call_count == 2


@pytest.mark.asyncio
async def test_stalled_disconnect_scan_reports_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = DeviceManager()
    interrupted = asyncio.Event()

    async def stall(*_args: object, **_kwargs: object) -> None:
        try:
            await asyncio.Future()
        finally:
            interrupted.set()

    monkeypatch.setattr("asyncio.to_thread", stall)
    target = "emulator-5554"
    manager._devices[target] = DeviceInfo(target, "Target", 34, False, True)
    with pytest.raises(AgentError) as caught:
        await asyncio.wait_for(
            manager._wait_for_emulator_disconnect(target, timeout_s=0.08), timeout=0.5
        )

    assert interrupted.is_set()
    assert caught.value.code == "ERR_TIMEOUT"
    assert caught.value.context["timeout_ms"] == 80
    assert caught.value.context["last_context"]["serial"] == target
    assert target in manager._devices


@pytest.mark.asyncio
async def test_disconnect_does_not_relabel_adb_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adbutils

    manager = DeviceManager()
    failure = TimeoutError("ADB list failed before the confirmation deadline")
    monkeypatch.setattr(adbutils.adb, "device_list", MagicMock(side_effect=failure))

    with pytest.raises(TimeoutError) as caught:
        await manager._wait_for_emulator_disconnect("emulator-5554", timeout_s=0.5)

    assert str(caught.value) == str(failure)
