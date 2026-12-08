"""Walking routes: GPX files in `data_dir/routes/`, generated rings, and OSRM street loops.

Every route is walked as a closed loop, round and round, so the player never turns back
on itself (an out-and-back walk looks scripted). OSRM loops are cleaned of
out-and-back detours; ported from PGO-Automation scripts/loop_route.py and pgo/patrol.py.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

import httpx

from ccdroid.location.geo import distance_m, interpolate, offset, parse_latlon
from ccdroid.models import LatLon

ROUTE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
RING_PREFIX = "ring:"


@dataclass
class LoopPath:
    """A path addressable by distance travelled along it.

    Closed paths wrap around (distance modulo length). An open path (only used for a
    straight `walk_to`) clamps at its end.
    """

    points: list[LatLon]
    closed: bool = True
    cumulative_m: list[float] = field(init=False)

    def __post_init__(self) -> None:
        points = list(self.points)
        if len(points) < 2:
            raise ValueError("a route needs at least two points")
        if self.closed and distance_m(points[-1], points[0]) > 1.0:
            points.append(points[0])
        self.points = points
        self.cumulative_m = [0.0]
        for start, end in zip(points, points[1:], strict=False):
            self.cumulative_m.append(self.cumulative_m[-1] + distance_m(start, end))
        if self.length_m <= 0:
            raise ValueError("route has zero length")

    @property
    def length_m(self) -> float:
        return self.cumulative_m[-1]

    @property
    def start(self) -> LatLon:
        return self.points[0]

    def at(self, metres: float) -> LatLon:
        if self.closed:
            distance = metres % self.length_m
        else:
            distance = min(max(metres, 0.0), self.length_m)
        # Routes have tens to hundreds of segments, so a linear scan is plenty.
        for index in range(1, len(self.cumulative_m)):
            if distance <= self.cumulative_m[index]:
                segment_start = self.cumulative_m[index - 1]
                span = self.cumulative_m[index] - segment_start
                fraction = 0.0 if span == 0 else (distance - segment_start) / span
                return interpolate(self.points[index - 1], self.points[index], fraction)
        return self.points[-1]


# --- GPX ---------------------------------------------------------------------


def load_gpx(path: Path) -> list[LatLon]:
    """Track points, else route points, else waypoints, in file order."""
    root = ElementTree.parse(path).getroot()
    for tag in ("trkpt", "rtept", "wpt"):
        points = [
            LatLon(lat=float(element.attrib["lat"]), lon=float(element.attrib["lon"]))
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1] == tag
        ]
        if points:
            return points
    raise ValueError(f"{path} has no trkpt, rtept or wpt elements")


def gpx_text(name: str, points: Sequence[LatLon]) -> str:
    rows = "\n".join(f'    <trkpt lat="{p.lat:.6f}" lon="{p.lon:.6f}"/>' for p in points)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="ccdroid" xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"  <trk><name>{escape(name)}</name><trkseg>\n{rows}\n  </trkseg></trk>\n</gpx>\n"
    )


def save_gpx(path: Path, name: str, points: Sequence[LatLon]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(gpx_text(name, points))
    return path


# --- generated loops -----------------------------------------------------------


def ring(center: LatLon, radius_m: float, sides: int = 16) -> list[LatLon]:
    """A closed polygon around a point, for when there is no GPX to hand."""
    if radius_m <= 0 or sides < 3:
        raise ValueError("a ring needs a positive radius and at least 3 sides")
    return [offset(center, 360.0 * index / sides, radius_m) for index in range(sides)]


def despur(points: list[LatLon], near_m: float = 12, max_spur_m: float = 700) -> list[LatLon]:
    """Cut out-and-back detours: where the path soon returns to a point it already
    passed, drop everything in between."""
    kept, cumulative = [points[0]], [0.0]
    for point in points[1:]:
        travelled = cumulative[-1] + distance_m(kept[-1], point)
        cut_at = None
        for index in range(len(kept) - 2, -1, -1):
            if travelled - cumulative[index] > max_spur_m:
                break
            if (
                travelled - cumulative[index] > 3 * near_m
                and distance_m(kept[index], point) < near_m
            ):
                cut_at = index
        if cut_at is not None:
            del kept[cut_at + 1 :], cumulative[cut_at + 1 :]
            travelled = cumulative[-1] + distance_m(kept[-1], point)
        kept.append(point)
        cumulative.append(travelled)
    return kept


def seam(points: list[LatLon], near_m: float = 12) -> list[LatLon]:
    """If the loop leaves its start and comes back down the same street, start it where
    the two ways part instead."""
    while len(points) > 4 and distance_m(points[1], points[-2]) < near_m:
        points = points[1:-1]
    return points if distance_m(points[0], points[-1]) <= 1 else [*points, points[0]]


def walked_twice_m(points: Sequence[LatLon]) -> float:
    """Metres of the loop that retrace an earlier segment in the opposite direction."""
    seen: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    total = 0.0
    for start, end in zip(points, points[1:], strict=False):
        key = ((round(start.lat, 4), round(start.lon, 4)), (round(end.lat, 4), round(end.lon, 4)))
        if key[0] != key[1] and (key[1], key[0]) in seen:
            total += distance_m(start, end)
        seen.add(key)
    return total


async def osrm_loop(
    waypoints: Sequence[LatLon],
    osrm_url: str,
    client: httpx.AsyncClient | None = None,
    keep_start: bool = False,
) -> list[LatLon]:
    """Route a closed walking loop through `waypoints` along real streets.

    Put waypoints partway along each side rather than on corners: a point that snaps to a
    side street makes the router walk in and back out (despur removes most of that).
    """
    if len(waypoints) < 2:
        raise ValueError("an OSRM loop needs at least two waypoints")
    coordinates = ";".join(f"{p.lon},{p.lat}" for p in [*waypoints, waypoints[0]])
    url = f"{osrm_url.rstrip('/')}/{coordinates}"
    query = {"overview": "full", "geometries": "geojson", "continue_straight": "true"}
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=60, headers={"User-Agent": "ccdroid-route/1"})
    try:
        response = await http.get(url, params=query)
        response.raise_for_status()
        data = response.json()
    finally:
        if owns_client:
            await http.aclose()
    if not data.get("routes"):
        raise ValueError(f"OSRM found no route: {data.get('message', data.get('code'))}")
    coordinates_list = data["routes"][0]["geometry"]["coordinates"]
    points = despur([LatLon(lat=lat, lon=lon) for lon, lat in coordinates_list])
    return points if keep_start else seam(points)


# --- storage -------------------------------------------------------------------


class RouteStore:
    """Saved routes as `<name>.gpx` files in one directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path(self, name: str) -> Path:
        if not ROUTE_NAME_PATTERN.match(name):
            raise ValueError(f"invalid route name {name!r} (use letters, digits, _ . -)")
        return self.directory / f"{name}.gpx"

    def names(self) -> list[str]:
        if not self.directory.exists():
            return []
        return sorted(path.stem for path in self.directory.glob("*.gpx"))

    def load(self, name: str) -> list[LatLon]:
        path = self.path(name)
        if not path.exists():
            raise ValueError(f"no saved route {name!r} in {self.directory}")
        return load_gpx(path)

    def save(self, name: str, points: Sequence[LatLon]) -> Path:
        return save_gpx(self.path(name), name, points)

    def resolve(self, spec: str) -> LoopPath:
        """A walkable loop from a route parameter value.

        Accepts a saved route name, a path to a .gpx file, or "ring:LAT,LON[,RADIUS_M[,SIDES]]"
        (default radius 250 m, 16 sides).
        """
        spec = spec.strip()
        if spec.startswith(RING_PREFIX):
            parts = [part.strip() for part in spec.removeprefix(RING_PREFIX).split(",")]
            if len(parts) < 2:
                raise ValueError("ring routes look like ring:LAT,LON[,RADIUS_M[,SIDES]]")
            center = parse_latlon(f"{parts[0]},{parts[1]}")
            radius_m = float(parts[2]) if len(parts) > 2 else 250.0
            sides = int(parts[3]) if len(parts) > 3 else 16
            return LoopPath(ring(center, radius_m, sides))
        if spec.endswith(".gpx"):
            return LoopPath(load_gpx(Path(spec).expanduser()))
        return LoopPath(self.load(spec))
