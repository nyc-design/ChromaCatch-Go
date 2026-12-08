"""Runs a recipe: one asyncio session per device, with watch handlers beside the steps.

Each session connects the device's shared bridge client, then reads its events while the
steps run. Every sighting is published as SIGHTING and every catch result as CATCH; when
an event passes a watch's detection, the watch's actions run as their own task, so a
handler can hold the walk, publish a FIND and pause the device while the walk step simply
waits (its spoofer is held). Resuming releases the hold and the walk carries on.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from ccdroid.bridge.client import (
    CONNECTION_EVENT,
    SCAN_EVENT,
    SIGHTING_EVENT,
    BridgeEvent,
    EventStream,
    catch_result_from_event,
    sighting_from_event,
)
from ccdroid.bus import EventBus
from ccdroid.config import Settings
from ccdroid.device.manager import DeviceManager
from ccdroid.models import EventKind, Find, PlatformEvent, Run, RunState, Sighting
from ccdroid.recipes.model import RecipeSpec, StepSpec, WatchSpec
from ccdroid.recipes.templating import render
from ccdroid.toolbox.context import SessionContext
from ccdroid.toolbox.registry import REGISTRY, ActionError

FINALLY_STEP_TIMEOUT_S = 60.0
# Encounter ids remembered per session to dedupe `scan` against `sighting`.
MAX_REMEMBERED_ENCOUNTERS = 20_000
TERMINAL_STATES = {RunState.FINISHED, RunState.STOPPED, RunState.FAILED}
logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class EncounterRecord:
    published: bool = False  # a SIGHTING event already went out for this encounter


class RunController:
    """Owns one Run: its device sessions, its aggregate state and its RUN events."""

    def __init__(
        self,
        run: Run,
        recipe: RecipeSpec,
        devices: DeviceManager,
        bus: EventBus,
        settings: Settings,
        on_find: Callable[[Find], None],
    ) -> None:
        self.run = run
        self.recipe = recipe
        self.devices = devices
        self.bus = bus
        self.settings = settings
        self.on_find = on_find
        self.sessions = {device_id: DeviceSession(self, device_id) for device_id in run.device_ids}
        self.stopping = False
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run_all(), name=f"run-{self.run.id}")

    def publish_run(self) -> None:
        self.bus.publish(PlatformEvent(kind=EventKind.RUN, payload=self.run.model_copy(deep=True)))

    def set_device_state(self, device_id: str, state: RunState) -> None:
        self.run.device_states[device_id] = state
        if self.run.state not in TERMINAL_STATES:
            states = set(self.run.device_states.values())
            if RunState.PAUSED in states:
                self.run.state = RunState.PAUSED
            elif states & {RunState.RUNNING, RunState.STARTING}:
                self.run.state = RunState.RUNNING
        self.publish_run()

    async def _run_all(self) -> None:
        tasks = [
            asyncio.create_task(session.run(), name=f"session-{self.run.id}-{session.device_id}")
            for session in self.sessions.values()
        ]
        for session, task in zip(self.sessions.values(), tasks, strict=True):
            session.task = task
        results = await asyncio.gather(*tasks, return_exceptions=True)
        final_states = [
            result if isinstance(result, RunState) else RunState.FAILED for result in results
        ]
        if self.stopping:
            self.run.state = RunState.STOPPED
        elif RunState.FAILED in final_states:
            self.run.state = RunState.FAILED
        else:
            self.run.state = RunState.FINISHED
        self.run.ended_at = utc_now()
        for device_id in self.run.device_ids:
            self.devices.release(device_id)
        self.publish_run()

    async def stop(self) -> None:
        self.stopping = True
        for session in self.sessions.values():
            if session.task is not None and not session.task.done():
                session.task.cancel()
        if self.task is not None:
            await asyncio.shield(self.task)

    def resume(self, device_id: str | None = None) -> bool:
        targets = [self.sessions[device_id]] if device_id else list(self.sessions.values())
        return any([session.ctx.resume() for session in targets])


class DeviceSession:
    """One device's part of a run; also the SessionHooks its SessionContext calls back into."""

    def __init__(self, controller: RunController, device_id: str) -> None:
        self.controller = controller
        self.device_id = device_id
        self.task: asyncio.Task[RunState] | None = None
        devices = controller.devices
        self.ctx = SessionContext(
            run=controller.run,
            device=devices.get(device_id),
            runtime=devices.runtime(device_id),
            bus=controller.bus,
            settings=controller.settings,
            params=controller.run.params,
            hooks=self,
        )
        self._handlers: set[asyncio.Task[None]] = set()
        self._encounters: OrderedDict[str, EncounterRecord] = OrderedDict()
        self._main_step = ""

    # --- SessionHooks --------------------------------------------------------------

    def publish_run(self) -> None:
        self.controller.publish_run()

    def record_find(self, find: Find) -> None:
        self.controller.on_find(find)
        self.controller.bus.publish(PlatformEvent(kind=EventKind.FIND, payload=find))

    def set_device_state(self, state: RunState) -> None:
        self.controller.set_device_state(self.device_id, state)

    # --- session ---------------------------------------------------------------------

    @property
    def recipe(self) -> RecipeSpec:
        return self.controller.recipe

    async def run(self) -> RunState:
        ctx = self.ctx
        events: EventStream | None = None
        pump: asyncio.Task[None] | None = None
        state = RunState.FAILED
        try:
            self.set_device_state(RunState.RUNNING)
            await ctx.runtime.connect_bridge()
            # Register for events before the first step so no early sighting is missed.
            events = ctx.bridge.event_stream()
            pump = asyncio.create_task(self._pump(events), name=f"pump-{self.device_id}")
            for index, step in enumerate(self.recipe.steps, start=1):
                await ctx.checkpoint()
                self._main_step = f"{index}/{len(self.recipe.steps)} {step.title}"
                await self._run_step(step, ctx, self._template_context(), self._main_step)
            # Let handlers that are still busy (e.g. paused on a find) finish first.
            while self._handlers:
                await asyncio.gather(*list(self._handlers), return_exceptions=True)
            state = RunState.FINISHED
            ctx.log("recipe finished")
        except asyncio.CancelledError:
            state = RunState.STOPPED
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            ctx.log("stopped")
        except Exception as error:
            state = RunState.FAILED
            message = f"{self.device_id}: {error}"
            self.controller.run.error = message
            ctx.log(f"failed: {error}", "error")
            logger.exception("session %s failed", self.device_id)
        finally:
            for task in [*self._handlers, *([pump] if pump else [])]:
                task.cancel()
            await asyncio.gather(*self._handlers, *([pump] if pump else []), return_exceptions=True)
            if events is not None:
                events.close()
            ctx.control.resumed.set()
            ctx.spoofer.release()
            await self._run_finally()
            self.set_device_state(state)
        return state

    async def _run_finally(self) -> None:
        for step in self.recipe.finally_:
            try:
                await asyncio.wait_for(
                    self._run_step(
                        step, self.ctx, self._template_context(), f"finally {step.title}"
                    ),
                    FINALLY_STEP_TIMEOUT_S,
                )
            except Exception as error:  # cleanup must try every step
                self.ctx.log(f"finally {step.action} failed: {error}", "warning")

    async def _run_step(
        self, step: StepSpec, ctx: SessionContext, template_context: dict[str, Any], label: str
    ) -> None:
        spec = REGISTRY.action(step.action)
        try:
            params = spec.params_model.model_validate(render(step.with_, template_context))
        except ValidationError as error:
            raise ActionError(f"{step.action}: invalid params: {error}") from error
        ctx.set_step(label)
        await spec.function(ctx, params)

    def _template_context(
        self,
        event: BridgeEvent | None = None,
        sighting: Sighting | None = None,
        match: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "params": self.ctx.params,
            "device": self.ctx.device.model_dump(mode="json"),
            "run": {"id": self.controller.run.id, "recipe": self.controller.run.recipe},
            "event": {"name": event.name, **event.fields} if event else {},
            "sighting": sighting.model_dump(mode="json") if sighting else None,
            "match": match or {},
        }

    # --- events and watches ----------------------------------------------------------------

    async def _pump(self, events: EventStream) -> None:
        async for event in events:
            try:
                await self._on_event(event)
            except Exception as error:  # one bad event must not stop the watches
                self.ctx.log(f"event {event.name}: {error}", "warning")

    async def _on_event(self, event: BridgeEvent) -> None:
        ctx = self.ctx
        if event.name in (SIGHTING_EVENT, SCAN_EVENT):
            await self._on_sighting(event)
            return
        if event.name == "catch_result":
            result = catch_result_from_event(self.device_id, event)
            if result is not None:
                ctx.bus.publish(PlatformEvent(kind=EventKind.CATCH, payload=result))
                ctx.count(result.outcome)
        elif event.name == CONNECTION_EVENT and not event.get("connected"):
            ctx.log(f"bridge disconnected ({event.get('reason')}); reconnecting", "warning")
        for watch in self.recipe.watch:
            if watch.on == event.name:
                await self._evaluate_watch(watch, event, None)

    async def _on_sighting(self, event: BridgeEvent) -> None:
        """Handle `sighting` and `scan` (every checked Pokémon when reportAll is on).

        One encounter can arrive as both, so rules run once per encounter id. The dashboard
        gets every `sighting`, but a `scan` only when it matched a rule, to avoid a flood.
        """
        ctx = self.ctx
        is_scan = event.name == SCAN_EVENT
        if is_scan:
            ctx.count("scanned")
        sighting = sighting_from_event(self.device_id, event, ctx.spoofer.current)
        if sighting is None:
            return
        record = self._encounters.get(sighting.encounter_id)
        matched = False
        if record is None:
            record = self._encounters[sighting.encounter_id] = EncounterRecord()
            if len(self._encounters) > MAX_REMEMBERED_ENCOUNTERS:
                self._encounters.popitem(last=False)
            for watch in self.recipe.watch:
                # `on: sighting` watches see scans too; `on: scan` watches only scans.
                if watch.on == SIGHTING_EVENT or watch.on == event.name:
                    matched = await self._evaluate_watch(watch, event, sighting) or matched
        if (not is_scan or matched) and not record.published:
            record.published = True
            ctx.bus.publish(PlatformEvent(kind=EventKind.SIGHTING, payload=sighting))
            ctx.count("sightings")

    async def _evaluate_watch(
        self, watch: WatchSpec, event: BridgeEvent, sighting: Sighting | None
    ) -> bool:
        """Run the watch's detection; on a match start its actions and return True."""
        spec = REGISTRY.detection(watch.detection_name)
        template_context = self._template_context(event, sighting)
        raw_params = render(watch.with_, template_context)
        if watch.match is not None and spec.match_param:
            raw_params[spec.match_param] = render(watch.match, template_context)
        params = spec.params_model.model_validate(raw_params)
        handler_ctx = self.ctx.for_event(event, sighting, {})
        matched = await spec.function(handler_ctx, params, event)
        if matched is None:
            return False
        handler_ctx.match = matched
        task = asyncio.create_task(
            self._handle(watch, handler_ctx, self._template_context(event, sighting, matched)),
            name=f"watch-{self.device_id}-{watch.on}",
        )
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)
        return True

    async def _handle(
        self, watch: WatchSpec, ctx: SessionContext, template_context: dict[str, Any]
    ) -> None:
        try:
            for step in watch.do:
                await self._run_step(step, ctx, template_context, f"on {watch.on}: {step.title}")
        except asyncio.CancelledError:
            raise
        except Exception as error:  # a failed alert must not end the patrol
            ctx.log(f"watch {watch.on} failed: {error}", "error")
            ctx.count("watch_errors")
        finally:
            if self._main_step:
                self.ctx.run.current_step[self.device_id] = self._main_step
                self.publish_run()
