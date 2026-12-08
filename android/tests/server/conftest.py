from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ccdroid.config import Settings
from ccdroid.server.app import create_app
from tests.fakes import FakePlatform


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


@pytest.fixture
def platform() -> FakePlatform:
    return FakePlatform()


@pytest.fixture
def client(platform: FakePlatform, settings: Settings) -> Iterator[TestClient]:
    """The API without the dashboard (NiceGUI can only be mounted once per process)."""
    with TestClient(create_app(platform, settings, dashboard=False)) as test_client:
        yield test_client


def wait_until(condition: Callable[[], object], timeout: float = 3.0) -> None:
    """Poll until `condition()` is truthy; bus subscribers run on the app's own loop."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")
