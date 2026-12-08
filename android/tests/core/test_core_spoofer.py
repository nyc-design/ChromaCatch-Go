from __future__ import annotations

import asyncio

from core_fakes import FakeAdb, FakeBridgeServer

from ccdroid.bridge.client import BridgeClient
from ccdroid.location.geo import distance_m
from ccdroid.location.routes import LoopPath, ring
from ccdroid.location.spoofer import LocationSpoofer, Mover
from ccdroid.models import LatLon

HOME = LatLon(lat=40.7585, lon=-73.9855)


def location_commands(adb: FakeAdb) -> list[str]:
    return [command for command in adb.shell_commands if "set-test-provider-location" in command]


async def test_prepare_and_teleport_send_exact_commands() -> None:
    adb = FakeAdb()
    spoofer = LocationSpoofer(adb, interval_s=60)
    await spoofer.teleport(HOME)
    await spoofer.cleanup()
    commands = adb.shell_commands
    assert commands[:6] == [
        "dumpsys location | grep 'last location'",
        "appops set com.android.shell android:mock_location allow",
        "cmd location providers add-test-provider gps"
        " --supportsAltitude --supportsSpeed --supportsBearing",
        "cmd location providers set-test-provider-enabled gps true",
        "cmd location providers add-test-provider network"
        " --supportsAltitude --supportsSpeed --supportsBearing",
        "cmd location providers set-test-provider-enabled network true",
    ]
    # The teleport (and possibly the keep-alive's first tick) send one fix per provider.
    fix_pair = [
        f"cmd location providers set-test-provider-location {provider}"
        " --location 40.758500,-73.985500 --accuracy 5"
        for provider in ("gps", "network")
    ]
    fixes = commands[6:-2]
    assert fixes and len(fixes) % 2 == 0
    assert fixes == fix_pair * (len(fixes) // 2)
    assert commands[-2:] == [
        "cmd location providers remove-test-provider gps",
        "cmd location providers remove-test-provider network",
    ]
    assert not any(command.startswith("su") for command in commands)


async def test_a_secondary_provider_that_cannot_be_enabled_is_skipped() -> None:
    adb = FakeAdb()
    adb.respond("set-test-provider-enabled network", "", returncode=255)
    spoofer = LocationSpoofer(adb, interval_s=60)
    await spoofer.teleport(HOME)
    await spoofer.cleanup()
    assert not any("set-test-provider-location network" in c for c in adb.shell_commands)
    assert "cmd location providers remove-test-provider network" in adb.shell_commands


async def test_start_resumes_from_the_last_known_fix() -> None:
    adb = FakeAdb()
    adb.respond(
        "dumpsys location",
        "  last location=Location[gps 40.748400,-73.985700 hAcc=5.0 et=+1d]\n",
    )
    spoofer = LocationSpoofer(adb, providers=["gps"], interval_s=0.01)
    await spoofer.start()
    await asyncio.sleep(0.05)
    await spoofer.stop()
    assert spoofer.current == LatLon(lat=40.7484, lon=-73.9857)
    assert len(location_commands(adb)) >= 2  # re-sent continuously


async def test_walk_advances_holds_and_finishes_laps() -> None:
    adb = FakeAdb()
    spoofer = LocationSpoofer(adb, providers=["gps"], interval_s=0.01)
    path = LoopPath(ring(HOME, 5, sides=8))  # ~31 m loop
    # 3600 km/h = 1 m per ms, so two laps take ~60 ms.
    walk = asyncio.create_task(spoofer.walk(path, speed_kmh=360, laps=2))
    await asyncio.sleep(0.03)
    spoofer.hold()
    held_at = spoofer.walk_position_m
    await asyncio.sleep(0.05)
    assert spoofer.walk_position_m == held_at
    spoofer.release()
    result = await asyncio.wait_for(walk, 2)
    await spoofer.stop()
    assert not result.interrupted
    assert abs(result.laps - 2) < 1e-6
    assert spoofer.current is not None and distance_m(spoofer.current, path.start) < 0.5


async def test_teleport_interrupts_a_walk() -> None:
    spoofer = LocationSpoofer(FakeAdb(), providers=["gps"], interval_s=0.01)
    walk = asyncio.create_task(spoofer.walk(LoopPath(ring(HOME, 50)), speed_kmh=13))
    await asyncio.sleep(0.03)
    await spoofer.teleport(LatLon(lat=1, lon=2))
    result = await asyncio.wait_for(walk, 1)
    await spoofer.stop()
    assert result.interrupted
    assert spoofer.current == LatLon(lat=1, lon=2)


async def test_mover_answers_teleport_requests(bridge_server: FakeBridgeServer) -> None:
    adb = FakeAdb()
    spoofer = LocationSpoofer(adb, providers=["gps"], interval_s=60)
    bridge = BridgeClient(bridge_server.endpoint, name="bs1")
    mover = Mover(bridge, spoofer)
    mover.start()
    try:
        await bridge.wait_connected(2)
        target = LatLon(lat=40.7580, lon=-73.9855)
        reply = await bridge.teleport_request(target)
        assert reply == {"ok": True, "output": "moved"}
        moved = bridge_server.commands("moved")[0]["args"]
        assert moved == {"ok": True, "request": 1, "lat": 40.758, "lon": -73.9855}
        assert spoofer.current == target
        assert (
            "cmd location providers set-test-provider-location gps"
            " --location 40.758000,-73.985500 --accuracy 5" in adb.shell_commands
        )
    finally:
        await mover.stop()
        await bridge.close()
        await spoofer.stop()


async def test_mover_reports_failure_when_the_spoofer_fails(
    bridge_server: FakeBridgeServer,
) -> None:
    adb = FakeAdb()
    adb.respond("set-test-provider-enabled", "", returncode=255)
    spoofer = LocationSpoofer(adb, providers=["gps"], interval_s=60)
    bridge = BridgeClient(bridge_server.endpoint, name="bs1")
    mover = Mover(bridge, spoofer)
    mover.start()
    try:
        await bridge.wait_connected(2)
        reply = await bridge.teleport_request(HOME)
        assert reply["ok"] is False
        moved = bridge_server.commands("moved")[0]["args"]
        assert moved["ok"] is False and "test provider" in moved["error"]
    finally:
        await mover.stop()
        await bridge.close()
