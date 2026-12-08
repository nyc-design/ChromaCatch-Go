from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ccdroid.location.geo import distance_m, offset
from ccdroid.location.routes import (
    LoopPath,
    RouteStore,
    despur,
    load_gpx,
    osrm_loop,
    ring,
    save_gpx,
    seam,
    walked_twice_m,
)
from ccdroid.models import LatLon

CENTER = LatLon(lat=40.7829, lon=-73.9654)


def test_gpx_round_trip(tmp_path: Path) -> None:
    points = [CENTER, offset(CENTER, 90, 100), offset(CENTER, 180, 100)]
    path = save_gpx(tmp_path / "loop.gpx", "park <loop>", points)
    loaded = load_gpx(path)
    assert len(loaded) == 3
    assert all(distance_m(a, b) < 0.2 for a, b in zip(points, loaded, strict=True))
    assert "park &lt;loop&gt;" in path.read_text()


def test_ring_is_a_closed_loop_at_the_radius() -> None:
    points = ring(CENTER, 200, sides=12)
    assert len(points) == 12
    assert all(abs(distance_m(CENTER, point) - 200) < 0.5 for point in points)
    loop = LoopPath(points)
    assert distance_m(loop.points[-1], loop.points[0]) < 1e-6  # closed automatically
    assert 1200 < loop.length_m < 1257  # inscribed 12-gon of a 200 m circle
    # Walking wraps around instead of turning back.
    assert distance_m(loop.at(loop.length_m + 10), loop.at(10)) < 0.01


def test_open_path_clamps_at_its_end() -> None:
    end = offset(CENTER, 0, 100)
    line = LoopPath([CENTER, end], closed=False)
    assert distance_m(line.at(500), end) < 0.01


def test_store_saves_lists_and_resolves(tmp_path: Path) -> None:
    store = RouteStore(tmp_path / "routes")
    store.save("park", ring(CENTER, 150))
    assert store.names() == ["park"]
    assert store.resolve("park").length_m > 900
    assert store.resolve("ring:40.7829,-73.9654,100,8").length_m == pytest.approx(612, abs=2)
    with pytest.raises(ValueError):
        store.resolve("missing")
    with pytest.raises(ValueError):
        store.path("../escape")


def test_despur_cuts_out_and_back_detours() -> None:
    start = CENTER
    east = offset(start, 90, 200)
    spur_tip = offset(east, 0, 60)
    south = offset(east, 180, 200)
    path = [start, east, offset(east, 0, 30), spur_tip, offset(east, 0, 30), east, south]
    cleaned = despur(path)
    assert spur_tip not in cleaned
    assert cleaned[0] == start and cleaned[-1] == south
    assert walked_twice_m(cleaned) == 0


def test_seam_moves_the_start_off_a_shared_street() -> None:
    a, b, c, d = (offset(CENTER, bearing, 300) for bearing in (0, 90, 180, 270))
    stem = offset(CENTER, 45, 30)
    looped = seam([stem, a, b, c, d, a, stem])
    assert looped[0] == a and looped[-1] == a


async def test_osrm_loop_uses_the_router_and_cleans_the_result() -> None:
    corners = [offset(CENTER, bearing, 300) for bearing in (0, 90, 180, 270)]
    requested: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        coordinates = [[p.lon, p.lat] for p in [*corners, corners[0]]]
        return httpx.Response(200, json={"routes": [{"geometry": {"coordinates": coordinates}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        points = await osrm_loop(corners[:2], "https://osrm.test/route/v1/foot/", client)
    assert requested[0].url.path.startswith("/route/v1/foot/")
    assert requested[0].url.params["overview"] == "full"
    assert len(points) == 5 and points[0] == points[-1]
