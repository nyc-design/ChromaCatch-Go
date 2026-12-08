"""Recipes: YAML automations assembled from toolbox actions and detections."""

from ccdroid.recipes.model import RecipeSpec, StepSpec, WatchSpec
from ccdroid.recipes.params import ParamError, validate_params
from ccdroid.recipes.registry import (
    RecipeError,
    RecipeNotFound,
    RecipeRegistry,
    load_recipe_file,
)
from ccdroid.recipes.templating import render

__all__ = [
    "ParamError",
    "RecipeError",
    "RecipeNotFound",
    "RecipeRegistry",
    "RecipeSpec",
    "StepSpec",
    "WatchSpec",
    "load_recipe_file",
    "render",
    "validate_params",
]
