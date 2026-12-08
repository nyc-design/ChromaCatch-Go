from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from core_fakes import FakeAdb, FakeBridgeServer, sighting_fields

from ccdroid.bridge.client import (
    CONNECTION_EVENT,
    AdbForwardEndpoint,
    BridgeClient,
    BridgeDisconnected,
    BridgeError,
    BridgeEvent,
    BridgeMode,
    catch_result_from_event,
    scanner_mask,
    sighting_from_event,
)
from ccdroid.models import LatLon


def make_client(server: FakeBridgeServer) -> BridgeClient:
    return BridgeClient(server.endpoint, name="bs1", reconnect_delays_s=(0.01,))


async def test_request_response_and_typed_status(bridge_server: FakeBridgeServer) -> None:
    client = make_client(bridge_server)
    try:
        hello = await client.wait_connected(2)
        assert hello.app_version == "2.8.18-bridge.2"
        status = await client.status()
        assert status.running is False and status.account == "ab_cd"
        assert await client.ping()
        await client.mode_start("enhancer")
        await client.scanner_set(["shiny", "hundo"], restart=True)
        assert bridge_server.commands("mode.start")[0]["args"] == {"mode": 5}
        assert bridge_server.commands("scanner.set")[0]["args"] == {
            "enabled": True,
            "restart": True,
            "filters": 3,
        }
    finally:
        await client.close()


async def test_error_reply_raises_bridge_error(bridge_server: FakeBridgeServer) -> None:
    bridge_server.errors["mode.start"] = ("already_running", "Enhancer runs")
    client = make_client(bridge_server)
    try:
        with pytest.raises(BridgeError) as raised:
            await client.mode_start(5)
        assert raised.value.code == "already_running"
    finally:
        await client.close()


async def test_events_are_delivered_to_every_stream(bridge_server: FakeBridgeServer) -> None:
    client = make_client(bridge_server)
    try:
        with client.event_stream() as first, client.event_stream() as second:
            await client.wait_connected(2)
            assert (await first.queue.get()).name == CONNECTION_EVENT
            await second.queue.get()
            await bridge_server.emit("status", state="running", mode=5)
            event = await asyncio.wait_for(first.__anext__(), 2)
            assert event.name == "status" and event.get("mode") == 5 and event.seq == 1
            assert (await asyncio.wait_for(second.__anext__(), 2)).name == "status"
    finally:
        await client.close()


async def test_reconnects_and_fails_pending_calls(bridge_server: FakeBridgeServer) -> None:
    never_replies: asyncio.Future[dict[str, object]] = asyncio.Future()
    bridge_server.handlers["slow"] = lambda args: never_replies
    client = make_client(bridge_server)
    try:
        await client.wait_connected(2)
        await client.subscribe(["sighting"])
        slow_call = asyncio.create_task(client.call("slow"))
        await bridge_server.wait_for_command("slow")
        await bridge_server.drop_clients()
        with pytest.raises(BridgeDisconnected):
            await slow_call
        # The client comes back on its own and re-applies the subscription.
        await bridge_server.wait_for_command("subscribe", count=2)
        assert bridge_server.connections == 2
        assert (await client.status()).running is False
    finally:
        never_replies.cancel()
        await client.close()


async def test_stream_ends_on_disconnect_only_when_asked(bridge_server: FakeBridgeServer) -> None:
    client = make_client(bridge_server)
    try:
        await client.wait_connected(2)
        with (
            client.event_stream(end_on_disconnect=True) as ending,
            client.event_stream() as lasting,
        ):
            await bridge_server.drop_clients()
            with pytest.raises(BridgeDisconnected):
                await asyncio.wait_for(ending.__anext__(), 2)
            # The default stream carries on: it reports the drop and the reconnect.
            dropped = await asyncio.wait_for(lasting.__anext__(), 2)
            assert dropped.name == CONNECTION_EVENT and dropped.get("connected") is False
            restored = await asyncio.wait_for(lasting.__anext__(), 2)
            assert restored.get("connected") is True
    finally:
        await client.close()


async def test_adb_forward_endpoint_forwards_to_the_abstract_socket() -> None:
    adb = FakeAdb()
    endpoint = AdbForwardEndpoint(adb, local_port=47811)
    assert await endpoint() == ("127.0.0.1", 47811)
    await endpoint.close()
    assert adb.commands == [
        ("forward", "tcp:47811", "localabstract:silph.bridge"),
        ("forward", "--remove", "tcp:47811"),
    ]


def test_sighting_is_normalised() -> None:
    sighting = sighting_from_event("bs1", BridgeEvent("sighting", sighting_fields(), ts=1))
    assert sighting is not None
    assert sighting.encounter_id == "18446744073709551615"
    assert (sighting.atk, sighting.defense, sighting.sta, sighting.iv) == (15, 14, 15, 98)
    assert sighting.level == 25
    assert sighting.traits == ["shiny", "legendary"]
    assert sighting.location == LatLon(lat=40.7585, lon=-73.9855)
    assert sighting.despawn_at == datetime(2025, 12, 7, 23, 36, 40, tzinfo=UTC)
    assert sighting.matched_filter


def test_scan_is_normalised_as_an_unfiltered_sighting() -> None:
    sighting = sighting_from_event("bs1", BridgeEvent("scan", sighting_fields(), ts=1))
    assert sighting is not None
    assert sighting.name == "Latias" and not sighting.matched_filter


def test_sighting_tolerates_missing_optional_fields() -> None:
    fields = {"encounter_id": "7", "species_id": 16, "traits": 1, "atk": 1, "def": 2, "sta": 3}
    fallback = LatLon(lat=1.0, lon=2.0)
    sighting = sighting_from_event("bs1", BridgeEvent("sighting", fields), fallback)
    assert sighting is not None
    assert sighting.name == "#16" and sighting.shiny and sighting.location == fallback
    assert sighting.iv == 13 and sighting.despawn_at is None
    assert sighting_from_event("bs1", BridgeEvent("sighting", {"species_id": 1})) is None


def test_catch_result_is_normalised() -> None:
    event = BridgeEvent("catch_result", {"result": "caught", "encounter_id": "9", "shiny": True})
    result = catch_result_from_event("bs1", event)
    assert result is not None and result.outcome == "caught" and result.shiny is True
    assert catch_result_from_event("bs1", BridgeEvent("catch_result", {"result": "?"})) is None


def test_scanner_mask_and_mode_parsing() -> None:
    assert scanner_mask("shiny, xxl xxs") == 1 | 16 | 32
    assert scanner_mask(["hundo"]) == 2
    with pytest.raises(ValueError):
        scanner_mask("sparkly")
    with pytest.raises(ValueError):
        scanner_mask([])
    assert BridgeMode.parse("Auto Raid") is BridgeMode.AUTO_RAID
    assert BridgeMode.parse("7") is BridgeMode.AUTO_HUNTING
