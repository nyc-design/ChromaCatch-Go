"""SQLite history of runs, finds, sightings, catch results and log lines.

The store subscribes to the event bus and keeps what the dashboard's History tab
and the /api/history endpoints show after a restart. sqlite3 is blocking, so
every call runs in a worker thread through asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from ccdroid.models import CatchResult, Find, LogLine, PlatformEvent, Run, Sighting, utc_now

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    recipe TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS finds (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS finds_by_run ON finds (run_id);
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    encounter_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    data TEXT NOT NULL,
    UNIQUE (device_id, encounter_id)
);
CREATE TABLE IF NOT EXISTS catches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    encounter_id TEXT NOT NULL,
    at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    data TEXT NOT NULL
);
"""

# Pruning after every insert would cost a DELETE per scanner hit, so prune every N inserts.
PRUNE_EVERY = 200


class StoredLogLine(BaseModel):
    """A LogLine with the time the bus announced it."""

    at: datetime = Field(default_factory=utc_now)
    line: LogLine


class RunStore:
    def __init__(
        self, path: Path, *, max_log_lines: int = 5000, max_sightings: int = 50000
    ) -> None:
        self.path = path
        self.max_log_lines = max_log_lines
        self.max_sightings = max_sightings
        self._connection: sqlite3.Connection | None = None
        # One connection shared by worker threads; the lock serialises them.
        self._lock = threading.Lock()
        self._inserts_since_prune = 0

    # --- lifecycle -----------------------------------------------------------

    async def open(self) -> None:
        await asyncio.to_thread(self._open_sync)

    def _open_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, check_same_thread=False)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)
        self._connection = connection

    async def close(self) -> None:
        if self._connection is not None:
            connection, self._connection = self._connection, None
            await asyncio.to_thread(connection.close)

    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("RunStore.open() has not been called")
        return self._connection

    # --- writing -------------------------------------------------------------

    async def consume(self, events: AsyncIterator[PlatformEvent]) -> None:
        """Persist every event from a bus subscription until cancelled."""
        async for event in events:
            try:
                await self.record(event)
            except sqlite3.Error:
                logger.exception("could not store %s event", event.kind)

    async def record(self, event: PlatformEvent) -> None:
        await asyncio.to_thread(self._record_sync, event)

    def _record_sync(self, event: PlatformEvent) -> None:
        payload = event.payload
        with self._lock, self._db() as db:
            match payload:
                case Run():
                    db.execute(
                        "INSERT INTO runs (id, recipe, state, started_at, data) VALUES (?,?,?,?,?)"
                        " ON CONFLICT (id) DO UPDATE SET state=excluded.state, data=excluded.data",
                        (
                            payload.id,
                            payload.recipe,
                            payload.state.value,
                            payload.started_at.isoformat(),
                            payload.model_dump_json(),
                        ),
                    )
                case Find():
                    db.execute(
                        "INSERT INTO finds (id, run_id, device_id, seen_at, data)"
                        " VALUES (?,?,?,?,?) ON CONFLICT (id) DO UPDATE SET data=excluded.data",
                        (
                            payload.id,
                            payload.run_id,
                            payload.device_id,
                            payload.sighting.seen_at.isoformat(),
                            payload.model_dump_json(by_alias=True),
                        ),
                    )
                case Sighting():
                    # The scanner can report one encounter more than once; keep the first.
                    db.execute(
                        "INSERT OR IGNORE INTO sightings (device_id, encounter_id, seen_at, data)"
                        " VALUES (?,?,?,?)",
                        (
                            payload.device_id,
                            payload.encounter_id,
                            payload.seen_at.isoformat(),
                            payload.model_dump_json(by_alias=True),
                        ),
                    )
                    self._maybe_prune(db)
                case CatchResult():
                    db.execute(
                        "INSERT INTO catches (device_id, encounter_id, at, data) VALUES (?,?,?,?)",
                        (
                            payload.device_id,
                            payload.encounter_id,
                            payload.at.isoformat(),
                            payload.model_dump_json(),
                        ),
                    )
                case LogLine():
                    stored = StoredLogLine(at=event.at, line=payload)
                    db.execute(
                        "INSERT INTO log_lines (at, data) VALUES (?,?)",
                        (event.at.isoformat(), stored.model_dump_json()),
                    )
                    self._maybe_prune(db)
                case _:
                    pass  # Device events are live state, not history.

    def _maybe_prune(self, db: sqlite3.Connection) -> None:
        self._inserts_since_prune += 1
        if self._inserts_since_prune < PRUNE_EVERY:
            return
        self._inserts_since_prune = 0
        self._prune(db)

    def _prune(self, db: sqlite3.Connection) -> None:
        for table, keep in (("log_lines", self.max_log_lines), ("sightings", self.max_sightings)):
            db.execute(
                f"DELETE FROM {table} WHERE id <= (SELECT MAX(id) FROM {table}) - ?",  # noqa: S608
                (keep,),
            )

    async def prune(self) -> None:
        """Apply the caps now (normally done every PRUNE_EVERY inserts)."""

        def prune_sync() -> None:
            with self._lock, self._db() as db:
                self._prune(db)

        await asyncio.to_thread(prune_sync)

    # --- reading -------------------------------------------------------------

    def _rows(self, sql: str, parameters: tuple[object, ...]) -> list[str]:
        with self._lock:
            return [row[0] for row in self._db().execute(sql, parameters).fetchall()]

    async def runs(self, limit: int = 50) -> list[Run]:
        rows = await asyncio.to_thread(
            self._rows, "SELECT data FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        )
        return [Run.model_validate_json(row) for row in rows]

    async def finds(self, limit: int = 100, run_id: str | None = None) -> list[Find]:
        if run_id is None:
            sql, parameters = "SELECT data FROM finds ORDER BY seen_at DESC LIMIT ?", (limit,)
        else:
            sql = "SELECT data FROM finds WHERE run_id = ? ORDER BY seen_at DESC LIMIT ?"
            parameters = (run_id, limit)
        rows = await asyncio.to_thread(self._rows, sql, parameters)
        return [Find.model_validate_json(row) for row in rows]

    async def sightings(self, limit: int = 100) -> list[Sighting]:
        rows = await asyncio.to_thread(
            self._rows, "SELECT data FROM sightings ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [Sighting.model_validate_json(row) for row in rows]

    async def catches(self, limit: int = 100) -> list[CatchResult]:
        rows = await asyncio.to_thread(
            self._rows, "SELECT data FROM catches ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [CatchResult.model_validate_json(row) for row in rows]

    async def log_lines(self, limit: int = 200) -> list[StoredLogLine]:
        """The newest `limit` lines, oldest first so they read like a log."""
        rows = await asyncio.to_thread(
            self._rows, "SELECT data FROM log_lines ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [StoredLogLine.model_validate_json(row) for row in reversed(rows)]
