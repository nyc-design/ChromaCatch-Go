"""An in-memory Platform for tests and `python -m ccdroid.server --fake`.

It implements the Protocols in ccdroid.interfaces without adb or devices, and
publishes the same DEVICE/RUN/FIND/SIGHTING/LOG events the real core does, so the
API, store, alerter and dashboard can be exercised end to end.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import uuid
from datetime import timedelta
from typing import Any

from ccdroid.bus import EventBus
from ccdroid.interfaces import DeviceManager, RecipeRegistry, RunManager
from ccdroid.models import (
    CatchResult,
    Device,
    DeviceKind,
    DeviceState,
    EventKind,
    Find,
    LatLon,
    LogLine,
    ParamSpec,
    ParamType,
    PlatformEvent,
    RecipeInfo,
    Run,
    RunState,
    SetupCheck,
    Sighting,
    utc_now,
)
from ccdroid.server.live import ACTIVE_RUN_STATES

FAKE_RECIPES = [
    RecipeInfo(
        name="patrol",
        title="Patrol a route",
        description="Walk a saved route and hold on any target find.",
        params=[
            ParamSpec(name="route", type=ParamType.ROUTE, title="Route", required=True),
            ParamSpec(
                name="targets",
                type=ParamType.TARGETS,
                title="Targets",
                description="One rule per line, e.g. `shiny Latias` or `hundo`.",
                required=True,
                default=["shiny Latias"],
            ),
            ParamSpec(name="speed_kmh", type=ParamType.FLOAT, title="Speed (km/h)", default=9.0),
            ParamSpec(name="hold_on_find", type=ParamType.BOOL, title="Hold on find", default=True),
            ParamSpec(
                name="mode",
                type=ParamType.CHOICE,
                title="Movement",
                choices=["walk", "jump"],
                default="walk",
            ),
        ],
    ),
    RecipeInfo(
        name="spawn_scan",
        title="Scan around a point",
        description="Jump to a point and scan nearby spawns.",
        max_devices=1,
        params=[
            ParamSpec(name="center", type=ParamType.LATLON, title="Center", required=True),
            ParamSpec(name="radius_m", type=ParamType.INT, title="Radius (m)", default=500),
            ParamSpec(name="note", type=ParamType.STRING, title="Note"),
        ],
    ),
]


def _ok_checks() -> list[SetupCheck]:
    return [
        SetupCheck(id="adb", title="adb reachable", ok=True),
        SetupCheck(id="root", title="Root access", ok=True),
        SetupCheck(id="bridge", title="Bridge app installed", ok=True),
    ]


class FakeDeviceManager:
    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        self._devices: dict[str, Device] = {}

    def _publish(self, device: Device) -> None:
        event = PlatformEvent(kind=EventKind.DEVICE, payload=device.model_copy(deep=True))
        self._bus.publish(event)

    def get(self, device_id: str) -> Device:
        if device_id not in self._devices:
            raise KeyError(f"no device called {device_id}")
        return self._devices[device_id]

    def put(self, device: Device) -> Device:
        """Store a device as-is and announce it (used for seeding and by the run manager)."""
        self._devices[device.id] = device
        self._publish(device)
        return device

    async def list(self) -> list[Device]:
        return [device.model_copy(deep=True) for device in self._devices.values()]

    async def add(self, device_id: str, serial: str, kind: DeviceKind, label: str = "") -> Device:
        if device_id in self._devices:
            raise ValueError(f"a device called {device_id} already exists")
        device = Device(
            id=device_id,
            serial=serial,
            kind=kind,
            label=label,
            state=DeviceState.READY,
            checks=_ok_checks(),
            android_version="13",
            game_version="0.439.0",
            bridge_version="1.4.0",
        )
        return self.put(device).model_copy(deep=True)

    async def remove(self, device_id: str) -> None:
        device = self.get(device_id)
        if device.run_id:
            raise ValueError(f"{device_id} is busy with run {device.run_id}")
        del self._devices[device_id]

    async def refresh(self, device_id: str) -> Device:
        return self.put(self.get(device_id)).model_copy(deep=True)

    async def fix(self, device_id: str, check_id: str) -> Device:
        device = self.get(device_id)
        check = next((check for check in device.checks if check.id == check_id), None)
        if check is None:
            raise KeyError(f"{device_id} has no check called {check_id}")
        if not check.fixable:
            raise ValueError(f"{check.title} cannot be fixed automatically")
        check.ok = True
        check.detail = "fixed"
        if device.state == DeviceState.NEEDS_SETUP and all(item.ok for item in device.checks):
            device.state = DeviceState.READY
        return self.put(device).model_copy(deep=True)

    async def teleport(self, device_id: str, location: LatLon) -> None:
        device = self.get(device_id)
        device.location = location
        self.put(device)


class FakeRecipeRegistry:
    def __init__(self, recipes: list[RecipeInfo] | None = None) -> None:
        self._recipes = {recipe.name: recipe for recipe in (recipes or FAKE_RECIPES)}
        self.reload_count = 0

    def list(self) -> list[RecipeInfo]:
        return list(self._recipes.values())

    def get(self, name: str) -> RecipeInfo:
        if name not in self._recipes:
            raise KeyError(f"no recipe called {name}")
        return self._recipes[name]

    def reload(self) -> None:
        self.reload_count += 1


class FakeRunManager:
    def __init__(
        self, bus: EventBus, devices: FakeDeviceManager, recipes: FakeRecipeRegistry
    ) -> None:
        self._bus = bus
        self._devices = devices
        self._recipes = recipes
        self._runs: dict[str, Run] = {}
        self._finds: list[Find] = []

    def _publish(self, run: Run) -> None:
        self._bus.publish(PlatformEvent(kind=EventKind.RUN, payload=run.model_copy(deep=True)))

    def _get(self, run_id: str) -> Run:
        if run_id not in self._runs:
            raise KeyError(f"no run called {run_id}")
        return self._runs[run_id]

    def _set_device(self, device_id: str, state: DeviceState, run_id: str | None) -> None:
        device = self._devices.get(device_id)
        device.state = state
        device.run_id = run_id
        self._devices.put(device)

    def list(self) -> list[Run]:
        return [run.model_copy(deep=True) for run in self._runs.values()]

    def get(self, run_id: str) -> Run:
        return self._get(run_id).model_copy(deep=True)

    async def start(self, recipe: str, device_ids: list[str], params: dict[str, Any]) -> Run:
        info = self._recipes.get(recipe)
        if not device_ids:
            raise ValueError("pick at least one device")
        if info.max_devices is not None and len(device_ids) > info.max_devices:
            raise ValueError(f"{info.title} runs on at most {info.max_devices} device(s)")
        for device_id in device_ids:
            if self._devices.get(device_id).state != DeviceState.READY:
                raise ValueError(f"{device_id} is not ready")
        missing = [spec.name for spec in info.params if spec.required and spec.name not in params]
        if missing:
            raise ValueError(f"missing parameters: {', '.join(missing)}")
        run = Run(
            id=uuid.uuid4().hex[:8],
            recipe=recipe,
            device_ids=list(device_ids),
            params=dict(params),
            state=RunState.RUNNING,
            device_states={device_id: RunState.RUNNING for device_id in device_ids},
            current_step={device_id: "walking" for device_id in device_ids},
            counters={device_id: {"sightings": 0, "finds": 0} for device_id in device_ids},
        )
        self._runs[run.id] = run
        for device_id in device_ids:
            self._set_device(device_id, DeviceState.BUSY, run.id)
        self._publish(run)
        return run.model_copy(deep=True)

    async def stop(self, run_id: str) -> Run:
        run = self._get(run_id)
        if run.state in ACTIVE_RUN_STATES:
            self._end(run, RunState.STOPPED)
        return run.model_copy(deep=True)

    def _end(self, run: Run, state: RunState, error: str | None = None) -> None:
        run.state = state
        run.error = error
        run.ended_at = utc_now()
        run.device_states = {device_id: state for device_id in run.device_ids}
        for device_id in run.device_ids:
            with contextlib.suppress(KeyError):
                self._set_device(device_id, DeviceState.READY, None)
        self._publish(run)

    def fail(self, run_id: str, error: str) -> Run:
        """Test helper: end a run as FAILED."""
        run = self._get(run_id)
        self._end(run, RunState.FAILED, error)
        return run.model_copy(deep=True)

    async def resume(self, run_id: str, device_id: str | None = None) -> Run:
        run = self._get(run_id)
        if run.state not in ACTIVE_RUN_STATES:
            raise ValueError(f"run {run_id} has already ended")
        if device_id is not None and device_id not in run.device_ids:
            raise KeyError(f"run {run_id} does not drive {device_id}")
        targets = [device_id] if device_id else list(run.device_ids)
        for target in targets:
            if run.device_states.get(target) == RunState.PAUSED:
                run.device_states[target] = RunState.RUNNING
                run.current_step[target] = "walking"
        for find in self._finds:
            if find.run_id == run_id and find.device_id in targets and find.held:
                find.held = False
                event = PlatformEvent(kind=EventKind.FIND, payload=find.model_copy(deep=True))
                self._bus.publish(event)
        run.state = (
            RunState.PAUSED
            if any(state == RunState.PAUSED for state in run.device_states.values())
            else RunState.RUNNING
        )
        self._publish(run)
        return run.model_copy(deep=True)

    def finds(self, run_id: str | None = None) -> list[Find]:
        return [
            find.model_copy(deep=True)
            for find in self._finds
            if run_id is None or find.run_id == run_id
        ]

    def bump(self, run_id: str, device_id: str, counter: str, step: str | None = None) -> None:
        run = self._get(run_id)
        device_counters = run.counters.setdefault(device_id, {})
        device_counters[counter] = device_counters.get(counter, 0) + 1
        if step:
            run.current_step[device_id] = step
        self._publish(run)

    def record_find(self, run_id: str, rule: str, sighting: Sighting, hold: bool = True) -> Find:
        """Store a find for a run, publish it, and pause that device if `hold`."""
        run = self._get(run_id)
        find = Find(
            id=uuid.uuid4().hex[:10],
            run_id=run_id,
            device_id=sighting.device_id,
            rule=rule,
            sighting=sighting,
            held=hold,
        )
        self._finds.append(find)
        self._bus.publish(PlatformEvent(kind=EventKind.FIND, payload=find.model_copy(deep=True)))
        counters = run.counters.setdefault(sighting.device_id, {})
        counters["finds"] = counters.get("finds", 0) + 1
        if hold:
            run.device_states[sighting.device_id] = RunState.PAUSED
            run.current_step[sighting.device_id] = f"holding on {sighting.name}"
            run.state = RunState.PAUSED
        self._publish(run)
        return find.model_copy(deep=True)


class FakePlatform:
    """A Platform with seeded devices; `simulate=True` animates running runs for demos."""

    def __init__(self, *, seed: bool = True, simulate: bool = False) -> None:
        self.bus = EventBus()
        # The fake_* attributes keep the concrete types (with test helpers); the Protocol-typed
        # ones are what the server sees.
        self.fake_devices = FakeDeviceManager(self.bus)
        self.fake_recipes = FakeRecipeRegistry()
        self.fake_runs = FakeRunManager(self.bus, self.fake_devices, self.fake_recipes)
        self.devices: DeviceManager = self.fake_devices
        self.recipes: RecipeRegistry = self.fake_recipes
        self.runs: RunManager = self.fake_runs
        self.started = False
        self.closed = False
        self._simulate = simulate
        self._simulation: asyncio.Task[None] | None = None
        self._random = random.Random(7)
        if seed:
            self._seed()

    def routes(self) -> list[str]:
        return ["midtown-loop", "central-park-loop"]

    def _seed(self) -> None:
        self.fake_devices.put(
            Device(
                id="bs1",
                serial="127.0.0.1:5555",
                kind=DeviceKind.BLUESTACKS_AIR,
                label="BlueStacks 1",
                state=DeviceState.READY,
                checks=_ok_checks(),
                android_version="13",
                game_version="0.439.0",
                bridge_version="1.4.0",
                account="trainer_one",
                location=LatLon(lat=40.758896, lon=-73.985130),
            )
        )
        self.fake_devices.put(
            Device(
                id="pixel",
                serial="100.64.0.12:5555",
                kind=DeviceKind.ROOTED_PHONE,
                label="Pixel 7",
                state=DeviceState.NEEDS_SETUP,
                checks=[
                    SetupCheck(id="adb", title="adb reachable", ok=True),
                    SetupCheck(id="root", title="Root access", ok=True),
                    SetupCheck(
                        id="bridge",
                        title="Bridge app installed",
                        ok=False,
                        detail="not installed",
                        fixable=True,
                    ),
                ],
                android_version="14",
                game_version="0.439.0",
            )
        )

    async def start(self) -> None:
        self.started = True
        if self._simulate:
            self._simulation = asyncio.create_task(self._simulate_forever())

    async def close(self) -> None:
        self.closed = True
        if self._simulation is not None:
            self._simulation.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._simulation

    def log(
        self,
        message: str,
        *,
        level: str = "info",
        device_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        line = LogLine.model_validate(
            {"level": level, "message": message, "device_id": device_id, "run_id": run_id}
        )
        self.bus.publish(PlatformEvent(kind=EventKind.LOG, payload=line))

    def emit_sighting(
        self,
        device_id: str,
        *,
        name: str = "Latias",
        species_id: int = 380,
        shiny: bool = True,
        ivs: tuple[int, int, int] = (15, 15, 14),
        location: LatLon | None = None,
        run_id: str | None = None,
        rule: str | None = None,
        hold: bool = True,
    ) -> Find | None:
        """Publish a SIGHTING; with `run_id` and `rule` also record a FIND for that run."""
        attack, defense, stamina = ivs
        sighting = Sighting.model_validate(
            {
                "device_id": device_id,
                "encounter_id": uuid.uuid4().hex[:12],
                "species_id": species_id,
                "name": name,
                "atk": attack,
                "def": defense,
                "sta": stamina,
                "iv": round((attack + defense + stamina) / 45 * 100),
                "level": 30,
                "shiny": shiny,
                "hundo": ivs == (15, 15, 15),
                "legendary": species_id in {380, 381},
                "location": location or LatLon(lat=40.758896, lon=-73.985130),
                "despawn_at": utc_now() + timedelta(minutes=12),
            }
        )
        self.bus.publish(PlatformEvent(kind=EventKind.SIGHTING, payload=sighting))
        if run_id is None or rule is None:
            return None
        return self.fake_runs.record_find(run_id, rule, sighting, hold=hold)

    def emit_catch(self, device_id: str, encounter_id: str, outcome: str = "caught") -> None:
        result = CatchResult.model_validate(
            {"device_id": device_id, "encounter_id": encounter_id, "outcome": outcome}
        )
        self.bus.publish(PlatformEvent(kind=EventKind.CATCH, payload=result))

    async def _simulate_forever(self) -> None:
        """Animate running runs: steps, counters, ordinary sightings and an occasional find."""
        steps = ["walking", "scanning", "spinning stop", "walking"]
        names = [(16, "Pidgey"), (19, "Rattata"), (133, "Eevee"), (147, "Dratini")]
        tick = 0
        while True:
            await asyncio.sleep(2.0)
            tick += 1
            for run in self.runs.list():
                if run.state not in ACTIVE_RUN_STATES:
                    continue
                for device_id, state in run.device_states.items():
                    if state != RunState.RUNNING:
                        continue
                    self.fake_runs.bump(run.id, device_id, "sightings", steps[tick % len(steps)])
                    species_id, name = self._random.choice(names)
                    origin = LatLon(lat=40.7589, lon=-73.9851)
                    location = LatLon(
                        lat=origin.lat + self._random.uniform(-0.003, 0.003),
                        lon=origin.lon + self._random.uniform(-0.003, 0.003),
                    )
                    if tick % 15 == 0:
                        self.emit_sighting(
                            device_id, location=location, run_id=run.id, rule="shiny Latias"
                        )
                        self.log(
                            f"held on shiny Latias at {location}",
                            device_id=device_id,
                            run_id=run.id,
                            level="warning",
                        )
                    else:
                        ivs = (
                            self._random.randint(0, 15),
                            self._random.randint(0, 15),
                            self._random.randint(0, 15),
                        )
                        self.emit_sighting(
                            device_id,
                            name=name,
                            species_id=species_id,
                            shiny=False,
                            ivs=ivs,
                            location=location,
                        )
                        self.log(f"saw {name} at {location}", device_id=device_id, run_id=run.id)
