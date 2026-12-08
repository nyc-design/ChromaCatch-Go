"""The facade the server and dashboard use to drive the core.

`Platform` is implemented by the core (ccdroid.platform). The server layer only
depends on these Protocols, so both sides can be built and tested separately
(the server tests use a fake Platform).
"""

from __future__ import annotations

from typing import Any, Protocol

from ccdroid.bus import EventBus
from ccdroid.models import Device, DeviceKind, Find, LatLon, RecipeInfo, Run


class DeviceManager(Protocol):
    async def list(self) -> list[Device]: ...

    async def add(self, device_id: str, serial: str, kind: DeviceKind, label: str = "") -> Device:
        """Persist the device, `adb connect` it, then run the setup checks."""
        ...

    async def remove(self, device_id: str) -> None: ...

    async def refresh(self, device_id: str) -> Device:
        """Reconnect if needed and re-run the setup checks."""
        ...

    async def fix(self, device_id: str, check_id: str) -> Device:
        """Run the setup adapter's automatic fix for one failed check."""
        ...

    async def teleport(self, device_id: str, location: LatLon) -> None:
        """Manual jump from the dashboard, through the single location spoofer."""
        ...


class RecipeRegistry(Protocol):
    def list(self) -> list[RecipeInfo]: ...

    def get(self, name: str) -> RecipeInfo: ...

    def reload(self) -> None:
        """Re-read recipe YAML files so new recipes appear without a restart."""
        ...


class RunManager(Protocol):
    def list(self) -> list[Run]: ...

    def get(self, run_id: str) -> Run: ...

    async def start(self, recipe: str, device_ids: list[str], params: dict[str, Any]) -> Run:
        """Validate params against the recipe's ParamSpecs and start one session per device."""
        ...

    async def stop(self, run_id: str) -> Run: ...

    async def resume(self, run_id: str, device_id: str | None = None) -> Run:
        """Continue after a hold (e.g. a find); None resumes every held device."""
        ...

    def finds(self, run_id: str | None = None) -> list[Find]: ...


class Platform(Protocol):
    bus: EventBus
    devices: DeviceManager
    recipes: RecipeRegistry
    runs: RunManager

    async def start(self) -> None: ...

    async def close(self) -> None: ...
