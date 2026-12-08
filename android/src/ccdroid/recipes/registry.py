"""RecipeRegistry: recipes are YAML files in `settings.recipes_dir` (android/recipes/)."""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from pydantic import ValidationError

from ccdroid.models import RecipeInfo
from ccdroid.recipes.model import RecipeSpec

logger = logging.getLogger(__name__)


class RecipeError(ValueError):
    pass


class RecipeNotFound(KeyError):
    pass


def load_recipe_file(path: Path) -> RecipeSpec:
    try:
        raw = yaml.safe_load(path.read_text())
        spec = RecipeSpec.model_validate(raw)
        spec.check_tools()
    except (yaml.YAMLError, ValidationError, KeyError, ValueError) as error:
        raise RecipeError(f"{path.name}: {error}") from error
    return spec


class RecipeRegistry:
    """Implements interfaces.RecipeRegistry. Broken files are skipped and kept in `errors`."""

    def __init__(self, recipes_dir: Path) -> None:
        self.recipes_dir = recipes_dir
        self.errors: dict[str, str] = {}
        self._recipes: dict[str, RecipeSpec] = {}
        self.reload()

    def reload(self) -> None:
        recipes: dict[str, RecipeSpec] = {}
        errors: dict[str, str] = {}
        paths = sorted([*self.recipes_dir.glob("*.yaml"), *self.recipes_dir.glob("*.yml")])
        for path in paths:
            try:
                spec = load_recipe_file(path)
            except RecipeError as error:
                errors[path.name] = str(error)
                logger.warning("skipping recipe %s", error)
                continue
            if spec.name in recipes:
                errors[path.name] = f"duplicate recipe name {spec.name!r}"
                continue
            recipes[spec.name] = spec
        self._recipes, self.errors = recipes, errors

    def spec(self, name: str) -> RecipeSpec:
        try:
            return self._recipes[name]
        except KeyError:
            raise RecipeNotFound(f"unknown recipe {name!r}") from None

    def get(self, name: str) -> RecipeInfo:
        return self.spec(name).info()

    # Defined last: a method named `list` would shadow the builtin in later annotations.
    def list(self) -> list[RecipeInfo]:
        return [spec.info() for spec in self._recipes.values()]
