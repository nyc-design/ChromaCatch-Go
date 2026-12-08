"""Test doubles for the core: a scripted adb and an NDJSON bridge server on localhost TCP."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from ccdroid.device.adb import Adb, AdbResult

CommandHandler = Callable[[dict[str, Any]], Any | Awaitable[Any]]


class FakeAdb(Adb):
    """Records every adb invocation; answers from regex rules (first match wins)."""

    def __init__(self, serial: str = "127.0.0.1:5555", reachable: bool = True) -> None:
        super().__init__(serial, adb_path="adb")
        self.reachable = reachable
        self.commands: list[tuple[str, ...]] = []
        self.rules: list[tuple[re.Pattern[str], AdbResult]] = []

    def respond(self, pattern: str, stdout: str = "", returncode: int = 0) -> None:
        self.rules.append((re.compile(pattern), AdbResult(returncode, stdout.encode())))

    @property
    def shell_commands(self) -> list[str]:
        return [command[1] for command in self.commands if command[0] == "shell"]

    async def exec(
        self, *arguments: str, timeout_s: float | None = None, with_serial: bool = True
    ) -> AdbResult:
        self.commands.append(tuple(arguments))
        if arguments[0] == "get-state":
            return AdbResult(0 if self.reachable else 1, b"device\n" if self.reachable else b"")
        joined = " ".join(arguments)
        for pattern, result in self.rules:
            if pattern.search(joined):
                return result
        return AdbResult(0, b"")


class FakeBridgeServer:
    """Speaks the bridge's NDJSON protocol: hello, command replies and events."""

    def __init__(self) -> None:
        self.hello: dict[str, Any] = {
            "type": "hello",
            "bridge": "1",
            "app_version": "2.8.18-bridge.2",
            "game_version": "0.439.0",
            "package": "dev.chromacatch.silphbridge",
        }
        self.handlers: dict[str, CommandHandler] = {
            "status": lambda args: {"running": False, "mode": None, "account": "ab_cd"},
            "ping": lambda args: {"pong": True},
        }
        self.errors: dict[str, tuple[str, str]] = {}
        self.received: list[dict[str, Any]] = []
        # Tests may script mode.start outcomes, e.g. ["fail", "active"].
        self.start_outcomes: list[str] = []
        self.connections = 0
        self.port = 0
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None
        self._seq = 0
        self._command_seen = asyncio.Condition()
        self._pending_moves: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_request = 1
        self.handlers["moved"] = self._moved
        self.handlers["teleport.request"] = self._teleport_request

    async def start(self) -> FakeBridgeServer:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def endpoint(self) -> tuple[str, int]:
        return "127.0.0.1", self.port

    async def close(self) -> None:
        await self.drop_clients()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def drop_clients(self) -> None:
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    async def emit(self, event: str, **fields: Any) -> None:
        self._seq += 1
        message = {"type": "event", "event": event, "seq": self._seq, "ts": 1765150000000, **fields}
        await self._broadcast(message)

    async def wait_for_command(self, command: str, count: int = 1, timeout_s: float = 3.0) -> None:
        async def seen() -> None:
            async with self._command_seen:
                await self._command_seen.wait_for(lambda: len(self.commands(command)) >= count)

        await asyncio.wait_for(seen(), timeout_s)

    def commands(self, command: str) -> list[dict[str, Any]]:
        return [message for message in self.received if message.get("cmd") == command]

    async def _broadcast(self, message: dict[str, Any]) -> None:
        line = (json.dumps(message) + "\n").encode()
        for writer in list(self._writers):
            with contextlib.suppress(ConnectionError):
                writer.write(line)
                await writer.drain()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        writer.write((json.dumps(self.hello) + "\n").encode())
        await writer.drain()
        tasks: set[asyncio.Task[None]] = set()
        async for raw_line in reader:
            message = json.loads(raw_line)
            async with self._command_seen:
                self.received.append(message)
                self._command_seen.notify_all()
            # Commands run concurrently, as on the device (teleport.request waits for moved).
            task = asyncio.create_task(self._reply(writer, message))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    async def _reply(self, writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        command = message["cmd"]
        if command in self.errors:
            code, text = self.errors[command]
            reply: dict[str, Any] = {
                "id": message["id"],
                "ok": False,
                "error": {"code": code, "message": text},
            }
        else:
            handler = self.handlers.get(command, lambda args: {})
            result = handler(message.get("args") or {})
            if inspect.isawaitable(result):
                result = await result
            reply = {"id": message["id"], "ok": True, "result": result}
        with contextlib.suppress(ConnectionError):
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()

    async def _teleport_request(self, args: dict[str, Any]) -> dict[str, Any]:
        request = self._next_request
        self._next_request += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_moves[request] = future
        await self.emit(
            "teleport_request",
            request=request,
            lat=args["lat"],
            lon=args["lon"],
            source="debug",
            timeout_ms=8000,
        )
        moved = await asyncio.wait_for(future, 8)
        return {"ok": bool(moved.get("ok")), "output": "moved"}

    def _moved(self, args: dict[str, Any]) -> dict[str, Any]:
        future = self._pending_moves.pop(int(args.get("request", 0)), None)
        if future is not None and not future.done():
            future.set_result(args)
        return {"request": args.get("request")}


def sighting_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "encounter_id": "18446744073709551615",
        "species_id": 380,
        "name": "Latias",
        "form": 0,
        "atk": 15,
        "def": 14,
        "sta": 15,
        "iv": 98,
        "level": 25.5,
        "shiny": True,
        "hundo": False,
        "nundo": False,
        "legendary": True,
        "xxl": False,
        "xxs": False,
        "traits": 9,
        "lat": 40.7585,
        "lon": -73.9855,
        "despawn": 1765150600000,
        "despawn_remaining_s": 600,
        "account": "ab_cd",
    }
    fields.update(overrides)
    return fields
