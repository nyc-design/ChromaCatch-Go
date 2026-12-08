from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from core_fakes import FakeAdb, FakeBridgeServer

from ccdroid.bridge.client import BridgeClient
from ccdroid.config import Settings
from ccdroid.device.adb import Adb
from ccdroid.device.setup import SetupError, adapter_for
from ccdroid.device.setup.base import SAFE_SETTINGS
from ccdroid.models import DeviceKind


def healthy_adb(magisk_policy: str = "policy=2") -> FakeAdb:
    adb = FakeAdb()
    adb.respond(r"getprop ro.build.version.release", "13\n")
    adb.respond(r"su -c id", "uid=0(root) gid=0(root) context=u:r:magisk:s0\n")
    adb.respond(r"dumpsys package com.nianticlabs.pokemongo", "    versionName=0.439.0\n")
    adb.respond(r"dumpsys package dev.chromacatch.silphbridge", "    versionName=2.8.18-bridge.2\n")
    adb.respond(r"pm list packages -U", "package:dev.chromacatch.silphbridge uid:10234\n")
    adb.respond(r"SELECT policy", magisk_policy)
    adb.respond(r"appops get", "MOCK_LOCATION: allow; time=+1m\n")
    adb.respond(r"is-location-enabled", "true\n")
    return adb


def connector_for(server: FakeBridgeServer):  # noqa: ANN201 - a context-manager factory
    @asynccontextmanager
    async def connect(adb: Adb) -> AsyncIterator[BridgeClient]:
        client = BridgeClient(server.endpoint, name=adb.serial)
        try:
            await client.wait_connected(2)
            yield client
        finally:
            await client.close()

    return connect


@pytest.fixture
def safe_bridge(bridge_server: FakeBridgeServer) -> FakeBridgeServer:
    bridge_server.handlers["settings.get"] = lambda args: {"values": dict(SAFE_SETTINGS)}
    return bridge_server


async def test_all_checks_pass_on_a_healthy_device(safe_bridge: FakeBridgeServer) -> None:
    adapter = adapter_for(DeviceKind.BLUESTACKS_AIR, Settings(), connector_for(safe_bridge))
    report = await adapter.run_checks(healthy_adb())
    assert [check.id for check in report.checks] == [
        "adb",
        "root",
        "game",
        "bridge_app",
        "bridge_root",
        "bridge",
        "safe_settings",
        "location",
    ]
    assert all(check.ok for check in report.checks), [c for c in report.checks if not c.ok]
    assert (report.android_version, report.game_version, report.bridge_version) == (
        "13",
        "0.439.0",
        "2.8.18-bridge.2",
    )
    assert report.account == "ab_cd"


async def test_unsafe_settings_and_missing_magisk_grant_are_fixable(
    bridge_server: FakeBridgeServer,
) -> None:
    # hideTrainerName and enh.skipScenes default to true in SilphMod when never written.
    bridge_server.handlers["settings.get"] = lambda args: {"values": {"enh.fixLocation": True}}
    adapter = adapter_for(DeviceKind.ROOTED_PHONE, Settings(), connector_for(bridge_server))
    adb = healthy_adb(magisk_policy="")
    report = await adapter.run_checks(adb)
    assert not report.passed("bridge_root") and report.get("bridge_root").fixable  # type: ignore[union-attr]
    unsafe = report.get("safe_settings")
    assert unsafe is not None and not unsafe.ok and "enh.fixLocation" in unsafe.detail
    assert "hideTrainerName" in unsafe.detail and "enh.skipScenes" in unsafe.detail
    assert "engine.lightGraphics.5" not in unsafe.detail  # already off by default

    await adapter.fix(adb, "bridge_root")
    assert adb.shell_commands[-1] == (
        "su -c 'magisk --sqlite \"REPLACE INTO policies "
        "(uid,policy,until,logging,notification) VALUES(10234,2,0,1,1)\"'"
    )
    await adapter.fix(adb, "safe_settings")
    assert bridge_server.commands("settings.set")[0]["args"] == {"values": SAFE_SETTINGS}


async def test_unreachable_device_explains_how_to_enable_adb() -> None:
    adapter = adapter_for(DeviceKind.BLUESTACKS_AIR, Settings())
    report = await adapter.run_checks(FakeAdb(reachable=False))
    adb_check = report.checks[0]
    assert not adb_check.ok and adb_check.fixable
    assert "bst.enable_adb_access" in adb_check.detail
    assert all(check.detail.startswith("skipped") for check in report.checks[1:])


async def test_bridge_app_fix_installs_the_configured_apk(tmp_path) -> None:  # noqa: ANN001
    apk = tmp_path / "silphmod-bridge.apk"
    apk.write_bytes(b"apk")
    adb = FakeAdb()
    adapter = adapter_for(DeviceKind.BLUESTACKS_AIR, Settings(bridge_apk=apk))
    await adapter.fix(adb, "bridge_app")
    assert adb.commands[-1] == ("install", "-r", str(apk))
    with pytest.raises(SetupError):
        await adapter.fix(adb, "game")  # never installs or updates the game
