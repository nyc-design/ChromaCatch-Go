from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ccdroid.alerts.ntfy import (
    PRIORITY_LOW,
    PRIORITY_URGENT,
    ControlCommand,
    NtfyAlerter,
    parse_control_command,
)
from ccdroid.config import NtfySettings, Settings
from ccdroid.models import EventKind, Find, PlatformEvent, Run, RunState
from ccdroid.server.formatting import despawn_summary, find_title, google_maps_url
from tests.fakes import FakePlatform


class RecordingTransport:
    """An httpx MockTransport handler that records requests and answers from a script."""

    def __init__(self, statuses: list[int] | None = None, stream_body: str = "") -> None:
        self.requests: list[httpx.Request] = []
        self.statuses = statuses or []
        self.stream_body = stream_body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, content=self.stream_body.encode())
        status = self.statuses.pop(0) if self.statuses else 200
        return httpx.Response(status, json={})

    def published(self) -> list[dict]:
        posts = [request for request in self.requests if request.method == "POST"]
        return [json.loads(request.content) for request in posts]


def make_settings(topic: str = "pgo-alerts", api_token: str = "") -> Settings:
    return Settings(
        ntfy=NtfySettings(server="https://ntfy.example/", topic=topic),
        public_url="http://mac.tailnet:8790/",
        api_token=api_token,
    )


def make_alerter(
    platform: FakePlatform, transport: RecordingTransport, settings: Settings | None = None
) -> NtfyAlerter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    return NtfyAlerter(
        settings or make_settings(), platform.runs, client=client, retry_delays=(0, 0)
    )


async def held_find(platform: FakePlatform) -> tuple[Run, Find]:
    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["shiny Latias"]})
    find = platform.emit_sighting("bs1", run_id=run.id, rule="shiny Latias")
    assert find is not None
    return run, find


# --- outgoing ----------------------------------------------------------------------


async def test_find_payload_and_actions():
    platform = FakePlatform()
    transport = RecordingTransport()
    alerter = make_alerter(platform, transport)
    run, find = await held_find(platform)

    alerter.handle(PlatformEvent(kind=EventKind.FIND, payload=find))
    await alerter.drain()

    [message] = transport.published()
    assert transport.requests[0].url == "https://ntfy.example/"
    assert message["topic"] == "pgo-alerts"
    assert message["title"] == "Shiny Latias on bs1"
    assert message["priority"] == PRIORITY_URGENT
    assert message["tags"] == ["sparkles"]
    assert message["click"] == "http://mac.tailnet:8790/"
    body = message["message"]
    assert "IV 98% (15/15/14) L30" in body
    assert "Rule: shiny Latias" in body
    assert "At 40.758896,-73.985130" in body
    assert "Despawns " in body
    assert f"Run {run.id} (held, waiting for Resume)" in body

    maps, direct, control = message["actions"]
    assert maps == {
        "action": "view",
        "label": "Open in Maps",
        "url": google_maps_url(find.sighting.location),
    }
    assert direct["action"] == "http"
    assert direct["label"] == "Resume"
    assert direct["url"] == f"http://mac.tailnet:8790/api/runs/{run.id}/resume"
    assert direct["method"] == "POST"
    assert json.loads(direct["body"]) == {"device_id": "bs1"}
    assert direct["clear"] is True
    assert control["label"] == "Resume via ntfy"
    assert control["url"] == "https://ntfy.example/pgo-alerts-ctl"
    assert control["body"] == f"resume {run.id} bs1"
    await alerter.aclose()


async def test_with_api_token_only_the_control_resume_is_offered():
    platform = FakePlatform()
    transport = RecordingTransport()
    alerter = make_alerter(platform, transport, make_settings(api_token="secret"))
    _, find = await held_find(platform)
    [_, resume] = alerter.find_message(find).actions
    assert resume.label == "Resume"
    assert resume.url == "https://ntfy.example/pgo-alerts-ctl"
    assert "secret" not in alerter.find_message(find).model_dump_json()


async def test_find_that_is_not_held_has_no_resume():
    platform = FakePlatform()
    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["x"]})
    find = platform.emit_sighting("bs1", run_id=run.id, rule="hundo", hold=False)
    assert find is not None
    alerter = make_alerter(platform, RecordingTransport())
    message = alerter.find_message(find)
    assert [action.label for action in message.actions] == ["Open in Maps"]
    assert "(not held)" in message.message


async def test_a_republished_find_alerts_once():
    platform = FakePlatform()
    transport = RecordingTransport()
    alerter = make_alerter(platform, transport)
    _, find = await held_find(platform)
    for _ in range(2):
        alerter.handle(PlatformEvent(kind=EventKind.FIND, payload=find))
    await alerter.drain()
    assert len(transport.published()) == 1


async def test_failed_run_alerts_once():
    platform = FakePlatform()
    transport = RecordingTransport()
    alerter = make_alerter(platform, transport)
    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["x"]})
    alerter.handle(PlatformEvent(kind=EventKind.RUN, payload=run))  # running: no alert
    failed = platform.fake_runs.fail(run.id, "game crashed")
    alerter.handle(PlatformEvent(kind=EventKind.RUN, payload=failed))
    alerter.handle(PlatformEvent(kind=EventKind.RUN, payload=failed))
    await alerter.drain()
    [message] = transport.published()
    assert message["title"] == "Run patrol failed on bs1"
    assert message["message"] == f"Run {run.id}: game crashed"
    assert message["tags"] == ["warning"]
    assert failed.state == RunState.FAILED


async def test_disabled_without_topic():
    platform = FakePlatform()
    transport = RecordingTransport()
    alerter = make_alerter(platform, transport, make_settings(topic=""))
    _, find = await held_find(platform)
    assert not alerter.enabled
    alerter.handle(PlatformEvent(kind=EventKind.FIND, payload=find))
    await alerter.drain()
    assert transport.requests == []


async def test_publish_retries_server_errors_then_succeeds():
    platform = FakePlatform()
    transport = RecordingTransport(statuses=[503, 200])
    alerter = make_alerter(platform, transport)
    assert await alerter.publish(alerter.confirmation_message("t", "m")) is True
    assert len(transport.requests) == 2


async def test_publish_gives_up_after_retries_and_on_client_errors():
    platform = FakePlatform()
    failing = RecordingTransport(statuses=[500, 500, 500])
    alerter = make_alerter(platform, failing)
    assert await alerter.publish(alerter.confirmation_message("t", "m")) is False
    assert len(failing.requests) == 3  # one try plus two retries

    rejected = RecordingTransport(statuses=[400])
    alerter = make_alerter(platform, rejected)
    assert await alerter.publish(alerter.confirmation_message("t", "m")) is False
    assert len(rejected.requests) == 1


async def test_publish_survives_network_errors():
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
    alerter = NtfyAlerter(make_settings(), FakePlatform().runs, client=client, retry_delays=(0,))
    assert await alerter.publish(alerter.confirmation_message("t", "m")) is False


# --- incoming control topic ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resume abc123 bs2", ControlCommand("abc123", "bs2")),
        ("Resume abc123", ControlCommand("abc123", None)),
        ("r abc123 bs2", ControlCommand("abc123", "bs2")),
        ("resume", None),
        ("pause abc123", None),
        ("", None),
    ],
)
def test_parse_control_command(text: str, expected: ControlCommand | None):
    assert parse_control_command(text) == expected


async def test_control_stream_resumes_the_run_and_confirms():
    platform = FakePlatform()
    run, _ = await held_find(platform)
    stream = "\n".join(
        json.dumps(line)
        for line in [
            {"id": "o1", "event": "open", "topic": "pgo-alerts-ctl"},
            {"id": "k1", "event": "keepalive"},
            {"id": "m1", "event": "message", "message": "hello"},
            {"id": "m2", "event": "message", "message": f"resume {run.id} bs1"},
        ]
    )
    transport = RecordingTransport(stream_body=stream)
    alerter = make_alerter(platform, transport)

    last_id = await alerter.read_control_stream()
    await alerter.drain()

    assert last_id == "m2"
    assert transport.requests[0].url == "https://ntfy.example/pgo-alerts-ctl/json"
    assert platform.runs.get(run.id).device_states == {"bs1": RunState.RUNNING}
    [confirmation] = transport.published()
    assert confirmation["title"] == "Resumed bs1"
    assert confirmation["priority"] == PRIORITY_LOW
    assert confirmation["tags"] == ["white_check_mark"]


async def test_control_stream_reconnects_from_the_last_message():
    transport = RecordingTransport(stream_body="")
    alerter = make_alerter(FakePlatform(), transport)
    assert await alerter.read_control_stream(since="m7") == "m7"
    assert transport.requests[0].url.params["since"] == "m7"


async def test_control_command_for_an_unknown_run_is_reported():
    transport = RecordingTransport()
    alerter = make_alerter(FakePlatform(), transport)
    await alerter.handle_control_text("resume nope")
    await alerter.drain()
    [confirmation] = transport.published()
    assert confirmation["title"] == "Nothing resumed"
    assert confirmation["message"] == "no run called nope"


# --- formatting --------------------------------------------------------------------------


async def test_find_title_lists_traits():
    platform = FakePlatform()
    run = await platform.runs.start("patrol", ["bs1"], {"route": "r", "targets": ["x"]})
    find = platform.emit_sighting("bs1", ivs=(15, 15, 15), run_id=run.id, rule="hundo")
    assert find is not None
    assert find_title(find) == "Shiny Hundo Latias on bs1"


def test_despawn_summary():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert despawn_summary(None, now) == ""
    assert despawn_summary(now + timedelta(minutes=12, seconds=5), now) == (
        "despawns 12:12 UTC (12 min left)"
    )
    assert despawn_summary(now - timedelta(minutes=1), now) == "despawned at 11:59 UTC"
    naive = datetime(2026, 1, 1, 12, 5)
    assert despawn_summary(naive, now) == "despawns 12:05 UTC (5 min left)"
