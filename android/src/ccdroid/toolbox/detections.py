"""Built-in watch detections: `async fn(ctx, params, event) -> dict | None`.

A dict means "matched" and becomes the `match` template variable of the watch's actions.
"""

from __future__ import annotations

from typing import Any, Literal

from ccdroid.bridge.client import BridgeEvent
from ccdroid.rules import TargetList
from ccdroid.toolbox.context import SessionContext
from ccdroid.toolbox.registry import ToolParams, detection


class SightingParams(ToolParams):
    targets: list[str] | str | None = None  # target rules, see ccdroid.rules


@detection("sighting", SightingParams, match_param="targets")
async def sighting_matches(
    ctx: SessionContext, params: SightingParams, event: BridgeEvent
) -> dict[str, Any] | None:
    """A Wild Scanner sighting that matches one of the target rules."""
    if ctx.sighting is None:
        return None
    rule = TargetList.parse(params.targets).match(ctx.sighting)
    return {"rule": rule.text} if rule else None


class CatchResultParams(ToolParams):
    outcome: Literal["caught", "fled"] | None = None
    shiny: bool | None = None


@detection("catch_result", CatchResultParams, match_param="outcome")
async def catch_result_matches(
    ctx: SessionContext, params: CatchResultParams, event: BridgeEvent
) -> dict[str, Any] | None:
    """A catch result, optionally only one outcome or only shinies."""
    outcome = event.get("result")
    if params.outcome is not None and outcome != params.outcome:
        return None
    if params.shiny is not None and bool(event.get("shiny")) != params.shiny:
        return None
    return {"outcome": outcome, "shiny": bool(event.get("shiny"))}


class StatusParams(ToolParams):
    phase: str | None = None  # case-insensitive substring of the status/phase text
    finished: bool | None = None


@detection("status", StatusParams, match_param="phase")
async def status_matches(
    ctx: SessionContext, params: StatusParams, event: BridgeEvent
) -> dict[str, Any] | None:
    """A SilphMod status change, e.g. a session that finished."""
    phase = str(event.get("phase") or "")
    if params.phase and params.phase.lower() not in f"{phase} {event.get('details') or ''}".lower():
        return None
    if params.finished is not None and bool(event.get("finished")) != params.finished:
        return None
    return {"phase": phase, "reason": event.get("reason")}


class EventParams(ToolParams):
    fields: dict[str, Any] = {}  # every listed field must equal the event's value


@detection("event", EventParams, match_param="fields")
async def event_matches(
    ctx: SessionContext, params: EventParams, event: BridgeEvent
) -> dict[str, Any] | None:
    """Any bridge event (used for `on:` names without their own detection)."""
    if any(event.get(key) != value for key, value in params.fields.items()):
        return None
    return dict(event.fields)
