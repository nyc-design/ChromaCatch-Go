"""Settings shared by the core and the server, read from `ccdroid.toml` and CCDROID_* env vars."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class NtfySettings(BaseModel):
    server: str = "https://ntfy.sh"
    topic: str = ""  # empty disables ntfy
    # Taps on the "Resume" action publish to "<topic>-ctl"; the alerter listens there.
    control_suffix: str = "-ctl"


class Settings(BaseModel):
    data_dir: Path = Path("~/.ccdroid").expanduser()  # devices.json, runs.sqlite, routes/
    recipes_dir: Path = Path(__file__).resolve().parents[2] / "recipes"
    adb_path: str = "adb"
    host: str = "0.0.0.0"
    port: int = 8790
    ntfy: NtfySettings = Field(default_factory=NtfySettings)
    # Base URL the ntfy notification links back to, e.g. "http://macbook.tailnet:8790".
    public_url: str = ""


def load_settings(path: Path | None = None) -> Settings:
    """Read the TOML file (default: $CCDROID_CONFIG or ./ccdroid.toml), then apply env overrides."""
    path = path or Path(os.environ.get("CCDROID_CONFIG", "ccdroid.toml"))
    raw = tomllib.loads(path.read_text()) if path.exists() else {}
    settings = Settings.model_validate(raw)
    if topic := os.environ.get("CCDROID_NTFY_TOPIC"):
        settings.ntfy.topic = topic
    if adb := os.environ.get("CCDROID_ADB"):
        settings.adb_path = adb
    settings.data_dir = settings.data_dir.expanduser()
    return settings
