"""RunManager: starts, stops and resumes runs (in memory; the app's store persists RUN events)."""

from __future__ import annotations

import uuid
from typing import Any

from ccdroid.bus import EventBus
from ccdroid.config import Settings
from ccdroid.device.manager import DeviceManager
from ccdroid.location.routes import RouteStore
from ccdroid.models import DeviceState, EventKind, Find, LogLine, PlatformEvent, Run, RunState
from ccdroid.recipes.params import validate_params
from ccdroid.recipes.registry import RecipeRegistry
from ccdroid.recipes.runner import RunController


class RunStartError(ValueError):
    pass


class RunNotFound(KeyError):
    pass


class RunManager:
    """Implements interfaces.RunManager. Devices in an active run are BUSY."""

    def __init__(
        self, devices: DeviceManager, recipes: RecipeRegistry, bus: EventBus, settings: Settings
    ) -> None:
        self.devices = devices
        self.recipes = recipes
        self.bus = bus
        self.settings = settings
        self._controllers: dict[str, RunController] = {}
        self._finds: list[Find] = []

    def get(self, run_id: str) -> Run:
        return self.controller(run_id).run

    def controller(self, run_id: str) -> RunController:
        try:
            return self._controllers[run_id]
        except KeyError:
            raise RunNotFound(f"unknown run {run_id!r}") from None

    async def start(self, recipe: str, device_ids: list[str], params: dict[str, Any]) -> Run:
        spec = self.recipes.spec(recipe)
        if not device_ids:
            raise RunStartError("pick at least one device")
        if len(set(device_ids)) != len(device_ids):
            raise RunStartError("a device can only appear once in a run")
        if spec.max_devices is not None and len(device_ids) > spec.max_devices:
            raise RunStartError(f"{recipe} runs on at most {spec.max_devices} device(s)")
        warnings: list[str] = []
        for device_id in device_ids:
            device = self.devices.get(device_id)
            if device.state == DeviceState.BUSY or device.run_id:
                raise RunStartError(f"{device_id} is busy with run {device.run_id}")
            if device.state == DeviceState.OFFLINE:
                raise RunStartError(f"{device_id} is offline; refresh it first")
            if device.state == DeviceState.NEEDS_SETUP:
                failing = ", ".join(check.id for check in device.checks if not check.ok)
                warnings.append(f"{device_id} has failing setup checks: {failing}")
        validated = validate_params(spec.params, params, RouteStore(self.settings.routes_dir))
        run = Run(
            id=uuid.uuid4().hex[:8],
            recipe=recipe,
            device_ids=list(device_ids),
            params=validated,
            device_states={device_id: RunState.STARTING for device_id in device_ids},
        )
        controller = RunController(
            run, spec, self.devices, self.bus, self.settings, self._finds.append
        )
        self._controllers[run.id] = controller
        for device_id in device_ids:
            self.devices.mark_busy(device_id, run.id)
        for warning in warnings:
            line = LogLine(level="warning", message=warning, run_id=run.id)
            self.bus.publish(PlatformEvent(kind=EventKind.LOG, payload=line))
        controller.publish_run()
        controller.start()
        return run

    async def stop(self, run_id: str) -> Run:
        controller = self.controller(run_id)
        await controller.stop()
        return controller.run

    async def resume(self, run_id: str, device_id: str | None = None) -> Run:
        controller = self.controller(run_id)
        if device_id is not None and device_id not in controller.sessions:
            raise RunNotFound(f"device {device_id} is not part of run {run_id}")
        controller.resume(device_id)
        return controller.run

    async def wait(self, run_id: str) -> Run:
        """Wait until the run ends (used by the headless CLI)."""
        controller = self.controller(run_id)
        if controller.task is not None:
            await controller.task
        return controller.run

    def finds(self, run_id: str | None = None) -> list[Find]:
        return [find for find in self._finds if run_id is None or find.run_id == run_id]

    async def stop_all(self) -> None:
        for controller in list(self._controllers.values()):
            if controller.task is not None and not controller.task.done():
                await controller.stop()

    # Defined last: a method named `list` would shadow the builtin in later annotations.
    def list(self) -> list[Run]:
        return [controller.run for controller in self._controllers.values()]
