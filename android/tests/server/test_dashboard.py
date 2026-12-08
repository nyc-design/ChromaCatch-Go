from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nicegui import ui
from nicegui.testing.general import nicegui_reset_globals
from nicegui.testing.user_simulation import user_simulation

from ccdroid.config import Settings
from ccdroid.models import DeviceState, Find, LatLon, ParamSpec, ParamType, RunState
from ccdroid.server.app import create_app
from ccdroid.server.dashboard import (
    DashboardContext,
    build_root,
    collect_params,
    find_is_held,
    initial_field_value,
    parse_latlon,
    parse_targets,
    ready_device_options,
)
from ccdroid.server.live import LiveState
from ccdroid.store import RunStore
from tests.fakes import FakePlatform

# --- pure helpers --------------------------------------------------------------------


def test_parse_latlon():
    assert parse_latlon("40.7589, -73.9851") == LatLon(lat=40.7589, lon=-73.9851)
    assert parse_latlon("40.7589 -73.9851") == LatLon(lat=40.7589, lon=-73.9851)
    for bad in ("", "40.7", "a,b", "91,0", "0,181"):
        with pytest.raises(ValueError):
            parse_latlon(bad)


def test_parse_targets_skips_blanks_and_comments():
    assert parse_targets("shiny Latias\n\n  # comment\n hundo \n") == ["shiny Latias", "hundo"]


def test_initial_field_values():
    targets = ParamSpec(name="t", type=ParamType.TARGETS, title="T", default=["a", "b"])
    assert initial_field_value(targets) == "a\nb"
    choice = ParamSpec(name="c", type=ParamType.CHOICE, title="C", choices=["x", "y"])
    assert initial_field_value(choice) == "x"
    assert initial_field_value(ParamSpec(name="s", type=ParamType.STRING, title="S")) == ""
    assert initial_field_value(ParamSpec(name="b", type=ParamType.BOOL, title="B")) is False


def test_collect_params_converts_types_and_drops_empty_optionals():
    specs = [
        ParamSpec(name="route", type=ParamType.ROUTE, title="Route", required=True),
        ParamSpec(name="targets", type=ParamType.TARGETS, title="Targets", required=True),
        ParamSpec(name="radius", type=ParamType.INT, title="Radius"),
        ParamSpec(name="speed", type=ParamType.FLOAT, title="Speed"),
        ParamSpec(name="hold", type=ParamType.BOOL, title="Hold"),
        ParamSpec(name="center", type=ParamType.LATLON, title="Center"),
        ParamSpec(name="note", type=ParamType.STRING, title="Note"),
    ]
    params = collect_params(
        specs,
        {
            "route": " loop1 ",
            "targets": "shiny Latias\nhundo",
            "radius": 500.0,
            "speed": "9.5",
            "hold": True,
            "center": "40.1, -73.2",
            "note": "",
        },
    )
    assert params == {
        "route": "loop1",
        "targets": ["shiny Latias", "hundo"],
        "radius": 500,
        "speed": 9.5,
        "hold": True,
        "center": "40.100000,-73.200000",
    }


def test_collect_params_requires_required_fields():
    specs = [ParamSpec(name="targets", type=ParamType.TARGETS, title="Targets", required=True)]
    with pytest.raises(ValueError, match="Targets is required"):
        collect_params(specs, {"targets": "\n# only a comment\n"})


async def test_ready_device_options_and_held_finds():
    platform = FakePlatform()
    devices = await platform.devices.list()
    assert ready_device_options(devices) == {"bs1": "BlueStacks 1 (bs1)"}

    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["x"]})
    find = platform.emit_sighting("bs1", run_id=run.id, rule="x")
    assert isinstance(find, Find)
    assert find_is_held(find, platform.runs.get(run.id))
    resumed = await platform.runs.resume(run.id)
    assert resumed.device_states["bs1"] == RunState.RUNNING
    # The stale copy still says held, but the run says the device moved on.
    assert not find_is_held(find, resumed)
    assert not find_is_held(find, None)


# --- mounted on the FastAPI app ------------------------------------------------------


@pytest.fixture
async def dashboard_context(tmp_path: Path):
    platform = FakePlatform()
    store = RunStore(tmp_path / "ccdroid.sqlite")
    await store.open()
    live_state = LiveState(platform)
    await live_state.load()
    async with platform.bus.subscribe() as events:
        consumer = asyncio.create_task(live_state.consume(events))
        yield DashboardContext(platform, store, live_state, Settings(data_dir=tmp_path))
        consumer.cancel()
    await store.close()


async def test_user_fixes_a_check_and_launches_a_run(dashboard_context: DashboardContext):
    platform = dashboard_context.platform
    async with user_simulation(root=build_root(dashboard_context)) as user:
        await user.open("/")
        await user.should_see("BlueStacks 1")
        await user.should_see("Bridge app installed")

        user.find(marker="fix-pixel-bridge").click()
        await user.should_see("Fixed bridge on pixel")
        pixel = next(device for device in await platform.devices.list() if device.id == "pixel")
        assert pixel.state == DeviceState.READY

        user.find("Launch").click()
        await user.should_see("Walk a saved route and hold on any target find.")
        route_select = user.find(marker="param-route").elements.pop()
        assert isinstance(route_select, ui.select)
        assert "midtown-loop" in route_select.options
        route_select.value = "midtown-loop"
        device_select = user.find(marker="device-select").elements.pop()
        assert isinstance(device_select, ui.select)
        assert set(device_select.options) == {"bs1", "pixel"}
        device_select.value = ["bs1"]
        user.find(marker="start-run").click()
        await user.should_see("Started Patrol a route")

        [run] = platform.runs.list()
        assert run.device_ids == ["bs1"]
        assert run.params == {
            "route": "midtown-loop",
            "targets": ["shiny Latias"],
            "speed_kmh": 9.0,
            "hold_on_find": True,
            "mode": "walk",
        }
        await user.should_see(marker=f"run-{run.id}")


async def test_user_resumes_a_held_device(dashboard_context: DashboardContext):
    platform = dashboard_context.platform
    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["x"]})
    assert isinstance(platform, FakePlatform)
    platform.emit_sighting("bs1", run_id=run.id, rule="shiny Latias")
    async with user_simulation(root=build_root(dashboard_context)) as user:
        await user.open("/")
        user.find("Runs").click()
        await user.should_see("Shiny Latias · 98% · held")
        user.find(marker=f"resume-{run.id}-bs1").click()
        await user.should_see("Resumed bs1")
        assert platform.runs.get(run.id).state == RunState.RUNNING


async def test_history_tab_loads_from_the_store(dashboard_context: DashboardContext):
    platform = dashboard_context.platform
    assert isinstance(platform, FakePlatform)
    async with dashboard_context.platform.bus.subscribe() as events:
        platform.emit_sighting("bs1", name="Pidgey", species_id=16, shiny=False)
        await dashboard_context.store.record(await anext(events))
    async with user_simulation(root=build_root(dashboard_context)) as user:
        await user.open("/")
        user.find("History").click()
        await user.should_see("Pidgey · IV 98% (15/15/14) L30")


async def test_login_with_the_api_token(dashboard_context: DashboardContext):
    dashboard_context.settings.api_token = "s3cret"
    async with user_simulation(root=build_root(dashboard_context)) as user:
        await user.open("/")
        await user.should_not_see("BlueStacks 1")
        user.find(marker="token-input").type("wrong")
        user.find(marker="sign-in").click()
        await user.should_see("Wrong token")
        user.find(marker="token-input").clear().type("s3cret")
        user.find(marker="sign-in").click()
        await user.open("/")  # the simulated browser does not run ui.navigate.reload
        await user.should_see("BlueStacks 1")


def test_create_app_mounts_the_dashboard(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data")
    # ui.run_with mutates NiceGUI's process-wide app; reset it around this test.
    with nicegui_reset_globals(), TestClient(create_app(FakePlatform(), settings)) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "ccdroid" in response.text
        assert "BlueStacks 1" in response.text
        assert client.get("/api/health").status_code == 200
        assert (settings.data_dir / "dashboard-secret").exists()


def test_dashboard_shows_login_when_a_token_is_set(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data", api_token="s3cret")
    with nicegui_reset_globals(), TestClient(create_app(FakePlatform(), settings)) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "API token" in response.text
        assert "BlueStacks 1" not in response.text
