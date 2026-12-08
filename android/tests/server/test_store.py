from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ccdroid.bus import EventBus
from ccdroid.models import (
    CatchResult,
    EventKind,
    Find,
    LatLon,
    LogLine,
    PlatformEvent,
    Run,
    RunState,
    Sighting,
)
from ccdroid.store import RunStore


def make_sighting(encounter_id: str = "enc1", name: str = "Latias") -> Sighting:
    return Sighting.model_validate(
        {
            "device_id": "bs1",
            "encounter_id": encounter_id,
            "species_id": 380,
            "name": name,
            "atk": 15,
            "def": 15,
            "sta": 14,
            "iv": 98,
            "shiny": True,
            "location": {"lat": 40.75, "lon": -73.98},
        }
    )


def event(payload) -> PlatformEvent:
    kinds = {
        Run: EventKind.RUN,
        Find: EventKind.FIND,
        Sighting: EventKind.SIGHTING,
        CatchResult: EventKind.CATCH,
        LogLine: EventKind.LOG,
    }
    return PlatformEvent(kind=kinds[type(payload)], payload=payload)


@pytest.fixture
async def store(tmp_path: Path):
    run_store = RunStore(tmp_path / "ccdroid.sqlite", max_log_lines=3, max_sightings=2)
    await run_store.open()
    yield run_store
    await run_store.close()


async def test_round_trip_survives_reopen(tmp_path: Path):
    path = tmp_path / "ccdroid.sqlite"
    first = RunStore(path)
    await first.open()
    run = Run(id="r1", recipe="patrol", device_ids=["bs1"], params={"route": "loop1"})
    sighting = make_sighting()
    find = Find(id="f1", run_id="r1", device_id="bs1", rule="shiny Latias", sighting=sighting)
    for payload in (
        run,
        sighting,
        find,
        CatchResult(device_id="bs1", encounter_id="enc1", outcome="caught"),
        LogLine(message="hello", device_id="bs1"),
    ):
        await first.record(event(payload))
    await first.close()

    second = RunStore(path)
    await second.open()
    assert await second.runs() == [run]
    assert await second.finds() == [find]
    assert await second.finds(run_id="other") == []
    assert await second.sightings() == [sighting]
    assert [result.outcome for result in await second.catches()] == ["caught"]
    assert [stored.line.message for stored in await second.log_lines()] == ["hello"]
    await second.close()


async def test_run_is_upserted_with_its_latest_state(store: RunStore):
    run = Run(id="r1", recipe="patrol", device_ids=["bs1"], params={})
    await store.record(event(run))
    run.state = RunState.PAUSED
    run.current_step = {"bs1": "holding"}
    await store.record(event(run))
    assert [(item.id, item.state) for item in await store.runs()] == [("r1", RunState.PAUSED)]
    assert (await store.runs())[0].current_step == {"bs1": "holding"}


async def test_republished_find_is_updated_not_duplicated(store: RunStore):
    find = Find(
        id="f1", run_id="r1", device_id="bs1", rule="shiny", sighting=make_sighting(), held=True
    )
    await store.record(event(find))
    find.held = False
    await store.record(event(find))
    finds = await store.finds()
    assert len(finds) == 1
    assert finds[0].held is False


async def test_duplicate_sighting_is_kept_once(store: RunStore):
    await store.record(event(make_sighting("enc1")))
    await store.record(event(make_sighting("enc1")))
    assert len(await store.sightings()) == 1


async def test_prune_caps_logs_and_sightings(store: RunStore):
    for index in range(5):
        await store.record(event(LogLine(message=f"line {index}")))
        await store.record(event(make_sighting(f"enc{index}", name=f"Mon{index}")))
    await store.prune()
    assert [stored.line.message for stored in await store.log_lines()] == [
        "line 2",
        "line 3",
        "line 4",
    ]
    assert [sighting.name for sighting in await store.sightings()] == ["Mon4", "Mon3"]


async def test_consume_persists_bus_events(store: RunStore):
    bus = EventBus()
    async with bus.subscribe() as events:
        consumer = asyncio.create_task(store.consume(events))
        bus.publish(event(make_sighting("enc9", name="Eevee")))
        bus.publish(event(LogLine(message="saw Eevee", device_id="bs1")))
        for _ in range(100):
            if await store.log_lines():
                break
            await asyncio.sleep(0.01)
        consumer.cancel()
    assert [sighting.name for sighting in await store.sightings()] == ["Eevee"]
    assert (await store.log_lines())[0].line.device_id == "bs1"


async def test_location_and_alias_survive(store: RunStore):
    sighting = make_sighting()
    await store.record(event(sighting))
    stored = (await store.sightings())[0]
    assert stored.location == LatLon(lat=40.75, lon=-73.98)
    assert stored.defense == 15


async def test_using_a_closed_store_raises(tmp_path: Path):
    run_store = RunStore(tmp_path / "x.sqlite")
    with pytest.raises(RuntimeError):
        await run_store.runs()
