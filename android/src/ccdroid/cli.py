"""`ccdroid` command line: serve the dashboard, manage devices and routes, run recipes headless."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any, TypeVar

import typer

from ccdroid.config import Settings, load_settings
from ccdroid.location.geo import parse_latlon
from ccdroid.location.routes import RouteStore, load_gpx, osrm_loop, ring, walked_twice_m
from ccdroid.models import DeviceKind, EventKind, PlatformEvent, RunState
from ccdroid.platform import CorePlatform

app = typer.Typer(no_args_is_help=True, help="ChromaCatch Android automation (ccdroid).")
devices_app = typer.Typer(no_args_is_help=True, help="Add, check and fix devices.")
bridge_app = typer.Typer(no_args_is_help=True, help="Talk to the SilphMod bridge directly.")
routes_app = typer.Typer(no_args_is_help=True, help="Saved walking routes (GPX).")
recipes_app = typer.Typer(no_args_is_help=True, help="Recipes in the recipes folder.")
app.add_typer(devices_app, name="devices")
app.add_typer(bridge_app, name="bridge")
app.add_typer(routes_app, name="routes")
app.add_typer(recipes_app, name="recipes")

ConfigOption = Annotated[
    Path | None, typer.Option("--config", "-c", help="ccdroid.toml (default: $CCDROID_CONFIG)")
]
DeviceOption = Annotated[str, typer.Option("--device", "-d", help="device id, e.g. bs1")]
ResultT = TypeVar("ResultT")


def _settings(config: Path | None) -> Settings:
    return load_settings(config)


def _with_platform(
    config: Path | None,
    body: Callable[[CorePlatform], Awaitable[ResultT]],
    remove_test_providers: bool = True,
) -> ResultT:
    async def main() -> ResultT:
        platform = CorePlatform(_settings(config))
        await platform.start(health_loop=False)
        try:
            return await body(platform)
        finally:
            await platform.close(remove_test_providers)

    return _run(main())


def _run(coroutine: Coroutine[Any, Any, ResultT]) -> ResultT:
    try:
        return asyncio.run(coroutine)
    except KeyboardInterrupt:
        raise typer.Exit(130) from None
    except (LookupError, ValueError) as error:
        # Unknown ids are KeyErrors and rejected requests ValueErrors; print the message only.
        # str(KeyError("x")) is "'x'", so use the message itself.
        message = error.args[0] if isinstance(error, KeyError) and error.args else error
        typer.echo(f"error: {message}", err=True)
        raise typer.Exit(2) from None


def _print_device(device: Any) -> None:
    typer.echo(f"{device.id:10} {device.kind:15} {device.serial:22} {device.state}")
    for check in device.checks:
        mark = "ok " if check.ok else ("FIX" if check.fixable else "!! ")
        typer.echo(f"    [{mark}] {check.id:14} {check.detail}")


# --- serve -------------------------------------------------------------------------


@app.command()
def serve(
    config: ConfigOption = None,
    host: Annotated[str | None, typer.Option(help="bind address")] = None,
    port: Annotated[int | None, typer.Option(help="port")] = None,
    fake: Annotated[
        bool, typer.Option("--fake", help="serve simulated devices and runs (no adb needed)")
    ] = False,
    log_level: Annotated[str, typer.Option(help="uvicorn log level")] = "info",
) -> None:
    """Run the API and dashboard (the server's lifespan starts and closes the platform)."""
    settings = _settings(config)
    if host is not None:
        settings.host = host
    if port is not None:
        settings.port = port
    # Imported lazily so the core (devices, run) works without the server package.
    try:
        from ccdroid.server.app import serve as serve_app  # pyright: ignore[reportMissingImports]
        from ccdroid.server.fake import FakePlatform  # pyright: ignore[reportMissingImports]
    except ImportError as error:
        typer.echo(f"the server package is not available: {error}", err=True)
        raise typer.Exit(1) from error
    platform = FakePlatform(simulate=True) if fake else CorePlatform(settings)
    serve_app(platform, settings, log_level=log_level)


# --- devices -------------------------------------------------------------------------


@devices_app.command("list")
def devices_list(config: ConfigOption = None) -> None:
    """Saved devices with their last known state (run `refresh` to re-check)."""

    async def body(platform: CorePlatform) -> None:
        for device in await platform.devices.list():
            _print_device(device)

    _with_platform(config, body)


@devices_app.command("add")
def devices_add(
    device_id: Annotated[str, typer.Argument(help="short id, e.g. bs1")],
    serial: Annotated[str, typer.Argument(help="adb serial, e.g. 127.0.0.1:5555")],
    kind: Annotated[DeviceKind, typer.Option(help="device kind")] = DeviceKind.BLUESTACKS_AIR,
    label: Annotated[str, typer.Option(help="display name")] = "",
    config: ConfigOption = None,
) -> None:
    """Add a device, `adb connect` it and run the setup checks."""

    async def body(platform: CorePlatform) -> None:
        _print_device(await platform.devices.add(device_id, serial, kind, label))

    _with_platform(config, body)


@devices_app.command("refresh")
def devices_refresh(
    device_id: Annotated[str | None, typer.Argument(help="device id (default: all)")] = None,
    config: ConfigOption = None,
) -> None:
    """Reconnect and re-run the setup checks."""

    async def body(platform: CorePlatform) -> None:
        ids = [device_id] if device_id else [d.id for d in await platform.devices.list()]
        for each_id in ids:
            _print_device(await platform.devices.refresh(each_id))

    _with_platform(config, body)


@devices_app.command("fix")
def devices_fix(
    device_id: Annotated[str, typer.Argument()],
    check_id: Annotated[str, typer.Argument(help="check id, or 'all' for every fixable one")],
    config: ConfigOption = None,
) -> None:
    """Run a setup adapter's automatic fix, then re-check."""

    async def body(platform: CorePlatform) -> None:
        device = await platform.devices.refresh(device_id)
        targets = [c.id for c in device.checks if c.fixable] if check_id == "all" else [check_id]
        for target in targets:
            try:
                device = await platform.devices.fix(device_id, target)
                typer.echo(f"fixed {target}")
            except Exception as error:
                typer.echo(f"fix {target} failed: {error}", err=True)
        _print_device(device)

    _with_platform(config, body)


@devices_app.command("remove")
def devices_remove(
    device_id: Annotated[str, typer.Argument()], config: ConfigOption = None
) -> None:
    async def body(platform: CorePlatform) -> None:
        await platform.devices.remove(device_id)
        typer.echo(f"removed {device_id}")

    _with_platform(config, body)


@devices_app.command("teleport")
def devices_teleport(
    device_id: Annotated[str, typer.Argument()],
    location: Annotated[str, typer.Argument(help="LAT,LON")],
    seconds: Annotated[float, typer.Option(help="keep sending the fix this long")] = 30.0,
    config: ConfigOption = None,
) -> None:
    """Teleport through the spoofer and hold the fix for a while (test providers stay)."""

    async def body(platform: CorePlatform) -> None:
        await platform.devices.teleport(device_id, parse_latlon(location))
        typer.echo(f"holding {location} for {seconds:g} s")
        await asyncio.sleep(seconds)

    _with_platform(config, body, remove_test_providers=False)


# --- run -------------------------------------------------------------------------------


def _parse_params(pairs: list[str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator:
            raise typer.BadParameter(f"expected NAME=VALUE, got {pair!r}")
        params[name.strip()] = value
    return params


def describe_event(event: PlatformEvent) -> str:
    payload: Any = event.payload
    time_text = event.at.astimezone().strftime("%H:%M:%S")
    match event.kind:
        case EventKind.RUN:
            devices = ", ".join(
                f"{device_id}={state}:{payload.current_step.get(device_id, '')}"
                for device_id, state in payload.device_states.items()
            )
            return f"{time_text} run {payload.id} {payload.state} [{devices}] {payload.counters}"
        case EventKind.LOG:
            where = f"[{payload.device_id}] " if payload.device_id else ""
            return f"{time_text} {payload.level:7} {where}{payload.message}"
        case EventKind.SIGHTING:
            traits = " ".join(payload.traits) or "-"
            return (
                f"{time_text} sighting [{payload.device_id}] {payload.name} IV {payload.iv}% "
                f"({traits}) at {payload.location}"
            )
        case EventKind.FIND:
            sighting = payload.sighting
            return (
                f"{time_text} *** FIND [{payload.device_id}] {payload.rule}: {sighting.name} "
                f"at {sighting.location}. Type `r {payload.device_id}` to resume."
            )
        case EventKind.CATCH:
            return f"{time_text} catch [{payload.device_id}] {payload.outcome} {payload.name or ''}"
        case EventKind.DEVICE:
            return f"{time_text} device {payload.id} {payload.state} at {payload.location}"
    return f"{time_text} {event.kind}"


def _stdin_lines(loop: asyncio.AbstractEventLoop) -> asyncio.Queue[str | None]:
    """Lines typed on stdin, read on a daemon thread so exiting never waits for input."""
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    def reader() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(queue.put_nowait, line.strip())
        loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=reader, daemon=True).start()
    return queue


@app.command("run")
def run_recipe(
    recipe: Annotated[str, typer.Argument(help="recipe name, e.g. patrol")],
    device: Annotated[list[str], typer.Option("--device", "-d", help="device id (repeatable)")],
    param: Annotated[list[str] | None, typer.Option("--param", "-p", help="NAME=VALUE")] = None,
    release_location: Annotated[
        bool, typer.Option(help="remove the test location providers when the run ends")
    ] = False,
    config: ConfigOption = None,
) -> None:
    """Run a recipe headless and print its events. Type `r [DEVICE]` to resume, `s` to stop."""

    async def body(platform: CorePlatform) -> RunState:
        for device_id in device:
            _print_device(await platform.devices.refresh(device_id))
        async with platform.bus.subscribe() as events:
            run = await platform.runs.start(recipe, list(device), _parse_params(param or []))
            typer.echo(f"run {run.id}: {recipe} on {', '.join(device)}")
            finished = asyncio.create_task(platform.runs.wait(run.id))
            commands = _stdin_lines(asyncio.get_running_loop())

            async def print_events() -> None:
                async for event in events:
                    typer.echo(describe_event(event))

            async def handle_commands() -> None:
                while (line := await commands.get()) is not None:
                    verb, _, target = line.partition(" ")
                    if verb in ("r", "resume"):
                        await platform.runs.resume(run.id, target.strip() or None)
                    elif verb in ("s", "stop", "q", "quit"):
                        await platform.runs.stop(run.id)
                    elif line:
                        typer.echo("commands: r [DEVICE] (resume), s (stop)")

            helpers = [asyncio.create_task(print_events()), asyncio.create_task(handle_commands())]
            try:
                final = await finished
            finally:
                if not finished.done():
                    await platform.runs.stop(run.id)
                for helper in helpers:
                    helper.cancel()
            await asyncio.sleep(0)  # let the last RUN event print
        typer.echo(
            f"run {final.id} ended: {final.state}{' - ' + final.error if final.error else ''}"
        )
        return final.state

    state = _with_platform(config, body, remove_test_providers=release_location)
    raise typer.Exit(0 if state == RunState.FINISHED else 1)


# --- bridge -----------------------------------------------------------------------------


@bridge_app.command("cmd")
def bridge_cmd(
    name: Annotated[str, typer.Argument(help="command, e.g. status or mode.start")],
    arguments: Annotated[str | None, typer.Argument(help="JSON object of arguments")] = None,
    device: DeviceOption = "",
    timeout_s: Annotated[float, typer.Option("--timeout")] = 60.0,
    config: ConfigOption = None,
) -> None:
    """Send one bridge command and print the result."""
    parsed = json.loads(arguments) if arguments else {}
    if not isinstance(parsed, dict):
        raise typer.BadParameter("arguments must be a JSON object")

    async def body(platform: CorePlatform) -> None:
        bridge = platform.devices.runtime(device).bridge
        hello = await bridge.wait_connected()
        typer.echo(f"# {hello.model_dump_json()}", err=True)
        typer.echo(json.dumps(await bridge.call(name, parsed, timeout_s), indent=2))

    _with_platform(config, body, remove_test_providers=False)


@bridge_app.command("events")
def bridge_events(
    device: DeviceOption,
    auto_move: Annotated[
        bool, typer.Option(help="answer teleport_request through the spoofer (Mover)")
    ] = False,
    log: Annotated[bool, typer.Option(help="also mirror SilphMod log lines")] = False,
    config: ConfigOption = None,
) -> None:
    """Print bridge events as JSON lines until Ctrl-C."""

    async def body(platform: CorePlatform) -> None:
        runtime = platform.devices.runtime(device)
        with runtime.bridge.event_stream() as events:
            if auto_move:
                await runtime.connect_bridge()
            hello = await runtime.bridge.wait_connected()
            typer.echo(json.dumps({"hello": hello.model_dump()}))
            if log:
                await runtime.bridge.subscribe(None, True)
            async for event in events:
                record = {"event": event.name, "seq": event.seq, "ts": event.ts, **event.fields}
                typer.echo(json.dumps(record, ensure_ascii=False))

    _with_platform(config, body, remove_test_providers=False)


# --- routes -------------------------------------------------------------------------------


def _route_store(config: Path | None) -> tuple[Settings, RouteStore]:
    settings = _settings(config)
    return settings, RouteStore(settings.routes_dir)


@routes_app.command("list")
def routes_list(config: ConfigOption = None) -> None:
    _, store = _route_store(config)
    for name in store.names():
        path = store.resolve(name)
        typer.echo(f"{name:20} {path.length_m / 1000:6.2f} km  {len(path.points)} points")


@routes_app.command("ring")
def routes_ring(
    name: Annotated[str, typer.Argument()],
    center: Annotated[str, typer.Argument(help="LAT,LON")],
    radius_m: Annotated[float, typer.Option("--radius")] = 250.0,
    sides: Annotated[int, typer.Option()] = 16,
    config: ConfigOption = None,
) -> None:
    """Save a polygon loop around a point."""
    _, store = _route_store(config)
    typer.echo(store.save(name, ring(parse_latlon(center), radius_m, sides)))


@routes_app.command("osrm")
def routes_osrm(
    name: Annotated[str, typer.Argument()],
    waypoints: Annotated[list[str], typer.Argument(help="LAT,LON in walking order (2+)")],
    keep_start: Annotated[bool, typer.Option(help="keep the first waypoint as the start")] = False,
    config: ConfigOption = None,
) -> None:
    """Route a street loop through waypoints with OSRM (foot) and save it."""
    settings, store = _route_store(config)
    points = _run(
        osrm_loop([parse_latlon(w) for w in waypoints], settings.osrm_url, keep_start=keep_start)
    )
    path = store.save(name, points)
    loop_length = store.resolve(name).length_m
    typer.echo(f"{path}: {loop_length / 1000:.2f} km, walked twice {walked_twice_m(points):.0f} m")


@routes_app.command("import")
def routes_import(
    name: Annotated[str, typer.Argument()],
    gpx_file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    config: ConfigOption = None,
) -> None:
    """Copy a GPX file into the routes folder (it is walked as a closed loop)."""
    _, store = _route_store(config)
    typer.echo(store.save(name, load_gpx(gpx_file)))


# --- recipes ---------------------------------------------------------------------------------


@recipes_app.command("list")
def recipes_list(config: ConfigOption = None) -> None:
    from ccdroid.recipes.registry import RecipeRegistry

    registry = RecipeRegistry(_settings(config).recipes_dir)
    for info in registry.list():
        typer.echo(f"{info.name}: {info.title}")
        for spec in info.params:
            default = f" = {spec.default!r}" if spec.default is not None else ""
            required = " (required)" if spec.required else ""
            typer.echo(f"    {spec.name}: {spec.type}{default}{required}  {spec.description}")
    for file_name, error in registry.errors.items():
        typer.echo(f"!! {file_name}: {error}", err=True)
