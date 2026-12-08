"""THE location spoofer: one per device, built on Android's test location providers.

Everything that moves a device goes through `LocationSpoofer`: route walks, manual
teleports, and SilphMod's own moves (the `Mover` answers the bridge's `teleport_request`).
It only uses the shell user (no su). Each provider gets its own adb command with the
provider name spelled out, because a `for p in ...; do ... $p` loop lost `$p` when it
was wrapped in `su -c`.

A keep-alive task re-sends the current fix every `interval_s`: the game reads a
provider that stops sending fixes as a GPS dropout. Walking is driven by the same task
(each tick advances along the route), so only one coroutine ever writes the providers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ccdroid.bridge.client import BridgeClient, BridgeError
from ccdroid.device.adb import Adb, AdbError
from ccdroid.location.geo import distance_m
from ccdroid.location.routes import LoopPath
from ccdroid.models import LatLon

DEFAULT_PROVIDERS = ("gps", "network")
# "last location=Location[gps 40.748400,-73.985700 hAcc=5.0 ...]"
LAST_FIX_PATTERN = re.compile(
    r"last location=Location\[(?P<provider>\w+) (?P<lat>-?[\d.]+),(?P<lon>-?[\d.]+)"
)
logger = logging.getLogger(__name__)


class SpoofError(RuntimeError):
    pass


@dataclass
class WalkResult:
    distance_m: float
    laps: float
    interrupted: bool  # a teleport (or stop) ended the walk early


@dataclass
class _Walk:
    path: LoopPath
    speed_mps: float
    position_m: float
    end_m: float | None  # None walks forever
    started_m: float
    done: asyncio.Future[WalkResult]

    def result(self, interrupted: bool) -> WalkResult:
        travelled = self.position_m - self.started_m
        return WalkResult(travelled, travelled / self.path.length_m, interrupted)


def location_argument(point: LatLon) -> str:
    return f"{point.lat:.6f},{point.lon:.6f}"


class LocationSpoofer:
    def __init__(
        self,
        adb: Adb,
        providers: Sequence[str] = DEFAULT_PROVIDERS,
        interval_s: float = 1.0,
        accuracy_m: float = 5.0,
        on_fix: Callable[[LatLon], None] | None = None,
    ) -> None:
        self.adb = adb
        self.configured_providers = tuple(providers)
        self.providers = tuple(providers)  # the ones prepare() could enable
        self.interval_s = interval_s
        self.accuracy_m = accuracy_m
        self.on_fix = on_fix
        self.current: LatLon | None = None
        self.held = False
        self.prepared = False
        self._walk: _Walk | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._last_tick = time.monotonic()

    @property
    def running(self) -> bool:
        return self._keepalive is not None and not self._keepalive.done()

    @property
    def walking(self) -> bool:
        return self._walk is not None

    # --- provider setup ---------------------------------------------------------

    async def prepare(self) -> None:
        """Allow mock locations for the shell, then add and enable each test provider.

        Only the first provider (gps, verified on BlueStacks Air) is required; a secondary
        one (network) that cannot be enabled is dropped with a warning instead.
        """
        await self.adb.shell(
            "appops set com.android.shell android:mock_location allow", check=False
        )
        usable: list[str] = []
        for index, provider in enumerate(self.configured_providers):
            # Adding an existing test provider may fail; enabling it is what must succeed.
            await self.adb.shell(
                f"cmd location providers add-test-provider {provider} "
                "--supportsAltitude --supportsSpeed --supportsBearing",
                check=False,
            )
            try:
                await self.adb.shell(
                    f"cmd location providers set-test-provider-enabled {provider} true"
                )
            except AdbError as error:
                if index == 0:
                    raise SpoofError(f"cannot enable test provider {provider}: {error}") from error
                logger.warning("spoofer %s: skipping %s: %s", self.adb.serial, provider, error)
                continue
            usable.append(provider)
        self.providers = tuple(usable)
        self.prepared = True

    async def cleanup(self) -> None:
        """Stop sending fixes and hand location back to the real providers."""
        await self.stop()
        for provider in self.configured_providers:
            with contextlib.suppress(AdbError):
                await self.adb.shell(
                    f"cmd location providers remove-test-provider {provider}", check=False
                )
        self.providers = self.configured_providers
        self.prepared = False

    async def read_current(self) -> LatLon | None:
        """Where the device thinks it is, from `dumpsys location` (gps, fused, network)."""
        output = await self.adb.shell("dumpsys location | grep 'last location'", check=False)
        fixes = {
            match.group("provider"): LatLon(
                lat=float(match.group("lat")), lon=float(match.group("lon"))
            )
            for match in LAST_FIX_PATTERN.finditer(output)
        }
        for provider in ("gps", "fused", "network"):
            if provider in fixes:
                return fixes[provider]
        return None

    # --- lifecycle ----------------------------------------------------------------

    async def start(self, initial: LatLon | None = None) -> None:
        """Prepare the providers (once) and start the keep-alive task."""
        if not self.prepared:
            # Re-adding a provider wipes its last fix, so remember where we were first.
            if self.current is None and initial is None:
                self.current = await self.read_current()
            await self.prepare()
        if initial is not None:
            self.current = initial
        if not self.running:
            self._last_tick = time.monotonic()
            self._keepalive = asyncio.create_task(
                self._keepalive_loop(), name=f"spoof-{self.adb.serial}"
            )

    async def stop(self) -> None:
        self._finish_walk(interrupted=True)
        if self._keepalive is not None:
            self._keepalive.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._keepalive
            self._keepalive = None

    # --- movement -------------------------------------------------------------------

    async def teleport(self, point: LatLon, interrupt_walk: bool = True) -> None:
        """Jump to `point` now. By default this also ends an active walk.

        With interrupt_walk=False an active, un-held walk overrides the jump at its next
        tick; while held, the jump sticks until the hold is released.
        """
        await self.start()
        if interrupt_walk:
            self._finish_walk(interrupted=True)
        self.current = point
        await self._send(point)

    async def walk(
        self,
        path: LoopPath,
        speed_kmh: float,
        laps: float | None = None,
        start_m: float = 0.0,
    ) -> WalkResult:
        """Walk the loop at `speed_kmh` for `laps` laps (None = until cancelled).

        Starting jumps to `path.at(start_m)` on the next tick unless the spoofer is held.
        """
        if speed_kmh <= 0:
            raise ValueError("speed must be positive")
        await self.start()
        self._finish_walk(interrupted=True)
        end_m = None if laps is None or laps <= 0 else start_m + laps * path.length_m
        if not path.closed and end_m is None:
            end_m = path.length_m
        done: asyncio.Future[WalkResult] = asyncio.get_running_loop().create_future()
        self._walk = _Walk(path, speed_kmh / 3.6, start_m, end_m, start_m, done)
        if not self.held:
            self.current = path.at(start_m)
        try:
            return await asyncio.shield(done)
        except asyncio.CancelledError:
            if self._walk is not None and self._walk.done is done:
                self._walk = None
            raise

    async def walk_to(self, point: LatLon, speed_kmh: float) -> WalkResult:
        """Walk a straight line from the current position to `point`."""
        await self.start()
        if self.current is None or distance_m(self.current, point) < 1.0:
            await self.teleport(point)
            return WalkResult(0.0, 1.0, False)
        return await self.walk(LoopPath([self.current, point], closed=False), speed_kmh, laps=1)

    def hold(self) -> None:
        """Stop advancing (fixes keep flowing at the current position)."""
        self.held = True

    def release(self) -> None:
        self.held = False

    @property
    def walk_position_m(self) -> float | None:
        return self._walk.position_m if self._walk else None

    # --- internals ------------------------------------------------------------------

    def _finish_walk(self, interrupted: bool) -> None:
        walk, self._walk = self._walk, None
        if walk is not None and not walk.done.done():
            walk.done.set_result(walk.result(interrupted))

    def _advance(self, elapsed_s: float) -> None:
        walk = self._walk
        if walk is None or self.held:
            return
        walk.position_m += walk.speed_mps * elapsed_s
        if walk.end_m is not None and walk.position_m >= walk.end_m:
            walk.position_m = walk.end_m
            self.current = walk.path.at(walk.position_m)
            self._finish_walk(interrupted=False)
            return
        self.current = walk.path.at(walk.position_m)

    async def _keepalive_loop(self) -> None:
        while True:
            tick_started = time.monotonic()
            self._advance(tick_started - self._last_tick)
            self._last_tick = tick_started
            if self.current is not None:
                try:
                    await self._send(self.current)
                except (AdbError, SpoofError) as error:
                    # An adb blip must not end the walk; the next tick retries.
                    logger.warning("spoofer %s: %s", self.adb.serial, error)
            await asyncio.sleep(max(0.0, self.interval_s - (time.monotonic() - tick_started)))

    async def _send(self, point: LatLon) -> None:
        async with self._send_lock:
            for provider in self.providers:
                output = await self.adb.shell(
                    f"cmd location providers set-test-provider-location {provider} "
                    f"--location {location_argument(point)} --accuracy {self.accuracy_m:g}"
                )
                if "exception" in output.lower():
                    raise SpoofError(output.strip()[:300])
        if self.on_fix is not None:
            self.on_fix(point)


class Mover:
    """Answers the bridge's `teleport_request` through the spoofer, then replies `moved`.

    This keeps one location method per device: SilphMod's own moves (Hunting, Kecleon,
    Rocket, raids, the scanner's Teleport button) go through the same spoofer.
    """

    def __init__(self, bridge: BridgeClient, spoofer: LocationSpoofer) -> None:
        self.bridge = bridge
        self.spoofer = spoofer
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"mover-{self.spoofer.adb.serial}")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        with self.bridge.event_stream() as events:
            async for event in events:
                if event.name == "teleport_request":
                    await self.handle(event.fields)

    async def handle(self, fields: dict[str, object]) -> None:
        request = fields.get("request")
        request_id = (
            int(request) if isinstance(request, int | str) and str(request).isdigit() else None
        )
        try:
            point = LatLon(lat=float(fields["lat"]), lon=float(fields["lon"]))  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            await self._reply(request_id, None, ok=False, error="teleport_request without lat/lon")
            return
        try:
            # A SilphMod move must not end a route walk the recipe is running.
            await self.spoofer.teleport(point, interrupt_walk=False)
        except (AdbError, SpoofError) as error:
            await self._reply(request_id, point, ok=False, error=str(error))
            return
        await self._reply(request_id, point, ok=True)

    async def _reply(
        self, request_id: int | None, point: LatLon | None, ok: bool, error: str | None = None
    ) -> None:
        try:
            await self.bridge.moved(request_id, point, ok=ok, error=error)
        except BridgeError as reply_error:
            logger.warning("mover %s: moved failed: %s", self.spoofer.adb.serial, reply_error)
