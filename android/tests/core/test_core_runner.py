from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from core_fakes import FakeAdb, FakeBridgeServer, sighting_fields

from ccdroid.bridge.client import BridgeClient
from ccdroid.config import Settings
from ccdroid.models import DeviceState, EventKind, PlatformEvent, Run, RunState, SetupCheck
from ccdroid.platform import CorePlatform
from ccdroid.recipes import ParamError
from ccdroid.runs import RunStartError

ROUTE = "ring:40.7829,-73.9654,150"


async def wait_until(condition: Callable[[], bool], timeout_s: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@pytest.fixture
async def platform(tmp_path: Path, bridge_server: FakeBridgeServer) -> AsyncIterator[CorePlatform]:
    pending: set[asyncio.Task[None]] = set()
    start_outcomes = bridge_server.start_outcomes

    def mode_start(args: dict[str, Any]) -> dict[str, Any]:
        # Script per attempt: "fail" ends the session like the device's first cold start did.
        outcome = start_outcomes.pop(0) if start_outcomes else "active"

        async def report() -> None:
            await asyncio.sleep(0.02)
            await bridge_server.emit(
                "status", state="running", mode=args["mode"], phase="Preparing game visuals…"
            )
            if outcome == "fail":
                await bridge_server.emit(
                    "status",
                    state="idle",
                    mode=args["mode"],
                    finished=True,
                    reason="Native startup failed: native_initialization_rejected",
                    startup={"state": "failed", "attempts": 10, "failures": 10},
                )
            else:
                await bridge_server.emit(
                    "status",
                    state="running",
                    mode=args["mode"],
                    phase="Active",
                    startup={"state": "connected"},
                )

        task = asyncio.get_running_loop().create_task(report())
        pending.add(task)
        task.add_done_callback(pending.discard)
        return {"mode": args["mode"], "route": "app"}

    bridge_server.handlers["mode.start"] = mode_start
    bridge_server.handlers["mode.stop"] = lambda args: {"was_running": True, "stopped": True}
    devices = [{"id": "bs1", "serial": "127.0.0.1:5555", "kind": "bluestacks_air"}]
    (tmp_path / "devices.json").write_text(json.dumps(devices))
    settings = Settings(data_dir=tmp_path, fix_interval_s=0.02)
    adb = FakeAdb()
    core = CorePlatform(
        settings,
        adb_factory=lambda serial: adb,
        bridge_factory=lambda device, device_adb: BridgeClient(
            bridge_server.endpoint, name=device.id, reconnect_delays_s=(0.01,)
        ),
    )
    await core.start(health_loop=False)
    device = core.devices.get("bs1")
    device.checks = [SetupCheck(id="adb", title="adb reachable", ok=True)]
    device.state = DeviceState.READY
    try:
        yield core
    finally:
        await core.close()


async def test_patrol_holds_alerts_pauses_and_resumes_on_a_matching_sighting(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    published: list[PlatformEvent] = []
    async with platform.bus.subscribe() as events:

        async def collect() -> None:
            async for event in events:
                published.append(event)

        collector = asyncio.create_task(collect())
        run = await platform.runs.start(
            "patrol", ["bs1"], {"route": ROUTE, "targets": "shiny Latias", "speed_kmh": "36"}
        )
        assert platform.devices.get("bs1").state == DeviceState.BUSY
        spoofer = platform.devices.runtime("bs1").spoofer
        await wait_until(lambda: spoofer.walking)
        assert bridge_server.commands("scanner.set")[0]["args"]["filters"] == 1 | 2 | 8
        assert bridge_server.commands("mode.start")[0]["args"] == {"mode": 5}

        await bridge_server.emit(
            "sighting", **sighting_fields(encounter_id="1", name="Pidgey", species_id=16)
        )
        await bridge_server.emit("sighting", **sighting_fields())
        await wait_until(lambda: run.state == RunState.PAUSED)

        finds = platform.runs.finds(run.id)
        assert len(finds) == 1
        assert finds[0].rule == "shiny latias" and finds[0].held
        assert finds[0].sighting.name == "Latias"
        assert run.device_states["bs1"] == RunState.PAUSED
        assert run.counters["bs1"]["sightings"] == 2 and run.counters["bs1"]["finds"] == 1
        assert spoofer.held
        held_at = spoofer.walk_position_m
        await asyncio.sleep(0.1)
        assert spoofer.walk_position_m == held_at  # the walk stays put while paused

        await platform.runs.resume(run.id, "bs1")
        assert run.state == RunState.RUNNING and not spoofer.held
        await wait_until(lambda: (spoofer.walk_position_m or 0) > (held_at or 0))

        await platform.runs.stop(run.id)
        collector.cancel()

    assert run.state == RunState.STOPPED and run.ended_at is not None
    assert len(bridge_server.commands("mode.stop")) == 2  # first step and the finally step
    device = platform.devices.get("bs1")
    assert device.run_id is None and device.state == DeviceState.READY
    kinds = [event.kind for event in published]
    assert kinds.count(EventKind.SIGHTING) == 2
    assert kinds.count(EventKind.FIND) == 1
    run_states = [event.payload.state for event in published if isinstance(event.payload, Run)]
    assert RunState.PAUSED in run_states and run_states[-1] == RunState.STOPPED


async def test_patrol_checks_scans_and_dedupes_them_against_sightings(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    published: list[PlatformEvent] = []
    async with platform.bus.subscribe({EventKind.SIGHTING, EventKind.FIND}) as events:

        async def collect() -> None:
            async for event in events:
                published.append(event)

        collector = asyncio.create_task(collect())
        run = await platform.runs.start(
            "patrol",
            ["bs1"],
            {"route": ROUTE, "targets": "any Galarian Zapdos", "report_all": "true"},
        )
        spoofer = platform.devices.runtime("bs1").spoofer
        await wait_until(lambda: spoofer.walking)
        settings_writes = [command["args"] for command in bridge_server.commands("settings.set")]
        assert {"enh.scanner.reportAll": True} in [args.get("values") for args in settings_writes]

        # A plain scan that matches no rule is only counted.
        await bridge_server.emit(
            "scan", **sighting_fields(encounter_id="1", name="Pidgey", shiny=False, traits=0)
        )
        zapdos = sighting_fields(
            encounter_id="2", name="Galarian Zapdos", species_id=145, shiny=False, traits=0
        )
        await bridge_server.emit("scan", **zapdos)
        await wait_until(lambda: run.state == RunState.PAUSED)
        # The scanner's own `sighting` for the same encounter must not alert twice.
        await bridge_server.emit("sighting", **zapdos)
        await asyncio.sleep(0.1)

        counters = run.counters["bs1"]
        assert counters["scanned"] == 2 and counters["sightings"] == 1
        assert counters["finds"] == 1
        finds = platform.runs.finds(run.id)
        assert [find.sighting.name for find in finds] == ["Galarian Zapdos"]
        assert not finds[0].sighting.matched_filter
        await platform.runs.stop(run.id)
        collector.cancel()

    kinds = [event.kind for event in published]
    assert kinds.count(EventKind.SIGHTING) == 1
    assert kinds.count(EventKind.FIND) == 1


async def test_teleport_scan_finishes_after_its_wait(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    run = await platform.runs.start(
        "teleport-scan", ["bs1"], {"location": "40.7580,-73.9855", "minutes": "0.002"}
    )
    finished = await asyncio.wait_for(platform.runs.wait(run.id), 5)
    assert finished.state == RunState.FINISHED, finished.error
    spoofer = platform.devices.runtime("bs1").spoofer
    assert spoofer.current is not None and spoofer.current.lat == pytest.approx(40.758)
    assert bridge_server.commands("mode.stop")


async def test_start_validates_params_and_device_state(platform: CorePlatform) -> None:
    with pytest.raises(ParamError, match="route: required"):
        await platform.runs.start("patrol", ["bs1"], {})
    assert platform.devices.get("bs1").state == DeviceState.READY
    with pytest.raises(RunStartError):
        await platform.runs.start("patrol", [], {"route": ROUTE})
    platform.devices.get("bs1").state = DeviceState.OFFLINE
    with pytest.raises(RunStartError, match="offline"):
        await platform.runs.start("patrol", ["bs1"], {"route": ROUTE})


async def test_mode_start_force_stops_the_game_and_retries_a_failed_start(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    bridge_server.start_outcomes.extend(["fail"])
    run = await platform.runs.start("patrol", ["bs1"], {"route": ROUTE})
    runtime = platform.devices.runtime("bs1")
    adb = runtime.adb
    assert isinstance(adb, FakeAdb)
    await wait_until(lambda: runtime.spoofer.walking)
    assert len(bridge_server.commands("mode.start")) == 2
    force_stops = [
        command
        for command in adb.shell_commands
        if command == "am force-stop com.nianticlabs.pokemongo"
    ]
    assert len(force_stops) == 2  # before each attempt
    assert run.counters["bs1"]["mode_start_failures"] == 1
    await platform.runs.stop(run.id)


async def test_mode_start_gives_up_after_three_failed_attempts(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    bridge_server.start_outcomes.extend(["fail", "fail", "fail"])
    run = await platform.runs.start("patrol", ["bs1"], {"route": ROUTE})
    finished = await asyncio.wait_for(platform.runs.wait(run.id), 5)
    assert finished.state == RunState.FAILED
    assert finished.error is not None
    assert "failed to start after 3 attempts" in finished.error
    assert "native_initialization_rejected" in finished.error
    assert len(bridge_server.commands("mode.start")) == 3


async def test_failed_step_fails_the_run(
    platform: CorePlatform, bridge_server: FakeBridgeServer
) -> None:
    bridge_server.errors["scanner.set"] = ("invalid_argument", "bad filters")
    run = await platform.runs.start("patrol", ["bs1"], {"route": ROUTE})
    finished = await asyncio.wait_for(platform.runs.wait(run.id), 5)
    assert finished.state == RunState.FAILED
    assert finished.error is not None and "bad filters" in finished.error
    assert platform.devices.get("bs1").run_id is None


async def test_device_manager_persists_and_publishes(platform: CorePlatform) -> None:
    async with platform.bus.subscribe({EventKind.DEVICE}) as events:
        await platform.devices.add("bs2", "127.0.0.1:5565", "bluestacks_air", "second")  # type: ignore[arg-type]
        event = await asyncio.wait_for(events.__anext__(), 2)
    assert event.payload.id == "bs2"  # type: ignore[union-attr]
    saved = json.loads((platform.settings.data_dir / "devices.json").read_text())
    assert [device["id"] for device in saved] == ["bs1", "bs2"]
    with pytest.raises(ValueError):
        await platform.devices.add("bs3", "127.0.0.1:5565", "bluestacks_air")  # type: ignore[arg-type]
