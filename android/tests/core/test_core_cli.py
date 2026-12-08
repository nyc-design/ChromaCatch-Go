from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ccdroid.cli import app
from ccdroid.config import Settings
from ccdroid.location.routes import RouteStore, ring
from ccdroid.models import LatLon
from ccdroid.platform import CorePlatform


class StubFakePlatform:
    def __init__(self, *, seed: bool = True, simulate: bool = False) -> None:
        self.simulate = simulate


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    """Stand in for ccdroid.server (owned by the app branch) and record serve() calls."""
    calls: list[dict[str, Any]] = []

    def serve(platform: Any, settings: Settings, *, log_level: str = "info") -> None:
        calls.append({"platform": platform, "settings": settings, "log_level": log_level})

    server_app = types.ModuleType("ccdroid.server.app")
    server_app.serve = serve  # type: ignore[attr-defined]
    server_fake = types.ModuleType("ccdroid.server.fake")
    server_fake.FakePlatform = StubFakePlatform  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ccdroid.server", types.ModuleType("ccdroid.server"))
    monkeypatch.setitem(sys.modules, "ccdroid.server.app", server_app)
    monkeypatch.setitem(sys.modules, "ccdroid.server.fake", server_fake)
    monkeypatch.setenv("CCDROID_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CCDROID_CONFIG", str(tmp_path / "missing.toml"))
    return calls


def test_serve_hands_the_core_platform_and_bind_address_to_the_server(
    served: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(app, ["serve", "--host", "127.0.0.1", "--port", "9001"])
    assert result.exit_code == 0, result.output
    [call] = served
    assert isinstance(call["platform"], CorePlatform)
    assert (call["settings"].host, call["settings"].port) == ("127.0.0.1", 9001)


def test_serve_fake_uses_the_simulated_platform(served: list[dict[str, Any]]) -> None:
    result = CliRunner().invoke(app, ["serve", "--fake", "--log-level", "debug"])
    assert result.exit_code == 0, result.output
    [call] = served
    assert isinstance(call["platform"], StubFakePlatform) and call["platform"].simulate
    assert call["log_level"] == "debug"


def test_unknown_device_prints_the_message_instead_of_a_traceback(
    served: list[dict[str, Any]],
) -> None:
    result = CliRunner().invoke(app, ["run", "patrol", "-d", "ghost"])
    assert result.exit_code == 2
    assert "error: unknown device 'ghost'" in result.output


def test_platform_lists_saved_routes(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    RouteStore(settings.routes_dir).save("park", ring(LatLon(lat=40.7829, lon=-73.9654), 150))
    assert CorePlatform(settings).routes() == ["park"]
