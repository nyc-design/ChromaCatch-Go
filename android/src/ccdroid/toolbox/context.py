"""The context every action and detection receives: one device inside one run."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from ccdroid.bridge.client import BridgeClient, BridgeEvent
from ccdroid.bus import EventBus
from ccdroid.config import Settings
from ccdroid.device.adb import Adb
from ccdroid.device.manager import DeviceRuntime
from ccdroid.location.routes import RouteStore
from ccdroid.location.spoofer import LocationSpoofer
from ccdroid.models import Device, EventKind, Find, LogLine, PlatformEvent, Run, RunState, Sighting
from ccdroid.screen import Screen

logger = logging.getLogger("ccdroid.session")


class SessionHooks(Protocol):
    """What the runner offers the context: run bookkeeping that must be published."""

    def publish_run(self) -> None: ...

    def record_find(self, find: Find) -> None: ...

    def set_device_state(self, state: RunState) -> None: ...


def _resumed_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


@dataclass
class SessionControl:
    """Mutable pause state shared by the step runner and every watch handler of a session."""

    resumed: asyncio.Event = field(default_factory=_resumed_event)
    pause_reason: str | None = None


@dataclass
class SessionContext:
    run: Run
    device: Device
    runtime: DeviceRuntime
    bus: EventBus
    settings: Settings
    params: dict[str, Any]
    hooks: SessionHooks
    control: SessionControl = field(default_factory=SessionControl)
    # Set on the copy a watch handler gets: the event that fired it and what matched.
    trigger: BridgeEvent | None = None
    sighting: Sighting | None = None
    match: dict[str, Any] = field(default_factory=dict)

    @property
    def device_id(self) -> str:
        return self.device.id

    @property
    def adb(self) -> Adb:
        return self.runtime.adb

    @property
    def bridge(self) -> BridgeClient:
        return self.runtime.bridge

    @property
    def spoofer(self) -> LocationSpoofer:
        return self.runtime.spoofer

    @property
    def screen(self) -> Screen:
        return self.runtime.screen

    @property
    def routes(self) -> RouteStore:
        return RouteStore(self.settings.routes_dir)

    @property
    def logger(self) -> logging.Logger:
        return logger

    @property
    def counters(self) -> dict[str, int]:
        return self.run.counters.setdefault(self.device_id, {})

    def for_event(
        self, event: BridgeEvent, sighting: Sighting | None, match: dict[str, Any]
    ) -> SessionContext:
        """A copy for one watch handler; mutable state (run, control) stays shared."""
        return dataclasses.replace(self, trigger=event, sighting=sighting, match=match)

    def log(
        self, message: str, level: Literal["debug", "info", "warning", "error"] = "info"
    ) -> None:
        logger.log(logging.getLevelName(level.upper()), "[%s] %s", self.device_id, message)
        line = LogLine(level=level, message=message, device_id=self.device_id, run_id=self.run.id)
        self.bus.publish(PlatformEvent(kind=EventKind.LOG, payload=line))

    def count(self, name: str, amount: int = 1) -> int:
        self.counters[name] = self.counters.get(name, 0) + amount
        self.hooks.publish_run()
        return self.counters[name]

    def set_step(self, label: str) -> None:
        self.run.current_step[self.device_id] = label
        self.hooks.publish_run()

    # --- pause / hold ---------------------------------------------------------------

    @property
    def paused(self) -> bool:
        return not self.control.resumed.is_set()

    def hold(self) -> None:
        """Stop walking; fixes keep flowing at the current position."""
        self.spoofer.hold()

    async def pause(self, reason: str = "") -> None:
        """Mark the device PAUSED and wait until the run is resumed for it."""
        if not self.paused:
            self.control.resumed.clear()
            self.control.pause_reason = reason or None
            self.hooks.set_device_state(RunState.PAUSED)
            self.log(f"paused{': ' + reason if reason else ''}; waiting for resume")
        await self.control.resumed.wait()

    def resume(self) -> bool:
        """Continue after a pause: release the location hold so a walk carries on."""
        if not self.paused:
            return False
        self.control.pause_reason = None
        self.spoofer.release()
        self.control.resumed.set()
        self.hooks.set_device_state(RunState.RUNNING)
        self.log("resumed")
        return True

    async def checkpoint(self) -> None:
        """Wait here while the session is paused (the runner calls it between steps)."""
        await self.control.resumed.wait()
