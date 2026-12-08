"""Shared data contract between the automation core and the server/dashboard.

The core (devices, bridge, location, toolbox, recipes, runner) produces these
models; the server, store, alerts and dashboard only consume them. Changing a
field here is a contract change for both sides.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class LatLon(BaseModel):
    lat: float
    lon: float

    def __str__(self) -> str:
        return f"{self.lat:.6f},{self.lon:.6f}"


# --- Devices -----------------------------------------------------------------


class DeviceKind(StrEnum):
    """Only setup differs by kind; after setup every device is driven the same way."""

    BLUESTACKS_AIR = "bluestacks_air"
    ROOTED_PHONE = "rooted_phone"


class DeviceState(StrEnum):
    OFFLINE = "offline"  # adb cannot reach it
    NEEDS_SETUP = "needs_setup"  # reachable, but a setup check failed
    READY = "ready"  # setup checks pass, nothing running
    BUSY = "busy"  # a run owns it


class SetupCheck(BaseModel):
    """One setup requirement, e.g. "root", "game 0.439.0", "bridge app installed"."""

    id: str
    title: str
    ok: bool
    detail: str = ""
    fixable: bool = False  # the setup adapter can fix it automatically


class Device(BaseModel):
    """A device the user added. `serial` is the adb address, e.g. "127.0.0.1:5565"."""

    id: str  # stable short name chosen by the user, e.g. "bs2"
    serial: str
    kind: DeviceKind
    label: str = ""
    state: DeviceState = DeviceState.OFFLINE
    checks: list[SetupCheck] = Field(default_factory=list)
    android_version: str | None = None
    game_version: str | None = None
    bridge_version: str | None = None
    account: str | None = None
    location: LatLon | None = None
    run_id: str | None = None


# --- Game events (from the SilphMod bridge, normalised) ----------------------


class Sighting(BaseModel):
    """A Wild Scanner hit. Mirrors the bridge `sighting` event."""

    device_id: str
    encounter_id: str
    species_id: int
    name: str
    form: int | None = None
    atk: int
    defense: int = Field(alias="def")
    sta: int
    iv: int  # whole percent
    level: int | None = None
    shiny: bool = False
    hundo: bool = False
    nundo: bool = False
    legendary: bool = False
    xxl: bool = False
    xxs: bool = False
    location: LatLon
    despawn_at: datetime | None = None
    seen_at: datetime = Field(default_factory=utc_now)
    # False for a bridge `scan` event (enh.scanner.reportAll: every checked Pokémon), True for
    # a `sighting` that passed the Wild Scanner's own filters.
    matched_filter: bool = True

    model_config = {"populate_by_name": True}

    @property
    def traits(self) -> list[str]:
        flags = ("shiny", "hundo", "nundo", "legendary", "xxl", "xxs")
        return [flag for flag in flags if getattr(self, flag)]


class CatchResult(BaseModel):
    device_id: str
    encounter_id: str
    outcome: Literal["caught", "fled", "escaped", "failed"]
    species_id: int | None = None
    name: str | None = None
    shiny: bool | None = None
    at: datetime = Field(default_factory=utc_now)


# --- Recipes -----------------------------------------------------------------


class ParamType(StrEnum):
    STRING = "string"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    CHOICE = "choice"
    LATLON = "latlon"  # "lat,lon"
    ROUTE = "route"  # name of a saved route (GPX or generated loop)
    TARGETS = "targets"  # list of target rules, see ccdroid.rules


class ParamSpec(BaseModel):
    """A recipe parameter; the dashboard renders one form field per ParamSpec."""

    name: str
    type: ParamType
    title: str
    description: str = ""
    required: bool = False
    default: Any = None
    choices: list[str] | None = None


class RecipeInfo(BaseModel):
    """What the registry exposes about a recipe (the steps stay inside the core)."""

    name: str
    title: str
    description: str = ""
    params: list[ParamSpec] = Field(default_factory=list)
    max_devices: int | None = None  # None = any number, run once per device


# --- Runs --------------------------------------------------------------------


class RunState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"  # e.g. held on a find, waiting for the user
    FINISHED = "finished"
    STOPPED = "stopped"  # user stopped it
    FAILED = "failed"


class Run(BaseModel):
    """One launch of a recipe; it drives one session per device."""

    id: str
    recipe: str
    device_ids: list[str]
    params: dict[str, Any]
    state: RunState = RunState.STARTING
    device_states: dict[str, RunState] = Field(default_factory=dict)
    current_step: dict[str, str] = Field(default_factory=dict)  # device_id -> step label
    counters: dict[str, dict[str, int]] = Field(default_factory=dict)  # device_id -> name -> n
    error: str | None = None
    started_at: datetime = Field(default_factory=utc_now)
    ended_at: datetime | None = None


class Find(BaseModel):
    """A sighting that matched a run's target rules: what alerts and the dashboard show."""

    id: str
    run_id: str
    device_id: str
    rule: str  # the target rule that matched, e.g. "shiny Latias"
    sighting: Sighting
    held: bool = False  # the device stopped moving and waits for the user


# --- Event bus messages -------------------------------------------------------


class EventKind(StrEnum):
    DEVICE = "device"  # payload: Device
    RUN = "run"  # payload: Run (any state, step or counter change)
    LOG = "log"  # payload: LogLine
    SIGHTING = "sighting"  # payload: Sighting (every scanner hit, matched or not)
    FIND = "find"  # payload: Find (a hit that matched a run's rules)
    CATCH = "catch"  # payload: CatchResult


class LogLine(BaseModel):
    level: Literal["debug", "info", "warning", "error"] = "info"
    message: str
    device_id: str | None = None
    run_id: str | None = None


class PlatformEvent(BaseModel):
    """Everything the core announces goes through the EventBus as one of these."""

    kind: EventKind
    payload: Device | Run | LogLine | Sighting | Find | CatchResult
    at: datetime = Field(default_factory=utc_now)
