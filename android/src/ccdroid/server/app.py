"""FastAPI app: the /api REST + WebSocket surface, with the NiceGUI dashboard mounted on it."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketException,
    status,
)
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from ccdroid.alerts.ntfy import NtfyAlerter, run_alerter
from ccdroid.config import Settings
from ccdroid.interfaces import Platform
from ccdroid.models import Device, EventKind, Find, LatLon, RecipeInfo, Run, Sighting
from ccdroid.server.live import LiveState
from ccdroid.server.schemas import (
    DeviceCreate,
    ErrorResponse,
    HealthResponse,
    ResumeRequest,
    RunCreate,
    TeleportRequest,
)
from ccdroid.store import RunStore

ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    404: {"model": ErrorResponse, "description": "Unknown device, recipe, run or check"},
    422: {"model": ErrorResponse, "description": "The core rejected the request"},
}


def supplied_token(connection: HTTPConnection) -> str:
    """The token from `Authorization: Bearer <token>` or `?token=`."""
    header = connection.headers.get("authorization", "")
    scheme, _, credentials = header.partition(" ")
    if scheme.lower() == "bearer" and credentials:
        return credentials.strip()
    return connection.query_params.get("token", "")


def token_matches(supplied: str, expected: str) -> bool:
    return secrets.compare_digest(supplied.encode(), expected.encode())


def build_token_dependency(api_token: str):
    async def require_token(connection: HTTPConnection) -> None:
        if not api_token or token_matches(supplied_token(connection), api_token):
            return
        if connection.scope["type"] == "websocket":
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="bad token")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing or wrong API token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return require_token


def parse_event_kinds(kinds: str) -> set[EventKind] | None:
    """"find,run" -> {FIND, RUN}; empty means every kind."""
    names = [name.strip() for name in kinds.split(",") if name.strip()]
    return {EventKind(name) for name in names} if names else None


def build_api_router(platform: Platform, store: RunStore, settings: Settings) -> APIRouter:
    router = APIRouter(
        prefix="/api",
        dependencies=[Depends(build_token_dependency(settings.api_token))],
        responses=ERROR_RESPONSES,
    )

    # --- devices ---------------------------------------------------------------

    @router.get("/devices", response_model=list[Device])
    async def list_devices() -> list[Device]:
        return await platform.devices.list()

    @router.post("/devices", response_model=Device, status_code=status.HTTP_201_CREATED)
    async def add_device(body: DeviceCreate) -> Device:
        return await platform.devices.add(body.id, body.serial, body.kind, body.label)

    @router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def remove_device(device_id: str) -> None:
        await platform.devices.remove(device_id)

    @router.post("/devices/{device_id}/refresh", response_model=Device)
    async def refresh_device(device_id: str) -> Device:
        return await platform.devices.refresh(device_id)

    @router.post("/devices/{device_id}/fix/{check_id}", response_model=Device)
    async def fix_device_check(device_id: str, check_id: str) -> Device:
        return await platform.devices.fix(device_id, check_id)

    @router.post("/devices/{device_id}/teleport", status_code=status.HTTP_204_NO_CONTENT)
    async def teleport_device(device_id: str, body: TeleportRequest) -> None:
        await platform.devices.teleport(device_id, LatLon(lat=body.lat, lon=body.lon))

    # --- recipes ---------------------------------------------------------------

    @router.get("/recipes", response_model=list[RecipeInfo])
    async def list_recipes() -> list[RecipeInfo]:
        return platform.recipes.list()

    @router.post("/recipes/reload", response_model=list[RecipeInfo])
    async def reload_recipes() -> list[RecipeInfo]:
        platform.recipes.reload()
        return platform.recipes.list()

    # --- runs ------------------------------------------------------------------

    @router.get("/runs", response_model=list[Run])
    async def list_runs() -> list[Run]:
        return platform.runs.list()

    @router.post("/runs", response_model=Run, status_code=status.HTTP_201_CREATED)
    async def start_run(body: RunCreate) -> Run:
        return await platform.runs.start(body.recipe, body.device_ids, body.params)

    @router.get("/runs/{run_id}", response_model=Run)
    async def get_run(run_id: str) -> Run:
        return platform.runs.get(run_id)

    @router.post("/runs/{run_id}/stop", response_model=Run)
    async def stop_run(run_id: str) -> Run:
        return await platform.runs.stop(run_id)

    @router.post("/runs/{run_id}/resume", response_model=Run)
    async def resume_run(run_id: str, body: ResumeRequest | None = None) -> Run:
        return await platform.runs.resume(run_id, body.device_id if body else None)

    @router.get("/finds", response_model=list[Find])
    async def list_finds(run_id: str | None = None) -> list[Find]:
        return platform.runs.finds(run_id)

    # --- history (from the store, survives restarts) ------------------------------

    @router.get("/history/runs", response_model=list[Run])
    async def history_runs(limit: int = Query(50, ge=1, le=1000)) -> list[Run]:
        return await store.runs(limit)

    @router.get("/history/finds", response_model=list[Find])
    async def history_finds(
        limit: int = Query(100, ge=1, le=1000), run_id: str | None = None
    ) -> list[Find]:
        return await store.finds(limit, run_id=run_id)

    @router.get("/history/sightings", response_model=list[Sighting])
    async def history_sightings(limit: int = Query(100, ge=1, le=1000)) -> list[Sighting]:
        return await store.sightings(limit)

    # --- live events -------------------------------------------------------------

    @router.websocket("/events")
    async def stream_events(websocket: WebSocket, kinds: str = "") -> None:
        """Every PlatformEvent as JSON; `?kinds=find,run` narrows the stream."""
        try:
            wanted = parse_event_kinds(kinds)
        except ValueError as error:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason=str(error)
            ) from error
        # Subscribe before accepting, so nothing published right after the handshake is lost.
        async with platform.bus.subscribe(wanted) as events:
            await websocket.accept()

            async def forward() -> None:
                async for event in events:
                    await websocket.send_text(event.model_dump_json(by_alias=True))

            forward_task = asyncio.create_task(forward())
            try:
                # Clients only listen; reading is how a disconnect is noticed.
                while (await websocket.receive())["type"] != "websocket.disconnect":
                    pass
            finally:
                forward_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await forward_task

    return router


def _error_detail(error: Exception) -> str:
    # str(KeyError("x")) is "'x'", so use the message itself.
    return str(error.args[0]) if isinstance(error, KeyError) and error.args else str(error)


def create_app(platform: Platform, settings: Settings, *, dashboard: bool = True) -> FastAPI:
    """Build the app. `dashboard=False` skips NiceGUI, which can be mounted once per process."""
    store = RunStore(
        settings.data_dir / "ccdroid.sqlite",
        max_log_lines=settings.store_max_log_lines,
        max_sightings=settings.store_max_sightings,
    )
    alerter = NtfyAlerter(settings, platform.runs)
    live_state = LiveState(platform)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            # Unwinds in reverse: platform.close, cancel consumers, unsubscribe, close store.
            await store.open()
            stack.push_async_callback(store.close)
            stack.push_async_callback(alerter.aclose)
            # Subscribe before platform.start() so events announced during start-up are kept.
            store_events = await stack.enter_async_context(platform.bus.subscribe())
            live_events = await stack.enter_async_context(platform.bus.subscribe())
            consumers = [
                asyncio.create_task(store.consume(store_events)),
                asyncio.create_task(live_state.consume(live_events)),
            ]
            if alerter.enabled:
                alert_events = await stack.enter_async_context(
                    platform.bus.subscribe({EventKind.FIND, EventKind.RUN})
                )
                consumers.append(asyncio.create_task(run_alerter(alerter, alert_events)))
            stack.push_async_callback(_cancel_all, consumers)
            await platform.start()
            stack.push_async_callback(platform.close)
            await live_state.load()
            consumers.append(asyncio.create_task(live_state.relist_devices_forever()))
            yield

    app = FastAPI(title="ccdroid", lifespan=lifespan)
    app.state.platform = platform
    app.state.store = store
    app.state.alerter = alerter
    app.state.live_state = live_state

    @app.exception_handler(KeyError)
    async def handle_key_error(_request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": _error_detail(error)})

    @app.exception_handler(ValueError)
    async def handle_value_error(_request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": _error_detail(error)})

    @app.get("/api/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        """Open without a token: it reveals only counts, and monitors can poll it."""
        return HealthResponse(
            devices=len(live_state.devices),
            active_runs=len(live_state.active_runs()),
            ntfy_enabled=alerter.enabled,
            auth_required=bool(settings.api_token),
        )

    app.include_router(build_api_router(platform, store, settings))

    if dashboard:
        # Imported here so API-only apps (and their tests) never load NiceGUI.
        from ccdroid.server.dashboard import mount_dashboard

        mount_dashboard(app, platform=platform, store=store, live_state=live_state,
                        settings=settings)
    return app


async def _cancel_all(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def serve(platform: Platform, settings: Settings, *, log_level: str = "info") -> None:
    """Run the API and dashboard with uvicorn on settings.host:settings.port (blocks)."""
    import uvicorn

    uvicorn.run(
        create_app(platform, settings), host=settings.host, port=settings.port, log_level=log_level
    )
