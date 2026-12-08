"""Jinja2 templating of recipe `with` values.

NativeEnvironment keeps the type of a single-expression template, so
"{{ params.speed_kmh }}" renders to 13.0 and "{{ params.targets }}" to a list.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from jinja2 import StrictUndefined, Template, Undefined
from jinja2.nativetypes import NativeEnvironment

ENVIRONMENT = NativeEnvironment(undefined=StrictUndefined)


@lru_cache(maxsize=512)
def _compile(source: str) -> Template:
    return ENVIRONMENT.from_string(source)


def render(value: Any, context: dict[str, Any]) -> Any:
    """Render every template string inside dicts and lists; other values pass through."""
    if isinstance(value, str):
        if "{{" not in value and "{%" not in value:
            return value
        result = _compile(value).render(context)
        if isinstance(result, Undefined):
            # A lone "{{ missing }}" comes back as the Undefined object; str() raises the error.
            str(result)
        return result
    if isinstance(value, dict):
        return {key: render(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, context) for item in value]
    return value
