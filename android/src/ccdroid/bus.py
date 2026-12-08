"""In-process publish/subscribe for PlatformEvents.

The core publishes; the server's WebSocket, the run store and the ntfy alerter
each subscribe. A slow subscriber drops its oldest events instead of blocking
the publisher, because a device session must never wait on the dashboard.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ccdroid.models import EventKind, PlatformEvent


class EventBus:
    def __init__(self, queue_size: int = 1000) -> None:
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[PlatformEvent]] = set()

    def publish(self, event: PlatformEvent) -> None:
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    @asynccontextmanager
    async def subscribe(
        self, kinds: set[EventKind] | None = None
    ) -> AsyncIterator[AsyncIterator[PlatformEvent]]:
        """Yield an async iterator of events, optionally filtered by kind."""
        queue: asyncio.Queue[PlatformEvent] = asyncio.Queue(self._queue_size)
        self._subscribers.add(queue)

        async def events() -> AsyncIterator[PlatformEvent]:
            while True:
                event = await queue.get()
                if kinds is None or event.kind in kinds:
                    yield event

        try:
            yield events()
        finally:
            self._subscribers.discard(queue)
