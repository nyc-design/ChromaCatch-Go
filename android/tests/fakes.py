"""Test doubles, re-exported from ccdroid.server.fake so `ccdroid serve --fake` can use them too."""

from ccdroid.server.fake import (
    FAKE_RECIPES,
    FakeDeviceManager,
    FakePlatform,
    FakeRecipeRegistry,
    FakeRunManager,
)

__all__ = [
    "FAKE_RECIPES",
    "FakeDeviceManager",
    "FakePlatform",
    "FakeRecipeRegistry",
    "FakeRunManager",
]
