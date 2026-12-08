"""Geodesy helpers on models.LatLon (city-scale accuracy is plenty)."""

from __future__ import annotations

import math

from ccdroid.models import LatLon

EARTH_RADIUS_M = 6_371_000.0


def parse_latlon(text: str) -> LatLon:
    """ "40.7,-73.9" (spaces allowed) -> LatLon, with range checks."""
    try:
        lat_text, lon_text = (part.strip() for part in text.split(","))
        location = LatLon(lat=float(lat_text), lon=float(lon_text))
    except ValueError:
        raise ValueError(f"expected 'lat,lon', got {text!r}") from None
    if not (-90 <= location.lat <= 90 and -180 <= location.lon <= 180):
        raise ValueError(f"coordinates out of range: {text!r}")
    return location


def distance_m(start: LatLon, end: LatLon) -> float:
    """Great-circle distance in metres."""
    start_lat, end_lat = math.radians(start.lat), math.radians(end.lat)
    delta_lat = end_lat - start_lat
    delta_lon = math.radians(end.lon - start.lon)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(start_lat) * math.cos(end_lat) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(haversine)))


def offset(origin: LatLon, bearing_deg: float, meters: float) -> LatLon:
    """The point `meters` away from `origin` along a compass bearing (0 = north)."""
    bearing = math.radians(bearing_deg)
    origin_lat, origin_lon = math.radians(origin.lat), math.radians(origin.lon)
    angular = meters / EARTH_RADIUS_M
    lat = math.asin(
        math.sin(origin_lat) * math.cos(angular)
        + math.cos(origin_lat) * math.sin(angular) * math.cos(bearing)
    )
    lon = origin_lon + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(origin_lat),
        math.cos(angular) - math.sin(origin_lat) * math.sin(lat),
    )
    return LatLon(lat=math.degrees(lat), lon=math.degrees(lon))


def interpolate(start: LatLon, end: LatLon, fraction: float) -> LatLon:
    """Linear blend between two nearby points."""
    return LatLon(
        lat=start.lat + (end.lat - start.lat) * fraction,
        lon=start.lon + (end.lon - start.lon) * fraction,
    )
