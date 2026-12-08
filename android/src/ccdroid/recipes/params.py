"""Validate and coerce run parameters against a recipe's ParamSpecs.

Values may arrive as strings (CLI `--param k=v`, form fields) or typed JSON (API).
The result stays JSON-friendly because Run.params is persisted by the app's store.
"""

from __future__ import annotations

from typing import Any

from ccdroid.location.geo import parse_latlon
from ccdroid.location.routes import RouteStore
from ccdroid.models import LatLon, ParamSpec, ParamType
from ccdroid.rules import parse_rule, split_rule_lines

TRUE_WORDS = {"true", "yes", "on", "1"}
FALSE_WORDS = {"false", "no", "off", "0"}


class ParamError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def coerce(spec: ParamSpec, value: Any, routes: RouteStore | None = None) -> Any:
    match spec.type:
        case ParamType.STRING:
            return str(value)
        case ParamType.INT:
            if isinstance(value, bool):
                raise ValueError("expected an integer")
            number = float(value)
            if not number.is_integer():
                raise ValueError("expected an integer")
            return int(number)
        case ParamType.FLOAT:
            if isinstance(value, bool):
                raise ValueError("expected a number")
            return float(value)
        case ParamType.BOOL:
            if isinstance(value, bool):
                return value
            word = str(value).strip().lower()
            if word in TRUE_WORDS | FALSE_WORDS:
                return word in TRUE_WORDS
            raise ValueError("expected true or false")
        case ParamType.CHOICE:
            text = str(value)
            if spec.choices and text not in spec.choices:
                raise ValueError(f"must be one of {', '.join(spec.choices)}")
            return text
        case ParamType.LATLON:
            if isinstance(value, str):
                location = parse_latlon(value)
            else:
                location = LatLon.model_validate(value)
            return location.model_dump()
        case ParamType.ROUTE:
            text = str(value).strip()
            if not text:
                raise ValueError("expected a route")
            if routes is not None:
                routes.resolve(text)
            return text
        case ParamType.TARGETS:
            lines = split_rule_lines(value if isinstance(value, str | list) else str(value))
            for line in lines:
                parse_rule(line)
            return lines
    raise ValueError(f"unsupported param type {spec.type}")


def validate_params(
    specs: list[ParamSpec], raw: dict[str, Any], routes: RouteStore | None = None
) -> dict[str, Any]:
    """Return coerced params with defaults filled in, or raise ParamError listing every problem."""
    known = {spec.name for spec in specs}
    problems = [f"unknown param {name!r}" for name in raw if name not in known]
    validated: dict[str, Any] = {}
    for spec in specs:
        value = raw.get(spec.name)
        if value is None or value == "":
            if spec.required and spec.default is None:
                problems.append(f"{spec.name}: required")
                continue
            value = spec.default
        if value is None:
            validated[spec.name] = None
            continue
        try:
            validated[spec.name] = coerce(spec, value, routes)
        except (ValueError, TypeError) as error:
            problems.append(f"{spec.name}: {error}")
    if problems:
        raise ParamError(problems)
    return validated
