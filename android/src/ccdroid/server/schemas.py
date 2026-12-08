"""Request and response bodies of the /api endpoints that are not core models."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ccdroid.models import DeviceKind


class DeviceCreate(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    serial: str = Field(min_length=1, description='adb address, e.g. "127.0.0.1:5565"')
    kind: DeviceKind
    label: str = ""


class TeleportRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class RunCreate(BaseModel):
    recipe: str
    device_ids: list[str] = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class ResumeRequest(BaseModel):
    device_id: str | None = None  # None resumes every held device of the run


class HealthResponse(BaseModel):
    status: str = "ok"
    devices: int
    active_runs: int
    ntfy_enabled: bool
    auth_required: bool


class ErrorResponse(BaseModel):
    detail: str
