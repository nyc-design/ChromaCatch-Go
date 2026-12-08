"""Built-in recipe actions. Each one is `async fn(ctx, params)` with a Pydantic Params model."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any, Literal

from pydantic import Field, field_validator

from ccdroid.bridge.client import REPORT_ALL_SETTING, BridgeError, BridgeMode, EventStream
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


ACTIVE_PHASE = "active"


class ModeStartParams(ToolParams):
    mode: str | int = "enhancer"
    wait_ready: bool = True  # wait for the status phase "Active" (a good start takes ~35 s)
    timeout_s: float = Field(180.0, gt=0)  # per attempt
    retries: int = Field(2, ge=0, le=5)  # extra attempts after a failed start
    # A game left running by an earlier session made the native start fail on BlueStacks
    # (native_initialization_rejected); a force-stopped game started cleanly.
    force_stop_game: bool = True
    restart: bool = False  # restart when the same mode already runs


class ModeStartFailed(ActionError):
    pass


def start_failure_reason(fields: dict[str, Any]) -> str:
    startup = fields.get("startup") or {}
    failure = startup.get("last_failure") or {}
    return str(fields.get("reason") or failure.get("error") or "unknown reason")


async def wait_mode_active(events: EventStream, timeout_s: float) -> None:
    """Return once a `status` event reports phase "Active"; raise ModeStartFailed when the
    session finishes (or its startup fails) first, or on timeout."""

    async def watch() -> None:
        async for event in events:
            if event.name != "status":
                continue
            startup = event.get("startup") or {}
            if event.get("finished") or startup.get("state") == "failed":
                raise ModeStartFailed(start_failure_reason(event.fields))
            if str(event.get("phase") or "").strip().lower().startswith(ACTIVE_PHASE):
                return

    try:
        await asyncio.wait_for(watch(), timeout_s)
    except TimeoutError:
        raise ModeStartFailed(f"not Active within {timeout_s:.0f} s") from None


@action("bridge.mode_start", ModeStartParams)
async def bridge_mode_start(ctx: SessionContext, params: ModeStartParams) -> None:
    """Start a SilphMod mode: 1 Farmer, 2 Kecleon, 3 Rocket, 5 Enhancer, 6 AutoRaid, 7 AutoHunting.

    Force-stops the game before every attempt, waits for the phase "Active", and retries a
    failed start `retries` more times before failing the device session.
    """
    mode = BridgeMode.parse(params.mode)
    name = mode.name.lower()
    await ctx.runtime.connect_bridge()
    status = await ctx.bridge.status()
    if status.running:
        if status.mode == int(mode) and not params.restart:
            ctx.log(f"{name} already running")
            return
        await ctx.bridge.mode_stop(wait=True)
    attempts = 1 + params.retries
    last_error: ModeStartFailed | None = None
    for attempt in range(1, attempts + 1):
        if params.force_stop_game:
            await ctx.adb.stop_app(ctx.settings.game_package)
        # Listen before starting so the first status events are not missed.
        with ctx.bridge.event_stream() as events:
            result = await ctx.bridge.mode_start(mode)
            ctx.log(f"starting {name} (attempt {attempt}/{attempts}, {result.get('route', '?')})")
            if not params.wait_ready:
                return
            try:
                await wait_mode_active(events, params.timeout_s)
            except ModeStartFailed as error:
                last_error = error
                ctx.log(f"{name} start attempt {attempt} failed: {error}", "warning")
                ctx.count("mode_start_failures")
                with contextlib.suppress(BridgeError):
                    await ctx.bridge.mode_stop(wait=True)
                continue
        ctx.log(f"{name} active")
        return
    raise ActionError(f"{name} failed to start after {attempts} attempts: {last_error}")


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
    # Live setting enh.scanner.reportAll: the bridge then emits `scan` for every checked
    # Pokémon, so target rules see more than the scanner's own trait filters. None = unchanged.
    report_all: bool | None = None


@action("scanner.set", ScannerSetParams)
async def scanner_set(ctx: SessionContext, params: ScannerSetParams) -> None:
    """Configure the Wild Scanner filters by trait names (and optionally report every scan)."""
    await ctx.runtime.connect_bridge()
    result = await ctx.bridge.scanner_set(
        params.traits, params.enabled, params.shiny_map, params.restart
    )
    if result.get("restart_required"):
        ctx.log("scanner saved; Enhancer must restart to apply it", "warning")
    if params.report_all is not None:
        await ctx.bridge.settings_set({REPORT_ALL_SETTING: params.report_all})
    report = "" if params.report_all is None else f", report all {params.report_all}"
    ctx.log(f"scanner {'on' if params.enabled else 'off'}: {params.traits}{report}")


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
