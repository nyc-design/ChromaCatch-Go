from __future__ import annotations

import pytest
from core_fakes import sighting_fields

from ccdroid.bridge.client import BridgeEvent, sighting_from_event
from ccdroid.models import LatLon, Sighting
from ccdroid.rules import TargetList, parse_rule, split_rule_lines


def make_sighting(name: str, **overrides: object) -> Sighting:
    fields = sighting_fields(name=name, shiny=False, hundo=False, legendary=False, traits=0)
    fields.update(overrides)
    sighting = sighting_from_event("bs1", BridgeEvent("sighting", fields))
    assert sighting is not None
    return sighting


def test_parse_rule_splits_qualifiers_and_name() -> None:
    rule = parse_rule("Shiny  Latias")
    assert rule.text == "shiny latias"
    assert rule.traits == {"shiny"}
    assert rule.name_pattern == "latias"
    assert parse_rule("shiny *").name_pattern is None
    assert parse_rule("iv90 Dratini").min_iv == 90
    assert parse_rule("any Galarian Zapdos").name_pattern == "galarian zapdos"


def test_rules_from_the_brief_match_as_expected() -> None:
    targets = TargetList.parse(
        "shiny Latias\nhundo Mewtwo\nany Galarian Zapdos\nxxl Wailord # big whale"
    )
    assert targets.lines() == ["shiny latias", "hundo mewtwo", "any galarian zapdos", "xxl wailord"]
    assert targets.match(make_sighting("Latias", shiny=True)) is not None
    assert targets.match(make_sighting("Latias")) is None
    hundo = make_sighting("Mewtwo", hundo=True, atk=15, sta=15, iv=100)
    assert str(targets.match(hundo)) == "hundo mewtwo"
    assert targets.match(make_sighting("Mewtwo")) is None
    assert targets.match(make_sighting("Galarian Zapdos")) is not None
    assert targets.match(make_sighting("Zapdos")) is None
    assert targets.match(make_sighting("Wailord", xxl=True)) is not None
    assert targets.match(make_sighting("Wailord")) is None


def test_bare_names_and_wildcards() -> None:
    targets = TargetList.parse(["zapdos", "shiny *", "mr*"])
    assert targets.match(make_sighting("Galarian Zapdos")) is not None
    assert targets.match(make_sighting("Pidgey", shiny=True)) is not None
    assert targets.match(make_sighting("Mr. Mime")) is not None
    assert targets.match(make_sighting("Pidgey")) is None
    # Whole words only: "mew" must not match "Mewtwo".
    assert TargetList.parse("mew").match(make_sighting("Mewtwo")) is None


def test_combined_qualifiers_all_must_hold() -> None:
    shundo = TargetList.parse("shiny hundo *")
    assert shundo.match(make_sighting("Pidgey", shiny=True)) is None
    assert shundo.match(make_sighting("Pidgey", shiny=True, hundo=True)) is not None
    assert TargetList.parse("iv90 *").match(make_sighting("Pidgey", iv=89)) is None


def test_split_rule_lines_handles_commas_comments_and_duplicates() -> None:
    text = "# header\nshiny Latias, hundo Mewtwo;  Shiny   latias\n\n"
    assert split_rule_lines(text) == ["shiny latias", "hundo mewtwo"]


@pytest.mark.parametrize("bad", ["", "   "])
def test_empty_rule_is_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_rule(bad)


def test_sighting_location_is_kept() -> None:
    assert make_sighting("Latias").location == LatLon(lat=40.7585, lon=-73.9855)
