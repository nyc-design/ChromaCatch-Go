"""Devices: persistence, setup checks, health refresh, and the per-device runtime.

The runtime (adb, bridge connection, the one location spoofer, screen) lives as long as
the device, not a run, so the spoofer keeps the position steady between runs and the
Mover keeps answering SilphMod's teleport requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ccdroid.bridge.client import AdbForwardEndpoint, BridgeClient, BridgeHello
from ccdroid.bus import EventBus
from ccdroid.config import Settings
from ccdroid.device.adb import Adb, AdbError
from ccdroid.device.setup import BridgeConnector, SetupError, adapter_for, temporary_bridge
from ccdroid.location.spoofer import LocationSpoofer, Mover
from ccdroid.models import (
    Device,
    DeviceKind,
    DeviceState,
    EventKind,
    LatLon,
    LogLine,
    PlatformEvent,
    SetupCheck,
)
from ccdroid.screen import Screen

DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# Location changes every second while walking; the dashboard only needs a few updates.
LOCATION_PUBLISH_INTERVAL_S = 5.0
logger = logging.getLogger(__name__)

AdbFactory = Callable[[str], Adb]
BridgeFactory = Callable[[Device, Adb], BridgeClient]


class DeviceNotFound(KeyError):
    pass


@dataclass
class DeviceRuntime:
    """Live handles for one device, shared by runs, the dashboard and the CLI."""

    device_id: str
    adb: Adb
    bridge: BridgeClient
    spoofer: LocationSpoofer
    screen: Screen
    mover: Mover

    async def connect_bridge(self, timeout_s: float | None = None) -> BridgeHello:
        """Connect the shared bridge client and start answering teleport requests."""
        self.mover.start()
        return await self.bridge.wait_connected(timeout_s)

    async def close(self, remove_test_providers: bool = True) -> None:
        await self.mover.stop()
        await self.bridge.close()
        if remove_test_providers and self.spoofer.prepared:
            await self.spoofer.cleanup()
        else:
            await self.spoofer.stop()


class DeviceManager:
    """Implements interfaces.DeviceManager; publishes a DEVICE event on every change."""

    def __init__(
        self,
        settings: Settings,
        bus: EventBus,
        adb_factory: AdbFactory | None = None,
        bridge_factory: BridgeFactory | None = None,
        bridge_connector: BridgeConnector = temporary_bridge,
    ) -> None:
        self.settings = settings
        self.bus = bus
        self.adb_factory = adb_factory or (lambda serial: Adb(serial, settings.adb_path))
        self.bridge_factory = bridge_factory or (
            lambda device, adb: BridgeClient(AdbForwardEndpoint(adb), name=device.id)
        )
        self.bridge_connector = bridge_connector
        self._devices: dict[str, Device] = {}
        self._runtimes: dict[str, DeviceRuntime] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._location_published_at: dict[str, float] = {}
        self._health_task: asyncio.Task[None] | None = None

    @property
    def path(self) -> Path:
        return self.settings.data_dir / "devices.json"

    # --- persistence ---------------------------------------------------------------

    def load(self) -> None:
        """Read devices.json. States start OFFLINE until a refresh; runs do not survive restarts."""
        if not self.path.exists():
            return
        for raw in json.loads(self.path.read_text()):
            device = Device.model_validate(raw)
            device.state = DeviceState.OFFLINE
            device.run_id = None
            self._devices[device.id] = device

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [device.model_dump(mode="json") for device in self._devices.values()]
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n")
        temporary.replace(self.path)

    def _publish(self, device: Device) -> None:
        self.bus.publish(PlatformEvent(kind=EventKind.DEVICE, payload=device.model_copy(deep=True)))

    def _log(self, device_id: str, message: str, level: str = "info") -> None:
        self.bus.publish(
            PlatformEvent(
                kind=EventKind.LOG,
                payload=LogLine(level=level, message=message, device_id=device_id),  # type: ignore[arg-type]
            )
        )

    def _changed(self, device: Device, persist: bool = True) -> Device:
        if persist:
            self._save()
        self._publish(device)
        return device

    # --- interfaces.DeviceManager ---------------------------------------------------------

    def get(self, device_id: str) -> Device:
        try:
            return self._devices[device_id]
        except KeyError:
            raise DeviceNotFound(f"unknown device {device_id!r}") from None

    async def add(self, device_id: str, serial: str, kind: DeviceKind, label: str = "") -> Device:
        if not DEVICE_ID_PATTERN.match(device_id):
            raise ValueError("device id must be 1-32 letters, digits, '-' or '_'")
        if device_id in self._devices:
            raise ValueError(f"device {device_id!r} already exists")
        if any(device.serial == serial for device in self._devices.values()):
            raise ValueError(f"serial {serial} is already added")
        device = Device(id=device_id, serial=serial, kind=DeviceKind(kind), label=label)
        self._devices[device_id] = device
        self._changed(device)
        return await self.refresh(device_id)

    async def remove(self, device_id: str) -> None:
        device = self.get(device_id)
        if device.run_id:
            raise ValueError(f"device {device_id} is busy with run {device.run_id}")
        runtime = self._runtimes.pop(device_id, None)
        if runtime is not None:
            await runtime.close()
        del self._devices[device_id]
        self._save()

    async def refresh(self, device_id: str) -> Device:
        device = self.get(device_id)
        lock = self._refresh_locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            adb = self.runtime(device_id).adb
            if adb.is_network_serial and not await adb.is_reachable():
                with contextlib.suppress(AdbError):
                    await adb.connect()
            adapter = adapter_for(device.kind, self.settings, self.bridge_connector)
            report = await adapter.run_checks(adb)
            device.checks = report.checks
            device.android_version = report.android_version or device.android_version
            device.game_version = report.game_version
            device.bridge_version = report.bridge_version
            device.account = report.account or device.account
            device.state = self._state_from(device, report.checks)
            return self._changed(device)

    async def fix(self, device_id: str, check_id: str) -> Device:
        device = self.get(device_id)
        adapter = adapter_for(device.kind, self.settings, self.bridge_connector)
        try:
            message = await adapter.fix(self.runtime(device_id).adb, check_id)
            self._log(device_id, f"fix {check_id}: {message}")
        except (SetupError, AdbError) as error:
            self._log(device_id, f"fix {check_id} failed: {error}", "error")
            raise
        return await self.refresh(device_id)

    async def teleport(self, device_id: str, location: LatLon) -> None:
        runtime = self.runtime(device_id)
        await runtime.spoofer.teleport(location)
        self._log(device_id, f"teleported to {location}")

    # --- runtime & run ownership --------------------------------------------------------------

    def runtime(self, device_id: str) -> DeviceRuntime:
        runtime = self._runtimes.get(device_id)
        if runtime is None:
            device = self.get(device_id)
            adb = self.adb_factory(device.serial)
            bridge = self.bridge_factory(device, adb)
            spoofer = LocationSpoofer(
                adb,
                self.settings.location_providers,
                self.settings.fix_interval_s,
                on_fix=lambda point, device_id=device_id: self._on_fix(device_id, point),
            )
            runtime = DeviceRuntime(
                device_id, adb, bridge, spoofer, Screen(adb), Mover(bridge, spoofer)
            )
            self._runtimes[device_id] = runtime
        return runtime

    def mark_busy(self, device_id: str, run_id: str) -> None:
        device = self.get(device_id)
        if device.run_id and device.run_id != run_id:
            raise ValueError(f"device {device_id} is busy with run {device.run_id}")
        device.run_id = run_id
        device.state = DeviceState.BUSY
        self._changed(device, persist=False)

    def release(self, device_id: str) -> None:
        device = self._devices.get(device_id)
        if device is None:
            return
        device.run_id = None
        device.state = self._state_from(device, device.checks)
        self._changed(device, persist=False)

    @staticmethod
    def _state_from(device: Device, checks: list[SetupCheck]) -> DeviceState:
        if device.run_id:
            return DeviceState.BUSY
        adb_check = next((check for check in checks if check.id == "adb"), None)
        if adb_check is None or not adb_check.ok:
            return DeviceState.OFFLINE
        return DeviceState.READY if all(check.ok for check in checks) else DeviceState.NEEDS_SETUP

    def _on_fix(self, device_id: str, point: LatLon) -> None:
        device = self._devices.get(device_id)
        if device is None:
            return
        device.location = point
        now = time.monotonic()
        if now - self._location_published_at.get(device_id, 0.0) >= LOCATION_PUBLISH_INTERVAL_S:
            self._location_published_at[device_id] = now
            self._publish(device)

    # --- health loop -------------------------------------------------------------------------

    def start_health_loop(self) -> None:
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(self._health_loop(), name="device-health")

    async def _health_loop(self) -> None:
        while True:
            for device in list(self._devices.values()):
                if device.run_id:
                    continue  # a run owns it; its session reports problems itself
                try:
                    await self.refresh(device.id)
                except Exception as error:  # one broken device must not stop the loop
                    logger.warning("health refresh %s failed: %s", device.id, error)
            await asyncio.sleep(self.settings.health_interval_s)

    async def close(self, remove_test_providers: bool = True) -> None:
        if self._health_task is not None:
            self._health_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._health_task
            self._health_task = None
        for runtime in list(self._runtimes.values()):
            try:
                await runtime.close(remove_test_providers)
            except AdbError as error:
                logger.warning("closing %s: %s", runtime.device_id, error)
        self._runtimes.clear()

    # Defined last: a method named `list` would shadow the builtin in later annotations.
    async def list(self) -> list[Device]:
        return [device.model_copy(deep=True) for device in self._devices.values()]
