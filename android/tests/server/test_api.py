from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ccdroid.config import Settings
from ccdroid.models import EventKind
from ccdroid.server.app import create_app
from tests.fakes import FakePlatform
from tests.server.conftest import wait_until

PATROL_PARAMS = {"route": "loop1", "targets": ["shiny Latias"]}


def start_patrol(client: TestClient, device_ids: list[str] | None = None) -> dict:
    response = client.post(
        "/api/runs",
        json={"recipe": "patrol", "device_ids": device_ids or ["bs1"], "params": PATROL_PARAMS},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_lifespan_starts_and_closes_the_platform(platform: FakePlatform, settings: Settings):
    with TestClient(create_app(platform, settings, dashboard=False)):
        assert platform.started
        assert not platform.closed
    assert platform.closed
    assert (settings.data_dir / "ccdroid.sqlite").exists()


def test_lifespan_with_ntfy_enabled_starts_and_stops_cleanly(
    platform: FakePlatform, settings: Settings
):
    # .invalid never resolves, so the control listener just logs and retries until shutdown.
    settings.ntfy.server = "http://ntfy.invalid"
    settings.ntfy.topic = "pgo-alerts"
    with TestClient(create_app(platform, settings, dashboard=False)) as test_client:
        assert test_client.get("/api/health").json()["ntfy_enabled"] is True
    assert platform.closed


def test_health(client: TestClient):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "devices": 2,
        "active_runs": 0,
        "ntfy_enabled": False,
        "auth_required": False,
    }


# --- devices -----------------------------------------------------------------------


def test_list_devices(client: TestClient):
    devices = client.get("/api/devices").json()
    assert [device["id"] for device in devices] == ["bs1", "pixel"]
    assert devices[1]["state"] == "needs_setup"


def test_add_and_remove_device(client: TestClient):
    body = {"id": "bs2", "serial": "127.0.0.1:5565", "kind": "bluestacks_air", "label": "BS 2"}
    response = client.post("/api/devices", json=body)
    assert response.status_code == 201
    assert response.json()["state"] == "ready"
    assert "bs2" in [device["id"] for device in client.get("/api/devices").json()]

    assert client.delete("/api/devices/bs2").status_code == 204
    assert "bs2" not in [device["id"] for device in client.get("/api/devices").json()]


def test_add_duplicate_device_is_422(client: TestClient):
    body = {"id": "bs1", "serial": "127.0.0.1:5565", "kind": "bluestacks_air"}
    response = client.post("/api/devices", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "a device called bs1 already exists"}


@pytest.mark.parametrize(
    "body",
    [
        {"id": "bs2", "serial": "127.0.0.1:5565", "kind": "iphone"},
        {"id": "has space", "serial": "127.0.0.1:5565", "kind": "bluestacks_air"},
        {"id": "bs2", "kind": "bluestacks_air"},
    ],
)
def test_add_device_validates_body(client: TestClient, body: dict):
    assert client.post("/api/devices", json=body).status_code == 422


def test_unknown_device_is_404(client: TestClient):
    response = client.delete("/api/devices/nope")
    assert response.status_code == 404
    assert response.json() == {"detail": "no device called nope"}
    assert client.post("/api/devices/nope/refresh").status_code == 404


def test_refresh_device(client: TestClient):
    response = client.post("/api/devices/bs1/refresh")
    assert response.status_code == 200
    assert response.json()["id"] == "bs1"


def test_fix_check(client: TestClient):
    response = client.post("/api/devices/pixel/fix/bridge")
    assert response.status_code == 200
    device = response.json()
    assert device["state"] == "ready"
    assert all(check["ok"] for check in device["checks"])


def test_fix_unknown_or_unfixable_check(client: TestClient):
    assert client.post("/api/devices/pixel/fix/nope").status_code == 404
    response = client.post("/api/devices/pixel/fix/root")
    assert response.status_code == 422
    assert "cannot be fixed" in response.json()["detail"]


def test_teleport(client: TestClient):
    response = client.post("/api/devices/bs1/teleport", json={"lat": 35.6895, "lon": 139.6917})
    assert response.status_code == 204
    bs1 = client.get("/api/devices").json()[0]
    assert bs1["location"] == {"lat": 35.6895, "lon": 139.6917}


def test_teleport_rejects_out_of_range(client: TestClient):
    response = client.post("/api/devices/bs1/teleport", json={"lat": 95, "lon": 0})
    assert response.status_code == 422


# --- recipes -----------------------------------------------------------------------


def test_recipes(client: TestClient, platform: FakePlatform):
    recipes = client.get("/api/recipes").json()
    assert [recipe["name"] for recipe in recipes] == ["patrol", "spawn_scan"]
    assert recipes[0]["params"][1]["type"] == "targets"

    response = client.post("/api/recipes/reload")
    assert response.status_code == 200
    assert platform.fake_recipes.reload_count == 1


# --- runs ----------------------------------------------------------------------------


def test_start_get_list_and_stop_run(client: TestClient):
    run = start_patrol(client)
    assert run["state"] == "running"
    assert client.get(f"/api/runs/{run['id']}").json()["id"] == run["id"]
    assert [item["id"] for item in client.get("/api/runs").json()] == [run["id"]]
    assert client.get("/api/devices").json()[0]["state"] == "busy"

    stopped = client.post(f"/api/runs/{run['id']}/stop").json()
    assert stopped["state"] == "stopped"
    assert client.get("/api/devices").json()[0]["state"] == "ready"


def test_start_run_errors(client: TestClient):
    unknown_recipe = {"recipe": "nope", "device_ids": ["bs1"], "params": {}}
    assert client.post("/api/runs", json=unknown_recipe).status_code == 404
    not_ready = {"recipe": "patrol", "device_ids": ["pixel"], "params": PATROL_PARAMS}
    response = client.post("/api/runs", json=not_ready)
    assert response.status_code == 422
    assert response.json() == {"detail": "pixel is not ready"}
    no_devices = {"recipe": "patrol", "device_ids": [], "params": PATROL_PARAMS}
    assert client.post("/api/runs", json=no_devices).status_code == 422
    assert client.get("/api/runs/nope").status_code == 404


def test_find_then_resume_one_device(client: TestClient, platform: FakePlatform):
    run = start_patrol(client)
    client.portal.call(  # type: ignore[union-attr]
        lambda: platform.emit_sighting("bs1", run_id=run["id"], rule="shiny Latias")
    )
    assert client.get(f"/api/runs/{run['id']}").json()["device_states"] == {"bs1": "paused"}
    finds = client.get("/api/finds", params={"run_id": run["id"]}).json()
    assert len(finds) == 1
    assert finds[0]["rule"] == "shiny Latias"
    assert finds[0]["held"] is True

    resumed = client.post(f"/api/runs/{run['id']}/resume", json={"device_id": "bs1"}).json()
    assert resumed["state"] == "running"
    assert resumed["device_states"] == {"bs1": "running"}
    assert client.get("/api/finds", params={"run_id": "other"}).json() == []


def test_resume_without_body_resumes_all(client: TestClient):
    run = start_patrol(client)
    response = client.post(f"/api/runs/{run['id']}/resume")
    assert response.status_code == 200
    assert response.json()["state"] == "running"


def test_resume_errors(client: TestClient):
    assert client.post("/api/runs/nope/resume").status_code == 404
    run = start_patrol(client)
    response = client.post(f"/api/runs/{run['id']}/resume", json={"device_id": "pixel"})
    assert response.status_code == 404
    client.post(f"/api/runs/{run['id']}/stop")
    assert client.post(f"/api/runs/{run['id']}/resume").status_code == 422


# --- history -------------------------------------------------------------------------


def test_history_endpoints_read_the_store(client: TestClient, platform: FakePlatform):
    run = start_patrol(client)
    client.portal.call(  # type: ignore[union-attr]
        lambda: platform.emit_sighting("bs1", run_id=run["id"], rule="shiny Latias")
    )
    client.portal.call(  # type: ignore[union-attr]
        lambda: platform.emit_sighting("bs1", name="Pidgey", species_id=16, shiny=False)
    )
    wait_until(lambda: len(client.get("/api/history/sightings").json()) == 2)

    history_runs = client.get("/api/history/runs").json()
    assert [item["id"] for item in history_runs] == [run["id"]]
    assert history_runs[0]["state"] == "paused"  # the latest RUN event wins
    history_finds = client.get("/api/history/finds").json()
    assert history_finds[0]["sighting"]["name"] == "Latias"
    sightings = client.get("/api/history/sightings", params={"limit": 1}).json()
    assert [item["name"] for item in sightings] == ["Pidgey"]
    assert client.get("/api/history/sightings", params={"limit": 0}).status_code == 422


# --- events WebSocket ------------------------------------------------------------------


def test_events_websocket_streams_platform_events(client: TestClient):
    with client.websocket_connect("/api/events") as websocket:
        client.post("/api/devices/bs1/teleport", json={"lat": 1.5, "lon": 2.5})
        event = json.loads(websocket.receive_text())
    assert event["kind"] == "device"
    assert event["payload"]["id"] == "bs1"
    assert event["payload"]["location"] == {"lat": 1.5, "lon": 2.5}


def test_events_websocket_filters_by_kind(client: TestClient, platform: FakePlatform):
    with client.websocket_connect("/api/events?kinds=find") as websocket:
        run = start_patrol(client)  # publishes DEVICE and RUN events, which are filtered out
        client.portal.call(  # type: ignore[union-attr]
            lambda: platform.emit_sighting("bs1", run_id=run["id"], rule="shiny Latias")
        )
        event = json.loads(websocket.receive_text())
    assert event["kind"] == EventKind.FIND.value
    assert event["payload"]["sighting"]["def"] == 15  # aliases are kept on the wire


def test_events_websocket_rejects_unknown_kind(client: TestClient):
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/events?kinds=nope") as websocket,
    ):
        websocket.receive_text()


# --- auth ------------------------------------------------------------------------------


@pytest.fixture
def secured_client(platform: FakePlatform, settings: Settings):
    settings.api_token = "s3cret"
    with TestClient(create_app(platform, settings, dashboard=False)) as test_client:
        yield test_client


def test_token_is_required_when_set(secured_client: TestClient):
    response = secured_client.get("/api/devices")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    bad = secured_client.get("/api/devices", headers={"Authorization": "Bearer wrong"})
    assert bad.status_code == 401


def test_token_in_header_or_query(secured_client: TestClient):
    header = {"Authorization": "Bearer s3cret"}
    assert secured_client.get("/api/devices", headers=header).status_code == 200
    assert secured_client.get("/api/devices", params={"token": "s3cret"}).status_code == 200


def test_health_stays_open_and_reports_auth(secured_client: TestClient):
    response = secured_client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["auth_required"] is True


def test_websocket_needs_token(secured_client: TestClient):
    with pytest.raises(WebSocketDisconnect), secured_client.websocket_connect("/api/events") as ws:
        ws.receive_text()
    with secured_client.websocket_connect("/api/events?token=s3cret") as websocket:
        secured_client.post(
            "/api/devices/bs1/teleport",
            json={"lat": 1, "lon": 2},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert json.loads(websocket.receive_text())["kind"] == "device"
