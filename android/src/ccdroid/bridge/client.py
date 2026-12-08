"""Asyncio client for the SilphMod Bridge API v1 (NDJSON over an adb-forwarded socket).

The app serves the abstract unix socket `silph.bridge`; the host reaches it with
`adb forward tcp:<port> localabstract:silph.bridge`. The first line of every connection
is `hello`. Commands are `{id,cmd,args}` and replies `{id,ok,result|error}`; events are
`{type:"event",event,seq,ts,...}`. The spec is SilphMod-Bridge docs/bridge-api.md.

The bridge is still evolving, so unknown fields are kept and missing ones are optional.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum, IntFlag
from typing import Any

from pydantic import BaseModel, ConfigDict

from ccdroid.device.adb import Adb, AdbError
from ccdroid.models import CatchResult, LatLon, Sighting

SOCKET_NAME = "silph.bridge"
SOCKET_REMOTE = f"localabstract:{SOCKET_NAME}"
# Synthetic event the client emits itself when the socket connects or drops.
CONNECTION_EVENT = "connection"
SIGHTING_EVENT = "sighting"
SCAN_EVENT = "scan"
# Live SilphMod setting that makes the bridge emit `scan` for every checked Pokémon.
REPORT_ALL_SETTING = "enh.scanner.reportAll"
logger = logging.getLogger(__name__)


class BridgeMode(IntEnum):
    FARMER = 1
    KECLEON = 2
    ROCKET = 3
    ENHANCER = 5  # with the Wild Scanner
    AUTO_RAID = 6
    AUTO_HUNTING = 7

    @classmethod
    def parse(cls, value: str | int) -> BridgeMode:
        """Accept 5, "5", "enhancer", "Auto Raid" or "auto_raid"."""
        if isinstance(value, int) or str(value).strip().isdigit():
            return cls(int(value))
        key = str(value).strip().upper().replace(" ", "_").replace("-", "_")
        aliases = {
            "AUTORAID": "AUTO_RAID",
            "AUTOHUNTING": "AUTO_HUNTING",
            "HUNTING": "AUTO_HUNTING",
        }
        try:
            return cls[aliases.get(key, key)]
        except KeyError:
            raise ValueError(f"unknown bridge mode {value!r}") from None


class ScannerTrait(IntFlag):
    SHINY = 1
    HUNDO = 2
    NUNDO = 4
    LEGENDARY = 8
    XXL = 16
    XXS = 32


def scanner_mask(traits: int | str | Iterable[str]) -> int:
    """Scanner filter bitmask from trait names, e.g. "shiny,hundo" or ["xxl"] -> bits."""
    if isinstance(traits, int):
        mask = traits
    else:
        names = traits.replace(",", " ").split() if isinstance(traits, str) else list(traits)
        mask = 0
        for name in names:
            try:
                mask |= ScannerTrait[name.strip().upper()]
            except KeyError:
                raise ValueError(f"unknown scanner trait {name!r}") from None
    if not 1 <= mask <= 63:
        raise ValueError("the scanner needs at least one trait (bitmask 1..63)")
    return int(mask)


class BridgeError(RuntimeError):
    def __init__(self, code: str, message: str = "", data: Any = None) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.data = data


class BridgeDisconnected(BridgeError):
    def __init__(self, message: str = "bridge not connected") -> None:
        super().__init__("disconnected", message)


class BridgeHello(BaseModel):
    model_config = ConfigDict(extra="allow")

    bridge: str = ""
    app_version: str | None = None
    upstream_version: str | None = None
    game_version: str | None = None
    package: str | None = None


class BridgeStatus(BaseModel):
    model_config = ConfigDict(extra="allow")

    running: bool = False
    mode: int | None = None
    status: str | None = None
    details: str | None = None
    account: str | None = None
    game_version: str | None = None
    clients: int | None = None
    startup: dict[str, Any] | None = None
    pending_teleports: list[dict[str, Any]] = []


@dataclass(frozen=True)
class BridgeEvent:
    """One event line; `fields` holds everything except the envelope."""

    name: str
    fields: dict[str, Any] = field(default_factory=dict)
    seq: int | None = None
    ts: int | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.fields.get(key, default)

    @classmethod
    def from_message(cls, message: dict[str, Any]) -> BridgeEvent:
        fields = {k: v for k, v in message.items() if k not in ("type", "event", "seq", "ts")}
        return cls(str(message.get("event", "")), fields, message.get("seq"), message.get("ts"))


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


Endpoint = Callable[[], Awaitable[tuple[str, int]]]


class AdbForwardEndpoint:
    """Resolves the bridge address by (re-)creating `adb forward tcp:<port> localabstract:...`.

    The forward is renewed on every connect because adb drops forwards when the device
    reconnects (e.g. BlueStacks restarts).
    """

    def __init__(self, adb: Adb, local_port: int | None = None) -> None:
        self.adb = adb
        self.local_port = local_port

    async def __call__(self) -> tuple[str, int]:
        if self.local_port is None:
            self.local_port = find_free_port()
        await self.adb.forward(self.local_port, SOCKET_REMOTE)
        return "127.0.0.1", self.local_port

    async def close(self) -> None:
        if self.local_port is not None:
            with contextlib.suppress(AdbError):
                await self.adb.forward_remove(self.local_port)


class EventStream:
    """A per-consumer event queue, registered as soon as it is created.

    A slow consumer drops its oldest events rather than blocking the reader. With
    `end_on_disconnect`, iteration raises BridgeDisconnected when the connection drops, for
    waiters whose events may never come (e.g. the bridge app crashed mid-start).
    """

    def __init__(
        self,
        registry: set[asyncio.Queue[BridgeEvent]],
        maxsize: int,
        end_on_disconnect: bool = False,
    ) -> None:
        self.queue: asyncio.Queue[BridgeEvent] = asyncio.Queue(maxsize)
        self.end_on_disconnect = end_on_disconnect
        self._registry = registry
        registry.add(self.queue)

    def __aiter__(self) -> EventStream:
        return self

    async def __anext__(self) -> BridgeEvent:
        event = await self.queue.get()
        if self.end_on_disconnect and event.name == CONNECTION_EVENT and not event.get("connected"):
            raise BridgeDisconnected(str(event.get("reason") or "connection lost"))
        return event

    def close(self) -> None:
        self._registry.discard(self.queue)

    def __enter__(self) -> EventStream:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class BridgeClient:
    """One auto-reconnecting connection per device, shared by every consumer on the host."""

    def __init__(
        self,
        endpoint: Endpoint,
        *,
        name: str = "",
        connect_timeout_s: float = 10.0,
        reconnect_delays_s: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0),
        event_queue_size: int = 1000,
    ) -> None:
        self.endpoint = endpoint
        self.name = name
        self.connect_timeout_s = connect_timeout_s
        self.reconnect_delays_s = reconnect_delays_s
        self.event_queue_size = event_queue_size
        self.hello: BridgeHello | None = None
        self.last_error: str | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._event_queues: set[asyncio.Queue[BridgeEvent]] = set()
        self._connected = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._closing = False
        self._subscription: dict[str, Any] | None = None
        self._background: set[asyncio.Task[None]] = set()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def start(self) -> None:
        if self._supervisor is None or self._supervisor.done():
            self._closing = False
            self._supervisor = asyncio.create_task(self._supervise(), name=f"bridge-{self.name}")

    async def wait_connected(self, timeout_s: float | None = None) -> BridgeHello:
        self.start()
        try:
            await asyncio.wait_for(self._connected.wait(), timeout_s or self.connect_timeout_s)
        except TimeoutError:
            raise BridgeDisconnected(
                f"bridge not reachable: {self.last_error or 'no hello yet'}"
            ) from None
        assert self.hello is not None
        return self.hello

    async def close(self) -> None:
        self._closing = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        self._drop_connection("client closed")
        close_endpoint = getattr(self.endpoint, "close", None)
        if close_endpoint is not None:
            await close_endpoint()

    def event_stream(self, end_on_disconnect: bool = False) -> EventStream:
        """A new stream of every event; by default it carries on across reconnects."""
        self.start()
        return EventStream(self._event_queues, self.event_queue_size, end_on_disconnect)

    async def events(self) -> AsyncIterator[BridgeEvent]:
        with self.event_stream() as stream:
            async for event in stream:
                yield event

    # --- connection management -------------------------------------------

    async def _supervise(self) -> None:
        attempt = 0
        while not self._closing:
            try:
                await self._connect_and_read()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionError, TimeoutError, ValueError, AdbError) as error:
                self.last_error = str(error) or type(error).__name__
                logger.debug("bridge %s: %s", self.name, self.last_error)
            finally:
                self._drop_connection(self.last_error or "connection closed")
            if self._closing:
                break
            await asyncio.sleep(
                self.reconnect_delays_s[min(attempt, len(self.reconnect_delays_s) - 1)]
            )
            attempt += 1

    async def _connect_and_read(self) -> None:
        host, port = await self.endpoint()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, limit=1 << 20), self.connect_timeout_s
        )
        try:
            first_line = await asyncio.wait_for(reader.readline(), self.connect_timeout_s)
            if not first_line:
                raise ConnectionError("the bridge closed the connection before hello")
            hello = json.loads(first_line)
            if hello.get("type") != "hello":
                raise ValueError(f"expected hello, got {first_line[:200]!r}")
            self.hello = BridgeHello.model_validate(hello)
            self._writer = writer
            self.last_error = None
            self._connected.set()
            self._broadcast(BridgeEvent(CONNECTION_EVENT, {"connected": True}))
            if self._subscription is not None:
                resubscribe = asyncio.create_task(self._resubscribe(self._subscription))
                self._background.add(resubscribe)
                resubscribe.add_done_callback(self._background.discard)
            async for raw_line in reader:
                self._dispatch(raw_line)
            self.last_error = "the bridge closed the connection"
        finally:
            writer.close()

    async def _resubscribe(self, subscription: dict[str, Any]) -> None:
        with contextlib.suppress(BridgeError):
            await self.call("subscribe", subscription)

    def _dispatch(self, raw_line: bytes) -> None:
        try:
            message = json.loads(raw_line)
        except ValueError:
            logger.warning("bridge %s: unparsable line %r", self.name, raw_line[:200])
            return
        if not isinstance(message, dict):
            return
        if message.get("type") == "event":
            self._broadcast(BridgeEvent.from_message(message))
            return
        future = self._pending.pop(message.get("id"), None)  # type: ignore[arg-type]
        if future is not None and not future.done():
            future.set_result(message)
        elif message.get("id") is None:
            logger.warning("bridge %s: uncorrelated error %s", self.name, message.get("error"))

    def _broadcast(self, event: BridgeEvent) -> None:
        for queue in list(self._event_queues):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    def _drop_connection(self, reason: str) -> None:
        was_connected = self._connected.is_set()
        self._connected.clear()
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(BridgeDisconnected(reason))
        if was_connected:
            self._broadcast(BridgeEvent(CONNECTION_EVENT, {"connected": False, "reason": reason}))

    # --- commands -----------------------------------------------------------

    async def call(
        self, command: str, arguments: dict[str, Any] | None = None, timeout_s: float = 30.0
    ) -> Any:
        """Send one command and return its `result`; raises BridgeError on `ok:false`."""
        await self.wait_connected()
        writer = self._writer
        if writer is None:
            raise BridgeDisconnected()
        command_id = next(self._ids)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[command_id] = future
        line = json.dumps({"id": command_id, "cmd": command, "args": arguments or {}})
        try:
            writer.write(line.encode() + b"\n")
            await writer.drain()
            reply = await asyncio.wait_for(future, timeout_s)
        except TimeoutError:
            raise BridgeError("timeout", f"no reply to {command} within {timeout_s} s") from None
        except (OSError, ConnectionError) as error:
            raise BridgeDisconnected(str(error)) from error
        finally:
            self._pending.pop(command_id, None)
        if reply.get("ok"):
            return reply.get("result")
        error = reply.get("error")
        if isinstance(error, dict):
            raise BridgeError(
                str(error.get("code", "error")), str(error.get("message", "")), error.get("data")
            )
        raise BridgeError("error", str(error))

    async def ping(self) -> bool:
        result = await self.call("ping")
        return bool(isinstance(result, dict) and result.get("pong"))

    async def status(self) -> BridgeStatus:
        return BridgeStatus.model_validate(await self.call("status") or {})

    async def subscribe(
        self, events: list[str] | None = None, log: bool | list[str] = False
    ) -> Any:
        """Replace this connection's event filter; it is re-applied after a reconnect."""
        self._subscription = {"events": events, "log": log}
        return await self.call("subscribe", self._subscription)

    async def settings_get(self, keys: list[str] | None = None) -> dict[str, Any]:
        result = await self.call("settings.get", {"keys": keys} if keys else {})
        return result if isinstance(result, dict) else {}

    async def settings_set(
        self, values: dict[str, Any], validate_mode: int | None = None
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"values": values}
        if validate_mode is not None:
            arguments["validate_mode"] = validate_mode
        return await self.call("settings.set", arguments) or {}

    async def mode_start(self, mode: BridgeMode | int | str) -> dict[str, Any]:
        return await self.call("mode.start", {"mode": int(BridgeMode.parse(mode))}) or {}

    async def mode_stop(self, wait: bool = True) -> dict[str, Any]:
        return await self.call("mode.stop", {"wait": wait}, timeout_s=40) or {}

    async def moved(
        self,
        request: int | None = None,
        location: LatLon | None = None,
        ok: bool = True,
        error: str | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"ok": ok}
        if request is not None:
            arguments["request"] = request
        if location is not None:
            arguments.update(lat=location.lat, lon=location.lon)
        if error:
            arguments["error"] = error[:300]
        return await self.call("moved", arguments) or {}

    async def teleport_pending(self) -> list[dict[str, Any]]:
        result = await self.call("teleport.pending") or {}
        return list(result.get("pending", []))

    async def teleport_request(
        self, location: LatLon, timeout_ms: int | None = None
    ) -> dict[str, Any]:
        """Debug: make the app request a teleport (source "debug") and wait for our `moved`.

        The reply only comes once the move ends, so the call timeout exceeds the app's.
        """
        arguments: dict[str, Any] = {"lat": location.lat, "lon": location.lon}
        if timeout_ms is not None:
            arguments["timeout_ms"] = timeout_ms
        wait_s = max(8000, min(timeout_ms or 8000, 120000)) / 1000 + 10
        return await self.call("teleport.request", arguments, timeout_s=wait_s) or {}

    async def accounts_list(self) -> dict[str, Any]:
        return await self.call("accounts.list") or {}

    async def accounts_switch(self, account: str) -> dict[str, Any]:
        return await self.call("accounts.switch", {"account": account}) or {}

    async def scanner_set(
        self,
        filters: int | str | Iterable[str] | None = None,
        enabled: bool = True,
        shiny_map: bool | None = None,
        restart: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"enabled": enabled, "restart": restart}
        if filters is not None:
            arguments["filters"] = scanner_mask(filters)
        if shiny_map is not None:
            arguments["shiny_map"] = shiny_map
        return await self.call("scanner.set", arguments, timeout_s=60) or {}


# --- one-shot probe for setup checks ------------------------------------------


@dataclass
class BridgeProbe:
    ok: bool
    detail: str
    hello: BridgeHello | None = None
    status: BridgeStatus | None = None


async def probe_bridge(adb: Adb, timeout_s: float = 8.0) -> BridgeProbe:
    """Forward, read hello, ask `status`, then remove the forward again."""
    endpoint = AdbForwardEndpoint(adb)
    client = BridgeClient(endpoint, name=adb.serial, connect_timeout_s=timeout_s)
    try:
        hello = await client.wait_connected(timeout_s)
        status = await client.status()
        return BridgeProbe(True, f"bridge {hello.bridge}, app {hello.app_version}", hello, status)
    except (BridgeError, AdbError, OSError) as error:
        return BridgeProbe(False, str(error))
    finally:
        await client.close()


# --- normalisation into the shared models ---------------------------------------


def _epoch_ms(value: Any) -> datetime | None:
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(milliseconds / 1000, UTC) if milliseconds > 0 else None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def sighting_from_event(
    device_id: str, event: BridgeEvent, fallback_location: LatLon | None = None
) -> Sighting | None:
    """models.Sighting from a `sighting` or `scan` event, or None when it lacks the essentials.

    `scan` events (setting enh.scanner.reportAll) carry the same fields for every checked
    Pokémon, not only filter matches; they get matched_filter=False. Despawn may be null.
    """
    fields = event.fields
    species_id = _int(fields.get("species_id"), -1)
    if species_id < 0 or fields.get("encounter_id") is None:
        return None
    try:
        location = LatLon(lat=float(fields["lat"]), lon=float(fields["lon"]))
    except (KeyError, TypeError, ValueError):
        location = fallback_location
    if location is None:
        return None
    attack, defense, stamina = (_int(fields.get(key)) for key in ("atk", "def", "sta"))
    trait_bits = _int(fields.get("traits"))
    iv = fields.get("iv")
    level = fields.get("level")

    def trait(name: str, bit: ScannerTrait) -> bool:
        return bool(fields.get(name, bool(trait_bits & bit)))

    # model_validate because the IV field is aliased to the Python keyword "def".
    return Sighting.model_validate(
        {
            "device_id": device_id,
            "encounter_id": str(fields["encounter_id"]),
            "species_id": species_id,
            "name": str(fields.get("name") or f"#{species_id}"),
            "form": _int(fields["form"]) if fields.get("form") is not None else None,
            "atk": attack,
            "def": defense,
            "sta": stamina,
            "iv": _int(iv) if iv is not None else round((attack + defense + stamina) * 100 / 45),
            "level": int(float(level)) if level else None,
            "shiny": trait("shiny", ScannerTrait.SHINY),
            "hundo": trait("hundo", ScannerTrait.HUNDO),
            "nundo": trait("nundo", ScannerTrait.NUNDO),
            "legendary": trait("legendary", ScannerTrait.LEGENDARY),
            "xxl": trait("xxl", ScannerTrait.XXL),
            "xxs": trait("xxs", ScannerTrait.XXS),
            "location": location,
            "despawn_at": _epoch_ms(fields.get("despawn")),
            "seen_at": _epoch_ms(event.ts) or datetime.now(UTC),
            "matched_filter": event.name != SCAN_EVENT,
        }
    )


def catch_result_from_event(device_id: str, event: BridgeEvent) -> CatchResult | None:
    outcome = str(event.get("result") or "")
    if outcome not in ("caught", "fled", "escaped", "failed"):
        return None
    species_id = event.get("species_id")
    return CatchResult(
        device_id=device_id,
        encounter_id=str(event.get("encounter_id") or "0"),
        outcome=outcome,  # type: ignore[arg-type]
        species_id=_int(species_id) if species_id is not None else None,
        name=event.get("name"),
        shiny=event.get("shiny"),
        at=_epoch_ms(event.ts) or datetime.now(UTC),
    )
