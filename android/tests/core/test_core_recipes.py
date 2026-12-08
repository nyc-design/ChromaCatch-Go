from __future__ import annotations

from pathlib import Path

import pytest
from jinja2 import UndefinedError

from ccdroid.config import Settings
from ccdroid.location.routes import RouteStore
from ccdroid.models import ParamSpec, ParamType
from ccdroid.recipes import (
    ParamError,
    RecipeError,
    RecipeRegistry,
    load_recipe_file,
    render,
    validate_params,
)

TEST_RECIPE = """\
name: sample
title: Sample
params:
  - {name: speed_kmh, type: float, title: Speed, default: 13}
steps:
  - action: wait
    with: {seconds: "{{ params.speed_kmh / 13 }}"}
watch:
  - on: sighting
    match: "{{ params.targets }}"
    do: [{action: alert.find}]
  - on: encounter
    do: [{action: log, with: {message: "encounter {{ event.encounter_id }}"}}]
"""


def test_bundled_recipes_load_without_errors() -> None:
    registry = RecipeRegistry(Settings().recipes_dir)
    assert registry.errors == {}
    names = {info.name for info in registry.list()}
    assert {"patrol", "teleport-scan"} <= names
    patrol = registry.get("patrol")
    assert [spec.name for spec in patrol.params] == [
        "route",
        "speed_kmh",
        "targets",
        "scanner",
        "report_all",
        "laps",
    ]
    assert registry.spec("patrol").watch[0].on == "sighting"


def test_yaml_on_key_and_generic_event_detection(tmp_path: Path) -> None:
    path = tmp_path / "sample.yaml"
    path.write_text(TEST_RECIPE)
    spec = load_recipe_file(path)
    assert [watch.on for watch in spec.watch] == ["sighting", "encounter"]
    assert spec.watch[0].detection_name == "sighting"
    assert spec.watch[1].detection_name == "event"


def test_unknown_action_fails_at_load(tmp_path: Path) -> None:
    (tmp_path / "broken.yaml").write_text("name: broken\ntitle: B\nsteps: [{action: fly.away}]\n")
    with pytest.raises(RecipeError, match="fly.away"):
        load_recipe_file(tmp_path / "broken.yaml")
    registry = RecipeRegistry(tmp_path)
    assert registry.list() == [] and "broken.yaml" in registry.errors
    # An unknown name is a lookup miss (KeyError), unlike a broken file (ValueError).
    with pytest.raises(KeyError, match="unknown recipe"):
        registry.get("broken")


def test_render_keeps_native_types() -> None:
    context = {"params": {"speed_kmh": 13.0, "targets": ["shiny *"], "name": "bs1"}}
    rendered = render(
        {
            "speed": "{{ params.speed_kmh }}",
            "targets": "{{ params.targets }}",
            "nested": ["{{ params.speed_kmh * 2 }}", "plain"],
            "text": "walk {{ params.name }}",
            "number": 3,
        },
        context,
    )
    assert rendered == {
        "speed": 13.0,
        "targets": ["shiny *"],
        "nested": [26.0, "plain"],
        "text": "walk bs1",
        "number": 3,
    }
    with pytest.raises(UndefinedError, match="missing"):
        render("{{ params.missing }}", context)


SPECS = [
    ParamSpec(name="route", type=ParamType.ROUTE, title="Route", required=True),
    ParamSpec(name="speed_kmh", type=ParamType.FLOAT, title="Speed", default=13),
    ParamSpec(name="laps", type=ParamType.INT, title="Laps", default=0),
    ParamSpec(name="loud", type=ParamType.BOOL, title="Loud", default=False),
    ParamSpec(name="mode", type=ParamType.CHOICE, title="Mode", choices=["a", "b"], default="a"),
    ParamSpec(name="where", type=ParamType.LATLON, title="Where"),
    ParamSpec(name="targets", type=ParamType.TARGETS, title="Targets", default=["shiny *"]),
]


def test_validate_params_coerces_strings_and_fills_defaults(tmp_path: Path) -> None:
    routes = RouteStore(tmp_path)
    params = validate_params(
        SPECS,
        {
            "route": "ring:40.78,-73.96,200",
            "speed_kmh": "9.5",
            "laps": "2",
            "loud": "yes",
            "where": "40.7, -73.9",
            "targets": "shiny Latias, hundo Mewtwo",
        },
        routes,
    )
    assert params == {
        "route": "ring:40.78,-73.96,200",
        "speed_kmh": 9.5,
        "laps": 2,
        "loud": True,
        "mode": "a",
        "where": {"lat": 40.7, "lon": -73.9},
        "targets": ["shiny latias", "hundo mewtwo"],
    }


def test_validate_params_lists_every_problem(tmp_path: Path) -> None:
    with pytest.raises(ParamError) as raised:
        validate_params(
            SPECS,
            {"laps": "1.5", "mode": "c", "where": "north", "targets": "  ", "colour": "red"},
            RouteStore(tmp_path),
        )
    problems = raised.value.problems
    assert "unknown param 'colour'" in problems
    assert "route: required" in problems
    assert any(problem.startswith("laps:") for problem in problems)
    assert any(problem.startswith("mode:") for problem in problems)
    assert any(problem.startswith("where:") for problem in problems)


def test_route_param_must_resolve(tmp_path: Path) -> None:
    with pytest.raises(ParamError, match="no saved route"):
        validate_params(SPECS[:1], {"route": "nowhere"}, RouteStore(tmp_path))
