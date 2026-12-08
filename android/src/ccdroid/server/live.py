"""A process-wide snapshot of devices, runs, finds and logs, kept current from the bus.

Every dashboard tab reads this snapshot and polls its version counters, instead of
each browser tab holding its own bus subscription that would need cleaning up.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from ccdroid.interfaces import Platform
from ccdroid.models import (
    Device,
    Find,
    LogLine,
    PlatformEvent,
    Run,
    RunState,
    Sighting,
)

ACTIVE_RUN_STATES = {RunState.STARTING, RunState.RUNNING, RunState.PAUSED}

logger = logging.getLogger(__name__)

# The Protocols have no "device removed" event, so the device list is re-read now and then.
DEVICE_RELIST_SECONDS = 15.0


@dataclass(frozen=True)
class LiveLogLine:
    sequence: int  # increases by one per line, so a page can ask for "lines after N"
    at: datetime
    line: LogLine


class LiveState:
    def __init__(
        self, platform: Platform, *, max_log_lines: int = 300, max_sightings: int = 50
    ) -> None:
        self.platform = platform
        self.devices: dict[str, Device] = {}
        self.runs: dict[str, Run] = {}
        self.finds: dict[str, Find] = {}
        self.sightings: deque[Sighting] = deque(maxlen=max_sightings)
        self.logs: deque[LiveLogLine] = deque(maxlen=max_log_lines)
        self.log_sequence = 0
        # Bumped on every change, so a page only rebuilds the sections that changed.
        self.devices_version = 0
        self.runs_version = 0
        self.finds_version = 0
        self.sightings_version = 0

    async def load(self) -> None:
        await self.reload_devices()
        self.runs = {run.id: run for run in self.platform.runs.list()}
        self.finds = {find.id: find for find in self.platform.runs.finds()}
        self.runs_version += 1
        self.finds_version += 1

    async def reload_devices(self) -> None:
        devices = await self.platform.devices.list()
        new_devices = {device.id: device for device in devices}
        if new_devices != self.devices:
            self.devices = new_devices
            self.devices_version += 1

    async def consume(self, events: AsyncIterator[PlatformEvent]) -> None:
        async for event in events:
            self.apply(event)

    async def relist_devices_forever(self) -> None:
        while True:
            await asyncio.sleep(DEVICE_RELIST_SECONDS)
            try:
                await self.reload_devices()
            except Exception:  # keep polling; the next pass may succeed
                logger.exception("could not re-list devices")

    def apply(self, event: PlatformEvent) -> None:
        payload = event.payload
        match payload:
            case Device():
                self.devices[payload.id] = payload
                self.devices_version += 1
            case Run():
                self.runs[payload.id] = payload
                self.runs_version += 1
            case Find():
                self.finds[payload.id] = payload
                self.finds_version += 1
            case Sighting():
                self.sightings.appendleft(payload)
                self.sightings_version += 1
            case LogLine():
                self.log_sequence += 1
                self.logs.append(LiveLogLine(self.log_sequence, event.at, payload))
            case _:
                pass

    def sorted_devices(self) -> list[Device]:
        return sorted(self.devices.values(), key=lambda device: device.id)

    def active_runs(self) -> list[Run]:
        runs = [run for run in self.runs.values() if run.state in ACTIVE_RUN_STATES]
        return sorted(runs, key=lambda run: run.started_at, reverse=True)

    def ended_runs(self, limit: int = 10) -> list[Run]:
        runs = [run for run in self.runs.values() if run.state not in ACTIVE_RUN_STATES]
        return sorted(runs, key=lambda run: run.started_at, reverse=True)[:limit]

    def finds_for(self, run_id: str | None = None) -> list[Find]:
        finds = [find for find in self.finds.values() if run_id is None or find.run_id == run_id]
        return sorted(finds, key=lambda find: find.sighting.seen_at, reverse=True)

    def logs_after(self, sequence: int) -> list[LiveLogLine]:
        return [entry for entry in self.logs if entry.sequence > sequence]
