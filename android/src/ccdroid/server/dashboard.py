"""NiceGUI dashboard, mounted on the FastAPI app with ui.run_with (no second server).

One page with four tabs in a bottom bar (Devices, Launch, Runs, History), built
for a phone first. It calls the Platform directly because it runs in the same
process, and it stays current by polling LiveState's version counters with a
ui.timer, so no browser tab holds its own bus subscription.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI
from nicegui import app as nicegui_app
from nicegui import ui
from nicegui.storage import Storage

from ccdroid.config import Settings
from ccdroid.interfaces import Platform
from ccdroid.models import (
    Device,
    DeviceKind,
    DeviceState,
    Find,
    LatLon,
    ParamSpec,
    ParamType,
    RecipeInfo,
    Run,
    RunState,
    Sighting,
)
from ccdroid.server.app import token_matches
from ccdroid.server.formatting import (
    ago,
    despawn_summary,
    google_maps_url,
    iv_summary,
    sighting_label,
)
from ccdroid.server.live import LiveState
from ccdroid.store import RunStore

logger = logging.getLogger(__name__)

DEVICE_STATE_COLORS = {
    DeviceState.READY: "positive",
    DeviceState.BUSY: "primary",
    DeviceState.NEEDS_SETUP: "warning",
    DeviceState.OFFLINE: "grey-7",
}
RUN_STATE_COLORS = {
    RunState.STARTING: "info",
    RunState.RUNNING: "positive",
    RunState.PAUSED: "warning",
    RunState.FINISHED: "grey-7",
    RunState.STOPPED: "grey-7",
    RunState.FAILED: "negative",
}
DEVICE_KIND_LABELS = {
    DeviceKind.BLUESTACKS_AIR: "BlueStacks Air",
    DeviceKind.ROOTED_PHONE: "Rooted phone",
}
# How often each browser tab checks LiveState for changes.
SYNC_SECONDS = 1.0
HISTORY_RELOAD_SECONDS = 5.0


# --- pure helpers (unit-tested without a browser) -------------------------------


def parse_latlon(text: str) -> LatLon:
    """ "40.7589, -73.9851" -> LatLon; raises ValueError on anything else."""
    parts = [part.strip() for part in text.replace(" ", ",").split(",") if part.strip()]
    if len(parts) != 2:
        raise ValueError("enter a location as lat,lon")
    location = LatLon(lat=float(parts[0]), lon=float(parts[1]))
    if not (-90 <= location.lat <= 90 and -180 <= location.lon <= 180):
        raise ValueError("latitude must be within ±90 and longitude within ±180")
    return location


def parse_targets(text: str) -> list[str]:
    """One target rule per line; blank lines and `#` comments are skipped."""
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def initial_field_value(spec: ParamSpec) -> Any:
    """The value a form field starts with, from the ParamSpec default."""
    default = spec.default
    if spec.type == ParamType.TARGETS:
        return "\n".join(default) if isinstance(default, list) else (default or "")
    if spec.type == ParamType.BOOL:
        return bool(default)
    if spec.type in (ParamType.INT, ParamType.FLOAT):
        return default
    if spec.type == ParamType.CHOICE:
        return default if default is not None else (spec.choices or [None])[0]
    return "" if default is None else str(default)


def collect_params(specs: list[ParamSpec], raw_values: dict[str, Any]) -> dict[str, Any]:
    """Turn raw form values into recipe params. Empty optional fields are left out so the
    core applies its own defaults; a missing required field raises ValueError."""
    params: dict[str, Any] = {}
    for spec in specs:
        raw = raw_values.get(spec.name)
        value: Any
        match spec.type:
            case ParamType.BOOL:
                value = bool(raw)
            case ParamType.INT:
                value = None if raw in (None, "") else int(raw)
            case ParamType.FLOAT:
                value = None if raw in (None, "") else float(raw)
            case ParamType.TARGETS:
                value = parse_targets(str(raw or "")) or None
            case ParamType.LATLON:
                value = str(parse_latlon(str(raw))) if str(raw or "").strip() else None
            case _:
                value = str(raw).strip() if raw is not None else ""
                value = value or None
        if value is None:
            if spec.required:
                raise ValueError(f"{spec.title} is required")
            continue
        params[spec.name] = value
    return params


def ready_device_options(devices: list[Device]) -> dict[str, str]:
    return {
        device.id: f"{device.label} ({device.id})" if device.label else device.id
        for device in devices
        if device.state == DeviceState.READY
    }


def _error_text(error: Exception) -> str:
    return str(error.args[0]) if isinstance(error, KeyError) and error.args else str(error)


ToastType = Literal["positive", "negative", "warning", "info"]


def toast(message: str, *, type: ToastType | None = None) -> None:  # noqa: A002 (NiceGUI's name)
    """A notification at the top, because the bottom of the screen is the tab bar."""
    ui.notify(message, type=type, position="top")


def find_is_held(find: Find, run: Run | None) -> bool:
    """A find counts as held only while its device is still paused in the run, so a
    resume shows at once even if the core does not re-publish the find."""
    if not find.held or run is None:
        return False
    return run.device_states.get(find.device_id) == RunState.PAUSED


# --- mounting ----------------------------------------------------------------------


@dataclass
class DashboardContext:
    platform: Platform
    store: RunStore
    live_state: LiveState
    settings: Settings


def _storage_secret(data_dir: Path) -> str:
    """A secret kept in data_dir, so dashboard logins survive a restart."""
    path = data_dir / "dashboard-secret"
    if path.exists():
        return path.read_text().strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_urlsafe(32)
    path.write_text(secret)
    path.chmod(0o600)
    return secret


def build_root(context: DashboardContext) -> Callable[[], None]:
    """The NiceGUI root page function: a login form when a token is required, else the app."""

    def root() -> None:
        token = context.settings.api_token
        if token and not token_matches(str(nicegui_app.storage.user.get("api_token", "")), token):
            build_login(token)
            return
        DashboardPage(context).build()

    return root


def mount_dashboard(
    app: FastAPI,
    *,
    platform: Platform,
    store: RunStore,
    live_state: LiveState,
    settings: Settings,
) -> None:
    # NiceGUI keeps per-browser storage (the dashboard login) on disk; keep it with our data.
    Storage.path = (settings.data_dir / "nicegui").resolve()
    context = DashboardContext(platform, store, live_state, settings)
    ui.run_with(
        app,
        root=build_root(context),
        title="ccdroid",
        dark=True,
        favicon="✨",
        storage_secret=_storage_secret(settings.data_dir),
        show_welcome_message=False,
    )


def build_login(api_token: str) -> None:
    with ui.card().classes("absolute-center w-80 max-w-full"):
        ui.label("ccdroid").classes("text-h6")
        token_input = (
            ui.input("API token", password=True, password_toggle_button=True)
            .classes("w-full")
            .mark("token-input")
        )

        def sign_in() -> None:
            if token_matches(token_input.value or "", api_token):
                nicegui_app.storage.user["api_token"] = token_input.value
                ui.navigate.reload()
            else:
                toast("Wrong token", type="negative")

        token_input.on("keydown.enter", sign_in)
        ui.button("Sign in", on_click=sign_in).classes("w-full").mark("sign-in")


# --- the page ------------------------------------------------------------------------


class DashboardPage:
    """Everything one browser tab shows. Built once per page load."""

    def __init__(self, context: DashboardContext) -> None:
        self.context = context
        self.platform = context.platform
        self.state = context.live_state
        self.store = context.store
        self.seen_devices_version = -1
        self.seen_runs_version = -1
        self.seen_finds_version = -1
        self.seen_log_sequence = 0
        self.selected_recipe: RecipeInfo | None = None
        self.param_inputs: dict[str, Any] = {}
        self.dialog_device_id = ""
        self.history_finds: list[Find] = []
        self.history_sightings: list[Sighting] = []
        self.seen_history_version = (-1, -1)
        self.history_loaded_at = 0.0

    def build(self) -> None:
        # Bottom padding keeps the last card clear of the fixed tab bar; log lines wrap on phones.
        ui.add_css(
            ".q-tab-panel { padding: 12px 8px 96px 8px; }"
            ".nicegui-log .q-scrollarea__content { white-space: pre-wrap; word-break: break-word; }"
        )
        with ui.header().classes("items-center px-3 py-2 gap-2 bg-grey-10"):
            ui.icon("auto_awesome", color="amber").classes("text-xl")
            ui.label("ccdroid").classes("text-lg font-bold")
            ui.space()
            self.summary_label = ui.label().classes("text-xs text-grey-5")
            if self.context.settings.api_token:
                ui.button(icon="logout", on_click=self.sign_out).props("flat dense round")

        self.build_dialogs()

        with ui.footer().classes("p-0 bg-grey-10"):
            with (
                ui.tabs(on_change=self.on_tab_change)
                .classes("w-full")
                .props("dense active-color=amber") as tabs
            ):
                ui.tab("devices", label="Devices", icon="devices")
                ui.tab("launch", label="Launch", icon="rocket_launch")
                ui.tab("runs", label="Runs", icon="play_circle")
                ui.tab("history", label="History", icon="history")
        self.tabs = tabs

        with ui.tab_panels(tabs, value="devices").classes(
            "w-full max-w-3xl mx-auto bg-transparent"
        ):
            with ui.tab_panel("devices"):
                self.build_devices_tab()
            with ui.tab_panel("launch"):
                self.build_launch_tab()
            with ui.tab_panel("runs"):
                self.runs_section()
            with ui.tab_panel("history"):
                self.build_history_tab()

        self.sync_now()
        ui.timer(SYNC_SECONDS, self.sync)

    # --- shared plumbing ---------------------------------------------------------

    async def act(self, description: str, action: Awaitable[Any]) -> bool:
        """Run a Platform call and report failure as a toast instead of an error page."""
        try:
            await action
        except (KeyError, ValueError) as error:
            toast(f"{description} failed: {_error_text(error)}", type="negative")
            return False
        except Exception as error:
            logger.exception("%s failed", description)
            toast(f"{description} failed: {error}", type="negative")
            return False
        # Yield once so LiveState applies the events the call just published, then show them
        # now instead of on the next timer tick.
        await asyncio.sleep(0)
        self.sync_now()
        return True

    def sign_out(self) -> None:
        nicegui_app.storage.user.pop("api_token", None)
        ui.navigate.reload()

    async def on_tab_change(self) -> None:
        if self.tabs.value == "history":
            await self.load_history()

    def sync_now(self) -> None:
        """Rebuild whatever changed in LiveState since the last look."""
        state = self.state
        if state.devices_version != self.seen_devices_version:
            self.seen_devices_version = state.devices_version
            self.devices_section.refresh()
            self.update_device_options()
        if (state.runs_version, state.finds_version) != (
            self.seen_runs_version,
            self.seen_finds_version,
        ):
            self.seen_runs_version = state.runs_version
            self.seen_finds_version = state.finds_version
            self.runs_section.refresh()
        for entry in state.logs_after(self.seen_log_sequence):
            self.push_log(entry.line.level, entry.line.message, entry.line.device_id)
            self.seen_log_sequence = entry.sequence
        active = len(state.active_runs())
        self.summary_label.set_text(
            f"{len(state.devices)} devices · {active} active run{'s' if active != 1 else ''}"
        )

    async def sync(self) -> None:
        self.sync_now()
        # History comes from SQLite, so reload it only while it is shown, and at most every
        # HISTORY_RELOAD_SECONDS even when sightings arrive every second.
        history_version = (self.state.finds_version, self.state.sightings_version)
        if (
            self.tabs.value == "history"
            and history_version != self.seen_history_version
            and time.monotonic() - self.history_loaded_at >= HISTORY_RELOAD_SECONDS
        ):
            await self.load_history()

    # --- dialogs ---------------------------------------------------------------------

    def build_dialogs(self) -> None:
        # Built once outside the refreshable sections, so a live refresh cannot close them.
        with ui.dialog() as self.add_dialog, ui.card().classes("w-96 max-w-full"):
            ui.label("Add device").classes("text-h6")
            self.add_id = ui.input("ID", placeholder="bs2").classes("w-full").mark("add-id")
            self.add_serial = (
                ui.input("adb serial", placeholder="127.0.0.1:5565 or phone-ip:5555")
                .classes("w-full")
                .mark("add-serial")
            )
            self.add_kind = ui.select(
                {kind.value: label for kind, label in DEVICE_KIND_LABELS.items()},
                label="Kind",
                value=DeviceKind.BLUESTACKS_AIR.value,
            ).classes("w-full")
            self.add_label = ui.input("Label (optional)").classes("w-full").mark("add-label")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=self.add_dialog.close).props("flat")
                self.add_button = ui.button("Add", on_click=self.add_device).mark("add-submit")

        with ui.dialog() as self.teleport_dialog, ui.card().classes("w-96 max-w-full"):
            self.teleport_title = ui.label().classes("text-h6")
            self.teleport_input = (
                ui.input("Location", placeholder="40.758896,-73.985130")
                .classes("w-full")
                .mark("teleport-input")
            )
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=self.teleport_dialog.close).props("flat")
                ui.button("Teleport", on_click=self.teleport).mark("teleport-submit")

        with ui.dialog() as self.remove_dialog, ui.card().classes("w-80 max-w-full"):
            self.remove_title = ui.label().classes("text-subtitle1")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=self.remove_dialog.close).props("flat")
                ui.button("Remove", color="negative", on_click=self.remove_device).mark(
                    "remove-submit"
                )

    # --- devices tab -------------------------------------------------------------------

    def build_devices_tab(self) -> None:
        with ui.row().classes("w-full items-center"):
            ui.label("Devices").classes("text-h6")
            ui.space()
            ui.button("Add device", icon="add", on_click=self.add_dialog.open).props("dense")
        self.devices_section()

    @ui.refreshable_method
    def devices_section(self) -> None:
        devices = self.state.sorted_devices()
        if not devices:
            ui.label("No devices yet. Add a BlueStacks instance or a rooted phone.").classes(
                "text-grey-5"
            )
        with ui.column().classes("w-full gap-3"):
            for device in devices:
                self.device_card(device)

    def device_card(self, device: Device) -> None:
        with ui.card().classes("w-full gap-1").mark(f"device-{device.id}"):
            with ui.row().classes("w-full items-center no-wrap"):
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label(device.label or device.id).classes("text-subtitle1 font-bold")
                    ui.label(f"{device.id} · {device.serial}").classes(
                        "text-xs text-grey-5 ellipsis"
                    )
                ui.space()
                ui.chip(
                    device.state.value.replace("_", " "), color=DEVICE_STATE_COLORS[device.state]
                ).props("dense square")
            facts = [DEVICE_KIND_LABELS.get(device.kind, device.kind.value)]
            if device.android_version:
                facts.append(f"Android {device.android_version}")
            if device.game_version:
                facts.append(f"Game {device.game_version}")
            if device.bridge_version:
                facts.append(f"Bridge {device.bridge_version}")
            ui.label(" · ".join(facts)).classes("text-sm text-grey-4")
            if device.account:
                ui.label(f"Account: {device.account}").classes("text-sm text-grey-4")
            if device.location:
                with ui.row().classes("items-center gap-1"):
                    ui.icon("place", size="xs").classes("text-grey-5")
                    ui.link(
                        str(device.location), google_maps_url(device.location), new_tab=True
                    ).classes("text-sm")
            if device.run_id:
                ui.label(f"Run {device.run_id}").classes("text-sm text-primary")
            if device.checks:
                passed = sum(check.ok for check in device.checks)
                with (
                    ui.expansion(
                        f"Setup checks {passed}/{len(device.checks)}",
                        icon="checklist",
                        value=passed < len(device.checks),
                    )
                    .classes("w-full")
                    .props("dense")
                ):
                    for check in device.checks:
                        self.check_row(
                            device, check.id, check.title, check.ok, check.detail, check.fixable
                        )
            with ui.row().classes("w-full justify-end gap-0"):
                ui.button(
                    "Refresh", icon="refresh", on_click=partial(self.refresh_device, device.id)
                ).props("flat dense")
                ui.button(
                    "Teleport", icon="near_me", on_click=partial(self.open_teleport, device.id)
                ).props("flat dense")
                ui.button(
                    "Remove",
                    icon="delete",
                    color="negative",
                    on_click=partial(self.open_remove, device.id),
                ).props("flat dense")

    def check_row(
        self, device: Device, check_id: str, title: str, ok: bool, detail: str, fixable: bool
    ) -> None:
        with ui.row().classes("w-full items-center no-wrap gap-2"):
            ui.icon("check_circle" if ok else "error", color="positive" if ok else "warning")
            with ui.column().classes("gap-0 min-w-0"):
                ui.label(title).classes("text-sm")
                if detail:
                    ui.label(detail).classes("text-xs text-grey-5")
            ui.space()
            if fixable and not ok:
                ui.button("Fix", on_click=partial(self.fix_check, device.id, check_id)).props(
                    "dense outline size=sm"
                ).mark(f"fix-{device.id}-{check_id}")

    async def add_device(self) -> None:
        device_id = (self.add_id.value or "").strip()
        serial = (self.add_serial.value or "").strip()
        if not device_id or not serial:
            toast("ID and adb serial are required", type="warning")
            return
        self.add_button.props("loading")
        try:
            added = await self.act(
                f"Adding {device_id}",
                self.platform.devices.add(
                    device_id,
                    serial,
                    DeviceKind(self.add_kind.value),
                    (self.add_label.value or "").strip(),
                ),
            )
        finally:
            self.add_button.props(remove="loading")
        if added:
            self.add_dialog.close()
            self.add_id.value = self.add_serial.value = self.add_label.value = ""
            toast(f"Added {device_id}", type="positive")
            await self.state.reload_devices()

    async def refresh_device(self, device_id: str) -> None:
        if await self.act(f"Refreshing {device_id}", self.platform.devices.refresh(device_id)):
            await self.state.reload_devices()
            toast(f"Refreshed {device_id}")

    async def fix_check(self, device_id: str, check_id: str) -> None:
        if await self.act(f"Fixing {check_id}", self.platform.devices.fix(device_id, check_id)):
            await self.state.reload_devices()
            toast(f"Fixed {check_id} on {device_id}", type="positive")

    def open_teleport(self, device_id: str) -> None:
        self.dialog_device_id = device_id
        device = self.state.devices.get(device_id)
        self.teleport_title.set_text(f"Teleport {device_id}")
        self.teleport_input.value = str(device.location) if device and device.location else ""
        self.teleport_dialog.open()

    async def teleport(self) -> None:
        try:
            location = parse_latlon(self.teleport_input.value or "")
        except ValueError as error:
            toast(str(error), type="warning")
            return
        device_id = self.dialog_device_id
        if await self.act(
            f"Teleporting {device_id}", self.platform.devices.teleport(device_id, location)
        ):
            self.teleport_dialog.close()
            toast(f"{device_id} → {location}", type="positive")

    def open_remove(self, device_id: str) -> None:
        self.dialog_device_id = device_id
        self.remove_title.set_text(f"Remove {device_id}?")
        self.remove_dialog.open()

    async def remove_device(self) -> None:
        device_id = self.dialog_device_id
        if await self.act(f"Removing {device_id}", self.platform.devices.remove(device_id)):
            self.remove_dialog.close()
            await self.state.reload_devices()
            toast(f"Removed {device_id}")

    # --- launch tab ----------------------------------------------------------------------

    def build_launch_tab(self) -> None:
        with ui.row().classes("w-full items-center"):
            ui.label("Launch a recipe").classes("text-h6")
            ui.space()
            ui.button(icon="sync", on_click=self.reload_recipes).props("flat dense round").tooltip(
                "Reload recipes"
            )
        recipes = self.platform.recipes.list()
        self.recipe_select = (
            ui.select(
                {recipe.name: recipe.title for recipe in recipes},
                label="Recipe",
                on_change=self.on_recipe_change,
            )
            .classes("w-full")
            .mark("recipe-select")
        )
        self.launch_form()
        self.device_select = (
            ui.select({}, label="Devices (ready only)", multiple=True)
            .classes("w-full")
            .props("use-chips")
            .mark("device-select")
        )
        self.device_hint = ui.label().classes("text-xs text-grey-5")
        self.start_button = (
            ui.button("Start", icon="play_arrow", on_click=self.start_run)
            .classes("w-full mt-2")
            .mark("start-run")
        )
        if recipes:
            self.recipe_select.value = recipes[0].name

    def on_recipe_change(self) -> None:
        name = self.recipe_select.value
        try:
            self.selected_recipe = self.platform.recipes.get(name) if name else None
        except KeyError:
            self.selected_recipe = None
        self.launch_form.refresh()
        self.update_device_options()

    async def reload_recipes(self) -> None:
        try:
            self.platform.recipes.reload()
        except Exception as error:
            toast(f"Reload failed: {error}", type="negative")
            return
        recipes = self.platform.recipes.list()
        current = self.recipe_select.value
        self.recipe_select.set_options(
            {recipe.name: recipe.title for recipe in recipes},
            value=current if any(recipe.name == current for recipe in recipes) else None,
        )
        self.on_recipe_change()
        toast(f"{len(recipes)} recipes")

    @ui.refreshable_method
    def launch_form(self) -> None:
        self.param_inputs = {}
        recipe = self.selected_recipe
        if recipe is None:
            ui.label("Pick a recipe.").classes("text-grey-5")
            return
        if recipe.description:
            ui.label(recipe.description).classes("text-sm text-grey-4")
        for spec in recipe.params:
            self.param_inputs[spec.name] = self.param_field(spec)

    def param_field(self, spec: ParamSpec) -> Any:
        title = f"{spec.title} *" if spec.required else spec.title
        value = initial_field_value(spec)
        field: Any
        match spec.type:
            case ParamType.BOOL:
                field = ui.switch(title, value=value)
            case ParamType.INT:
                field = ui.number(title, value=value, precision=0, step=1)
            case ParamType.FLOAT:
                field = ui.number(title, value=value)
            case ParamType.CHOICE:
                field = ui.select(spec.choices or [], label=title, value=value)
            case ParamType.TARGETS:
                field = ui.textarea(title, value=value, placeholder="shiny Latias\nhundo").props(
                    "autogrow"
                )
            case ParamType.LATLON:
                field = ui.input(title, value=value, placeholder="40.758896,-73.985130")
            case ParamType.ROUTE:
                # new_value_mode lets the user type a route name that is not saved yet.
                routes = self.platform.routes()
                field = ui.select(
                    routes,
                    label=title,
                    value=value if value in routes else None,
                    with_input=True,
                    new_value_mode="add-unique",
                )
            case _:
                field = ui.input(title, value=value)
        field.classes("w-full").mark(f"param-{spec.name}")
        if spec.description:
            ui.label(spec.description).classes("text-xs text-grey-5 -mt-2")
        return field

    def update_device_options(self) -> None:
        if not hasattr(self, "device_select"):
            return
        options = ready_device_options(self.state.sorted_devices())
        chosen = [device_id for device_id in self.device_select.value or [] if device_id in options]
        self.device_select.set_options(options, value=chosen)
        recipe = self.selected_recipe
        limit = recipe.max_devices if recipe else None
        hint = f"At most {limit} device(s)." if limit else "One session per device."
        if not options:
            hint = "No device is ready. Check the Devices tab."
        self.device_hint.set_text(hint)

    async def start_run(self) -> None:
        recipe = self.selected_recipe
        if recipe is None:
            toast("Pick a recipe", type="warning")
            return
        device_ids = list(self.device_select.value or [])
        if not device_ids:
            toast("Pick at least one ready device", type="warning")
            return
        if recipe.max_devices is not None and len(device_ids) > recipe.max_devices:
            toast(f"{recipe.title} runs on at most {recipe.max_devices} device(s)", type="warning")
            return
        try:
            params = collect_params(
                recipe.params,
                {name: field.value for name, field in self.param_inputs.items()},
            )
        except ValueError as error:
            toast(str(error), type="warning")
            return
        self.start_button.props("loading")
        try:
            started = await self.act(
                f"Starting {recipe.title}",
                self.platform.runs.start(recipe.name, device_ids, params),
            )
        finally:
            self.start_button.props(remove="loading")
        if started:
            toast(f"Started {recipe.title}", type="positive")
            self.tabs.set_value("runs")

    # --- runs tab --------------------------------------------------------------------------

    @ui.refreshable_method
    def runs_section(self) -> None:
        active = self.state.active_runs()
        ended = self.state.ended_runs()
        ui.label("Active runs").classes("text-h6")
        if not active:
            ui.label("Nothing running. Start one from Launch.").classes("text-grey-5")
        with ui.column().classes("w-full gap-3"):
            for run in active:
                self.run_card(run, active=True)
        if ended:
            with ui.expansion(f"Ended runs ({len(ended)})", icon="history").classes("w-full mt-4"):
                with ui.column().classes("w-full gap-3"):
                    for run in ended:
                        self.run_card(run, active=False)

    def recipe_title(self, name: str) -> str:
        try:
            return self.platform.recipes.get(name).title
        except KeyError:
            return name

    def run_card(self, run: Run, *, active: bool) -> None:
        with ui.card().classes("w-full gap-1").mark(f"run-{run.id}"):
            with ui.row().classes("w-full items-center no-wrap"):
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label(self.recipe_title(run.recipe)).classes("text-subtitle1 font-bold")
                    ui.label(f"{run.id} · started {ago(run.started_at)}").classes(
                        "text-xs text-grey-5"
                    )
                ui.space()
                ui.chip(run.state.value, color=RUN_STATE_COLORS[run.state]).props("dense square")
            if run.error:
                ui.label(run.error).classes("text-sm text-negative")
            for device_id in run.device_ids:
                self.run_device_row(run, device_id, active=active)
            finds = self.state.finds_for(run.id)
            if finds:
                ui.separator()
                ui.label(f"Finds ({len(finds)})").classes("text-sm font-bold")
                for find in finds[:5]:
                    self.find_row(find)
            if active:
                with ui.row().classes("w-full justify-end gap-1"):
                    if any(state == RunState.PAUSED for state in run.device_states.values()):
                        ui.button(
                            "Resume all",
                            icon="play_arrow",
                            on_click=partial(self.resume, run.id, None),
                        ).props("dense").mark(f"resume-{run.id}")
                    ui.button(
                        "Stop", icon="stop", color="negative", on_click=partial(self.stop, run.id)
                    ).props("dense outline").mark(f"stop-{run.id}")

    def run_device_row(self, run: Run, device_id: str, *, active: bool) -> None:
        device_state = run.device_states.get(device_id, run.state)
        counters = run.counters.get(device_id, {})
        with ui.row().classes("w-full items-center no-wrap gap-2"):
            with ui.column().classes("gap-0 min-w-0"):
                step = run.current_step.get(device_id, "")
                ui.label(f"{device_id}" + (f" · {step}" if step else "")).classes(
                    "text-sm ellipsis"
                )
                if counters:
                    ui.label(
                        " · ".join(f"{name} {count}" for name, count in counters.items())
                    ).classes("text-xs text-grey-5")
            ui.space()
            ui.chip(device_state.value, color=RUN_STATE_COLORS[device_state]).props("dense square")
            if active and device_state == RunState.PAUSED:
                ui.button("Resume", on_click=partial(self.resume, run.id, device_id)).props(
                    "dense size=sm"
                ).mark(f"resume-{run.id}-{device_id}")

    def find_row(self, find: Find) -> None:
        sighting = find.sighting
        with ui.row().classes("w-full items-center no-wrap gap-2"):
            ui.icon(
                "auto_awesome" if sighting.shiny else "catching_pokemon",
                color="amber" if sighting.shiny else "grey-5",
            )
            with ui.column().classes("gap-0 min-w-0"):
                held = " · held" if find_is_held(find, self.state.runs.get(find.run_id)) else ""
                ui.label(f"{sighting_label(sighting)} · {sighting.iv}%{held}").classes(
                    "text-sm font-bold"
                )
                details = [find.device_id, find.rule, ago(sighting.seen_at)]
                if despawn := despawn_summary(sighting.despawn_at):
                    details.append(despawn)
                ui.label(" · ".join(details)).classes("text-xs text-grey-5")
            ui.space()
            ui.link("Open in Maps", google_maps_url(sighting.location), new_tab=True).classes(
                "text-xs whitespace-nowrap"
            )

    async def stop(self, run_id: str) -> None:
        if await self.act(f"Stopping {run_id}", self.platform.runs.stop(run_id)):
            toast(f"Stopped {run_id}")

    async def resume(self, run_id: str, device_id: str | None) -> None:
        if await self.act(f"Resuming {run_id}", self.platform.runs.resume(run_id, device_id)):
            toast(f"Resumed {device_id or run_id}", type="positive")

    # --- history tab ---------------------------------------------------------------------

    def build_history_tab(self) -> None:
        with ui.row().classes("w-full items-center"):
            ui.label("Recent finds").classes("text-h6")
            ui.space()
            ui.button(icon="refresh", on_click=self.load_history).props("flat dense round")
        self.history_section()
        ui.label("Log").classes("text-h6 mt-4")
        self.log_view = ui.log(max_lines=300).classes("w-full h-72 text-xs").mark("log")

    @ui.refreshable_method
    def history_section(self) -> None:
        if not self.history_finds:
            ui.label("No finds yet.").classes("text-grey-5")
        with ui.column().classes("w-full gap-2"):
            for find in self.history_finds:
                with ui.card().classes("w-full p-2"):
                    self.find_row(find)
        ui.label("Recent sightings").classes("text-h6 mt-4")
        if not self.history_sightings:
            ui.label("No sightings yet.").classes("text-grey-5")
        with ui.column().classes("w-full gap-0"):
            for sighting in self.history_sightings:
                with ui.row().classes("w-full items-center no-wrap gap-2 py-1"):
                    ui.icon(
                        "auto_awesome" if sighting.shiny else "circle",
                        size="xs",
                        color="amber" if sighting.shiny else "grey-7",
                    )
                    ui.label(f"{sighting_label(sighting)} · {iv_summary(sighting)}").classes(
                        "text-sm ellipsis"
                    )
                    ui.space()
                    ui.label(f"{sighting.device_id} · {ago(sighting.seen_at)}").classes(
                        "text-xs text-grey-5 whitespace-nowrap"
                    )

    async def load_history(self) -> None:
        self.seen_history_version = (self.state.finds_version, self.state.sightings_version)
        self.history_loaded_at = time.monotonic()
        try:
            self.history_finds = await self.store.finds(30)
            self.history_sightings = await self.store.sightings(40)
        except Exception as error:  # the store is closed during shutdown, for example
            logger.warning("could not load history: %s", error)
            return
        self.history_section.refresh()
        if self.seen_log_sequence == 0 and not self.state.logs:
            # Nothing live yet (fresh start): show what the store kept from before.
            for stored in await self.store.log_lines(100):
                self.push_log(stored.line.level, stored.line.message, stored.line.device_id)

    def push_log(self, level: str, message: str, device_id: str | None) -> None:
        prefix = f"[{device_id}] " if device_id else ""
        color = {"error": "text-negative", "warning": "text-warning", "debug": "text-grey-6"}
        self.log_view.push(f"{level[:4].upper():4} {prefix}{message}", classes=color.get(level))
