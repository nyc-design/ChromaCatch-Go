"""CorePlatform: the interfaces.Platform the server and the CLI drive."""

from __future__ import annotations

from ccdroid.bus import EventBus
from ccdroid.config import Settings
from ccdroid.device.manager import AdbFactory, BridgeFactory, DeviceManager
from ccdroid.device.setup import BridgeConnector
from ccdroid.device.setup.base import temporary_bridge
from ccdroid.location.routes import RouteStore
from ccdroid.recipes.registry import RecipeRegistry
from ccdroid.runs import RunManager


class CorePlatform:
    def __init__(
        self,
        settings: Settings,
        bus: EventBus | None = None,
        adb_factory: AdbFactory | None = None,
        bridge_factory: BridgeFactory | None = None,
        bridge_connector: BridgeConnector = temporary_bridge,
    ) -> None:
        self.settings = settings
        self.bus = bus or EventBus()
        self.devices = DeviceManager(
            settings, self.bus, adb_factory, bridge_factory, bridge_connector
        )
        self.recipes = RecipeRegistry(settings.recipes_dir)
        self.runs = RunManager(self.devices, self.recipes, self.bus, settings)

    async def start(self, health_loop: bool = True) -> None:
        """Load saved devices and (optionally) start the periodic health refresh."""
        self.devices.load()
        if health_loop:
            self.devices.start_health_loop()

    def routes(self) -> list[str]:
        """Names of the saved routes (GPX files in settings.routes_dir)."""
        return RouteStore(self.settings.routes_dir).names()

    async def close(self, remove_test_providers: bool = True) -> None:
        """Stop runs, then close bridge forwards and (by default) remove the test location
        providers, which hands location back to the device's real providers."""
        await self.runs.stop_all()
        await self.devices.close(remove_test_providers)
