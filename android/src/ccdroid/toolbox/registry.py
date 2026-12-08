"""Registry of reusable actions and detections that recipes are built from.

    @action("location.teleport", TeleportParams)
    async def teleport(ctx: SessionContext, params: TeleportParams) -> None: ...

A recipe step `{action: location.teleport, with: {...}}` renders `with`, validates it with
the Params model and awaits the function. Detections decide whether a bridge event
matches a recipe `watch`; they return template variables (e.g. the matched rule) or None.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from ccdroid.bridge.client import BridgeEvent
    from ccdroid.toolbox.context import SessionContext


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActionError(RuntimeError):
    """An action could not do its job; the device session fails with this message."""


class ToolParams(BaseModel):
    """Base for action/detection params: unknown keys are a recipe typo, so they fail."""

    model_config = ConfigDict(extra="forbid")


ParamsT = TypeVar("ParamsT", bound=BaseModel)
ActionFunction = Callable[["SessionContext", Any], Awaitable[Any]]
DetectionFunction = Callable[
    ["SessionContext", Any, "BridgeEvent"], Awaitable[dict[str, Any] | None]
]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    kind: Literal["action", "detection"]
    params_model: type[BaseModel]
    function: Callable[..., Awaitable[Any]]
    description: str = ""
    # Detections: which param a watch's `match:` value fills, e.g. "targets".
    match_param: str | None = None


class ToolRegistry:
    def __init__(self) -> None:
        self.actions: dict[str, ToolSpec] = {}
        self.detections: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        table = self.actions if spec.kind == "action" else self.detections
        if spec.name in table:
            raise ValueError(f"{spec.kind} {spec.name!r} is already registered")
        table[spec.name] = spec

    def action(self, name: str) -> ToolSpec:
        load_builtin_tools()
        try:
            return self.actions[name]
        except KeyError:
            raise KeyError(
                f"unknown action {name!r}; known: {', '.join(sorted(self.actions))}"
            ) from None

    def detection(self, name: str) -> ToolSpec:
        load_builtin_tools()
        try:
            return self.detections[name]
        except KeyError:
            known = ", ".join(sorted(self.detections))
            raise KeyError(f"unknown detection {name!r}; known: {known}") from None


REGISTRY = ToolRegistry()


def action(
    name: str,
    params_model: type[ParamsT] = NoParams,  # type: ignore[assignment]
) -> Callable[
    [Callable[[SessionContext, ParamsT], Awaitable[Any]]],
    Callable[[SessionContext, ParamsT], Awaitable[Any]],
]:
    """Register an async `fn(ctx, params)` as a recipe action."""

    def decorator(
        function: Callable[[SessionContext, ParamsT], Awaitable[Any]],
    ) -> Callable[[SessionContext, ParamsT], Awaitable[Any]]:
        REGISTRY.register(
            ToolSpec(name, "action", params_model, function, (function.__doc__ or "").strip())
        )
        return function

    return decorator


def detection(
    name: str,
    params_model: type[ParamsT] = NoParams,  # type: ignore[assignment]
    match_param: str | None = None,
) -> Callable[
    [Callable[[SessionContext, ParamsT, BridgeEvent], Awaitable[dict[str, Any] | None]]],
    Callable[[SessionContext, ParamsT, BridgeEvent], Awaitable[dict[str, Any] | None]],
]:
    """Register an async `fn(ctx, params, event) -> dict | None` as a watch detection."""

    def decorator(
        function: Callable[
            [SessionContext, ParamsT, BridgeEvent], Awaitable[dict[str, Any] | None]
        ],
    ) -> Callable[[SessionContext, ParamsT, BridgeEvent], Awaitable[dict[str, Any] | None]]:
        REGISTRY.register(
            ToolSpec(
                name,
                "detection",
                params_model,
                function,
                (function.__doc__ or "").strip(),
                match_param,
            )
        )
        return function

    return decorator


def load_builtin_tools() -> None:
    """Import the built-in tool modules (registration happens at import)."""
    from ccdroid.toolbox import actions, detections  # noqa: F401
