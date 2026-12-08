"""Text and link helpers shared by the ntfy alerter and the dashboard."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote

from ccdroid.models import Find, LatLon, Sighting, utc_now

# "Legendary" is left out of titles because the species name already says it.
_TITLE_TRAITS = {"shiny": "Shiny", "hundo": "Hundo", "nundo": "Nundo", "xxl": "XXL", "xxs": "XXS"}


def google_maps_url(location: LatLon) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={quote(str(location))}"


def sighting_label(sighting: Sighting) -> str:
    """E.g. "Shiny Hundo Latias"."""
    traits = [_TITLE_TRAITS[trait] for trait in sighting.traits if trait in _TITLE_TRAITS]
    return " ".join([*traits, sighting.name])


def find_title(find: Find) -> str:
    """E.g. "Shiny Latias on bs2"."""
    return f"{sighting_label(find.sighting)} on {find.device_id}"


def iv_summary(sighting: Sighting) -> str:
    """E.g. "IV 98% (15/15/14) L30"."""
    text = f"IV {sighting.iv}% ({sighting.atk}/{sighting.defense}/{sighting.sta})"
    return f"{text} L{sighting.level}" if sighting.level is not None else text


def ago(moment: datetime, now: datetime | None = None) -> str:
    """E.g. "just now", "5 min ago", "3 h ago"; relative, so the server's time zone never shows."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = max(0, int(((now or utc_now()) - moment).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def despawn_summary(despawn_at: datetime | None, now: datetime | None = None) -> str:
    """E.g. "despawns 14:32 UTC (12 min left)"; empty when the despawn time is unknown."""
    if despawn_at is None:
        return ""
    if despawn_at.tzinfo is None:  # the bridge should send UTC; tolerate a naive timestamp
        despawn_at = despawn_at.replace(tzinfo=UTC)
    minutes_left = int((despawn_at - (now or utc_now())).total_seconds() // 60)
    clock = despawn_at.astimezone(UTC).strftime("%H:%M UTC")
    if minutes_left < 0:
        return f"despawned at {clock}"
    return f"despawns {clock} ({minutes_left} min left)"
