"""Recipe YAML schema.

    name: patrol
    title: Patrol a loop
    params: [{name: route, type: route, title: Route, required: true}]
    max_devices: null
    steps:   [{action: location.walk_route, with: {route: "{{ params.route }}"}}]
    watch:   [{on: sighting, match: "{{ params.targets }}", do: [{action: alert.find}]}]
    finally: [{action: bridge.mode_stop}]

`with` values are Jinja2 templates rendered against `params`, `device`, `event`,
`sighting`, `match` and `run`. A template that is one expression keeps its type, so
"{{ params.speed_kmh }}" stays a float.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ccdroid.models import ParamSpec, RecipeInfo
from ccdroid.toolbox.registry import REGISTRY


class StepSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: str
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")
    label: str | None = None  # shown as the run's current step; defaults to the action

    @property
    def title(self) -> str:
        return self.label or self.action


class WatchSpec(BaseModel):
    """Run `do` whenever a bridge event named `on` passes its detection."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    on: str  # bridge event name: sighting, catch_result, status, ...
    match: Any = None  # fills the detection's main param (e.g. targets for sightings)
    detect: str | None = None  # detection name; defaults to `on`, else the generic "event"
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")
    do: list[StepSpec] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def yaml_on_key(cls, data: Any) -> Any:
        # YAML 1.1 reads a bare `on:` key as the boolean True.
        if isinstance(data, dict) and True in data and "on" not in data:
            data = {("on" if key is True else key): value for key, value in data.items()}
        return data

    @property
    def detection_name(self) -> str:
        if self.detect:
            return self.detect
        REGISTRY.detection("event")  # loads the built-ins
        # A `scan` carries the same fields as a `sighting`, so it uses the same rules.
        name = "sighting" if self.on == "scan" else self.on
        return name if name in REGISTRY.detections else "event"


class RecipeSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str
    title: str
    description: str = ""
    params: list[ParamSpec] = Field(default_factory=list)
    max_devices: int | None = Field(None, ge=1)
    steps: list[StepSpec] = Field(default_factory=list)
    watch: list[WatchSpec] = Field(default_factory=list)
    finally_: list[StepSpec] = Field(default_factory=list, alias="finally")

    def info(self) -> RecipeInfo:
        return RecipeInfo(
            name=self.name,
            title=self.title,
            description=self.description,
            params=self.params,
            max_devices=self.max_devices,
        )

    def check_tools(self) -> None:
        """Fail at load time on an unknown action or detection instead of mid-run."""
        for step in [*self.steps, *self.finally_, *(s for w in self.watch for s in w.do)]:
            REGISTRY.action(step.action)
        for watch in self.watch:
            REGISTRY.detection(watch.detection_name)
        names = [param.name for param in self.params]
        if len(names) != len(set(names)):
            raise ValueError("duplicate param names")
