"""Built-in recipe actions. Each one is `async fn(ctx, params)` with a Pydantic Params model."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from pydantic import Field, field_validator

from ccdroid.bridge.client import BridgeError, BridgeMode, EventStream
from ccdroid.location.geo import parse_latlon
from ccdroid.models import Find, LatLon
from ccdroid.toolbox.context import SessionContext
from ccdroid.toolbox.registry import ActionError, NoParams, ToolParams, action

# --- game -------------------------------------------------------------------------


class GameLaunchParams(ToolParams):
    wait_s: float = Field(0.0, ge=0)


@action("game.launch", GameLaunchParams)
async def game_launch(ctx: SessionContext, params: GameLaunchParams) -> None:
    """Open Pokémon GO (never updates it)."""
    await ctx.adb.start_app(ctx.settings.game_package)
    ctx.log("launched the game")
    if params.wait_s:
        await asyncio.sleep(params.wait_s)


@action("game.stop", NoParams)
async def game_stop(ctx: SessionContext, params: NoParams) -> None:
    """Force-stop Pokémon GO."""
    await ctx.adb.stop_app(ctx.settings.game_package)
    ctx.log("stopped the game")


# --- bridge -------------------------------------------------------------------------


class ModeStartParams(ToolParams):
    mode: str | int = "enhancer"
    wait_ready: bool = True  # wait for the engine to connect (cold starts can take ~60 s)
    timeout_s: float = Field(240.0, gt=0)
    restart: bool = False  # restart when the same mode already runs


async def wait_mode_ready(events: EventStream, timeout_s: float) -> None:
    """Return on the first engine snapshot or a `status` with startup.state=connected."""

    async def watch() -> None:
        async for event in events:
            if event.name == "snapshot":
                return
            if event.name != "status":
                continue
            startup = event.get("startup") or {}
            if startup.get("state") == "connected":
                return
            if startup.get("state") == "failed" or event.get("finished"):
                failure = startup.get("last_failure") or {}
                reason = event.get("reason") or failure.get("error") or "unknown reason"
                raise ActionError(f"mode failed to start: {reason}")

    try:
        await asyncio.wait_for(watch(), timeout_s)
    except TimeoutError:
        raise ActionError(f"mode did not connect within {timeout_s:.0f} s") from None


@action("bridge.mode_start", ModeStartParams)
async def bridge_mode_start(ctx: SessionContext, params: ModeStartParams) -> None:
    """Start a SilphMod mode: 1 Farmer, 2 Kecleon, 3 Rocket, 5 Enhancer, 6 AutoRaid, 7 AutoHunting.

    Waits for the engine to connect unless wait_ready is false.
    """
    mode = BridgeMode.parse(params.mode)
    await ctx.runtime.connect_bridge()
    with ctx.bridge.event_stream() as events:
        try:
            result = await ctx.bridge.mode_start(mode)
        except BridgeError as error:
            if error.code != "already_running":
                raise
            status = await ctx.bridge.status()
            if status.mode == int(mode) and not params.restart:
                ctx.log(f"{mode.name.lower()} already running")
                return
            await ctx.bridge.mode_stop(wait=True)
            result = await ctx.bridge.mode_start(mode)
        ctx.log(f"started {mode.name.lower()} (route {result.get('route', '?')})")
        if params.wait_ready:
            await wait_mode_ready(events, params.timeout_s)
            ctx.log(f"{mode.name.lower()} connected")


class ModeStopParams(ToolParams):
    wait: bool = True


@action("bridge.mode_stop", ModeStopParams)
async def bridge_mode_stop(ctx: SessionContext, params: ModeStopParams) -> None:
    """Stop the running SilphMod mode (no-op when idle)."""
    await ctx.runtime.connect_bridge()
    result = await ctx.bridge.mode_stop(wait=params.wait)
    if result.get("was_running"):
        ctx.log("stopped the running mode")


class SettingsSetParams(ToolParams):
    values: dict[str, Any]
    validate_mode: str | int | None = None


@action("bridge.settings_set", SettingsSetParams)
async def bridge_settings_set(ctx: SessionContext, params: SettingsSetParams) -> None:
    """Write SilphMod settings (native-settings keys, e.g. hunting.maxChecks)."""
    await ctx.runtime.connect_bridge()
    validate = None if params.validate_mode is None else int(BridgeMode.parse(params.validate_mode))
    await ctx.bridge.settings_set(params.values, validate)
    ctx.log(f"settings: {', '.join(params.values)}")


class ScannerSetParams(ToolParams):
    traits: str | list[str] = "shiny"  # names: shiny hundo nundo legendary xxl xxs
    enabled: bool = True
    shiny_map: bool | None = None
    restart: bool = False  # restart Enhancer so a running scanner picks the change up


@action("scanner.set", ScannerSetParams)
async def scanner_set(ctx: SessionContext, params: ScannerSetParams) -> None:
    """Configure the Wild Scanner filters by trait names."""
    await ctx.runtime.connect_bridge()
    result = await ctx.bridge.scanner_set(
        params.traits, params.enabled, params.shiny_map, params.restart
    )
    if result.get("restart_required"):
        ctx.log("scanner saved; Enhancer must restart to apply it", "warning")
    ctx.log(f"scanner {'on' if params.enabled else 'off'}: {params.traits}")


class AccountSwitchParams(ToolParams):
    account: str
    timeout_s: float = Field(300.0, gt=0)


@action("account.switch", AccountSwitchParams)
async def account_switch(ctx: SessionContext, params: AccountSwitchParams) -> None:
    """Switch to a saved account (Enhancer must run and be on the map)."""
    await ctx.runtime.connect_bridge()
    with ctx.bridge.event_stream() as events:
        await ctx.bridge.accounts_switch(params.account)

        async def finished() -> str:
            async for event in events:
                if event.name == "account_switch" and not event.get("busy", True):
                    return str(event.get("status") or "")
            return ""

        try:
            status = await asyncio.wait_for(finished(), params.timeout_s)
        except TimeoutError:
            raise ActionError("account switch did not finish in time") from None
    ctx.log(f"account switch: {status}")


# --- location -----------------------------------------------------------------------


class TeleportParams(ToolParams):
    location: LatLon | None = None
    route: str | None = None  # teleport to the start of this route instead

    @field_validator("location", mode="before")
    @classmethod
    def parse_text(cls, value: Any) -> Any:
        return parse_latlon(value) if isinstance(value, str) else value


@action("location.teleport", TeleportParams)
async def location_teleport(ctx: SessionContext, params: TeleportParams) -> None:
    """Jump to a location (or the start of a route) through the device's spoofer."""
    if params.location is not None:
        target = params.location
    elif params.route:
        target = ctx.routes.resolve(params.route).start
    else:
        raise ActionError("location.teleport needs `location` or `route`")
    await ctx.spoofer.teleport(target)
    ctx.log(f"teleported to {target}")


class WalkRouteParams(ToolParams):
    route: str
    speed_kmh: float = Field(13.0, gt=0, le=60)
    laps: int = Field(0, ge=0)  # 0 walks until the run stops
    # Spread several devices round the loop so they do not walk in lockstep.
    spread: bool = True


@action("location.walk_route", WalkRouteParams)
async def location_walk_route(ctx: SessionContext, params: WalkRouteParams) -> None:
    """Walk a looping route at a steady speed; holds and resumes keep the place on the loop."""
    path = ctx.routes.resolve(params.route)
    start_m = 0.0
    if params.spread and ctx.device_id in ctx.run.device_ids:
        start_m = path.length_m * ctx.run.device_ids.index(ctx.device_id) / len(ctx.run.device_ids)
    laps = params.laps or None
    ctx.log(
        f"walking {params.route}: {path.length_m:.0f} m loop at {params.speed_kmh:g} km/h, "
        f"{laps or 'endless'} laps"
    )
    result = await ctx.spoofer.walk(path, params.speed_kmh, laps, start_m)
    ctx.count("walked_m", round(result.distance_m))
    if result.interrupted:
        ctx.log("walk ended early by a teleport", "warning")


class WalkToParams(ToolParams):
    location: LatLon
    speed_kmh: float = Field(13.0, gt=0, le=60)

    @field_validator("location", mode="before")
    @classmethod
    def parse_text(cls, value: Any) -> Any:
        return parse_latlon(value) if isinstance(value, str) else value


@action("location.walk_to", WalkToParams)
async def location_walk_to(ctx: SessionContext, params: WalkToParams) -> None:
    """Walk a straight line to a location."""
    await ctx.spoofer.walk_to(params.location, params.speed_kmh)


@action("location.hold", NoParams)
async def location_hold(ctx: SessionContext, params: NoParams) -> None:
    """Stop moving; the position keeps being sent so the game sees no GPS dropout."""
    ctx.hold()
    ctx.log(f"holding at {ctx.spoofer.current}")


@action("location.release", NoParams)
async def location_release(ctx: SessionContext, params: NoParams) -> None:
    """Continue a held walk."""
    ctx.spoofer.release()


# --- flow -------------------------------------------------------------------------------


class WaitParams(ToolParams):
    seconds: float = Field(ge=0)


@action("wait", WaitParams)
async def wait(ctx: SessionContext, params: WaitParams) -> None:
    """Sleep for a number of seconds."""
    await asyncio.sleep(params.seconds)


class PauseParams(ToolParams):
    reason: str = ""


@action("run.pause", PauseParams)
async def run_pause(ctx: SessionContext, params: PauseParams) -> None:
    """Pause this device until the user resumes it (dashboard, ntfy button or CLI)."""
    await ctx.pause(params.reason or str(ctx.match.get("rule", "")))


class LogParams(ToolParams):
    message: str
    level: Literal["debug", "info", "warning", "error"] = "info"


@action("log", LogParams)
async def log(ctx: SessionContext, params: LogParams) -> None:
    """Write a line to the run log."""
    ctx.log(params.message, params.level)


# --- screen -------------------------------------------------------------------------------


class TapTextParams(ToolParams):
    text: str
    timeout_s: float = Field(20.0, ge=0)
    exact: bool = False
    required: bool = True


@action("screen.tap_text", TapTextParams)
async def screen_tap_text(ctx: SessionContext, params: TapTextParams) -> None:
    """Tap an Android UI element by its text, description or id (not inside the game)."""
    tapped = await ctx.screen.tap_text(params.text, params.timeout_s, params.exact)
    if not tapped and params.required:
        raise ActionError(f"no UI element {params.text!r} within {params.timeout_s:g} s")


# --- alerts -------------------------------------------------------------------------------


class FindParams(ToolParams):
    rule: str | None = None  # default: the rule the watch matched
    held: bool | None = None  # default: whether the spoofer is holding


@action("alert.find", FindParams)
async def alert_find(ctx: SessionContext, params: FindParams) -> None:
    """Publish a FIND for the sighting that fired this watch (the app's alerter pushes it)."""
    if ctx.sighting is None:
        raise ActionError("alert.find only works inside a `sighting` watch")
    rule = params.rule or str(ctx.match.get("rule") or "manual")
    find = Find(
        id=uuid.uuid4().hex[:12],
        run_id=ctx.run.id,
        device_id=ctx.device_id,
        rule=rule,
        sighting=ctx.sighting,
        held=ctx.spoofer.held if params.held is None else params.held,
    )
    ctx.hooks.record_find(find)
    ctx.count("finds")
    ctx.log(f"FIND {rule}: {ctx.sighting.name} IV {ctx.sighting.iv}% at {ctx.sighting.location}")
