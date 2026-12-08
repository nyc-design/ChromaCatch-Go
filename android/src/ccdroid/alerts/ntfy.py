"""Push finds and failed runs to a phone through ntfy, and take "resume" back.

Message style follows the PGO-Automation patrol: finds are priority urgent with
the "sparkles" tag, and a command from the phone is confirmed with a quiet
(priority low, "white_check_mark") push, because the ntfy app shows nothing when
an action button is tapped.

A held find carries two Resume buttons:
- "Resume" POSTs straight to {public_url}/api/runs/{run_id}/resume. That only works
  while the phone is on the tailnet.
- "Resume via ntfy" posts `resume <run_id> <device_id>` to "<topic><control_suffix>".
  The alerter follows that control topic and resumes the run itself, so this
  button works from anywhere.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from ccdroid.config import Settings
from ccdroid.interfaces import RunManager
from ccdroid.models import EventKind, Find, PlatformEvent, Run, RunState
from ccdroid.server.formatting import despawn_summary, find_title, google_maps_url, iv_summary

logger = logging.getLogger(__name__)

PRIORITY_URGENT = 5
PRIORITY_HIGH = 4
PRIORITY_LOW = 2


class NtfyAction(BaseModel):
    """One ntfy action button (https://docs.ntfy.sh/publish/#action-buttons)."""

    action: Literal["view", "http"]
    label: str
    url: str
    method: str | None = None
    headers: dict[str, str] | None = None
    body: str | None = None
    clear: bool | None = None


class NtfyMessage(BaseModel):
    """The JSON body ntfy accepts on POST {server}/ (https://docs.ntfy.sh/publish/#publish-as-json)."""

    topic: str
    title: str
    message: str
    priority: int = PRIORITY_URGENT
    tags: list[str] = Field(default_factory=list)
    click: str | None = None
    actions: list[NtfyAction] = Field(default_factory=list)


@dataclass(frozen=True)
class ControlCommand:
    """A command typed or tapped on the phone, e.g. `resume 3f9a2c1d bs2`."""

    run_id: str
    device_id: str | None = None


def parse_control_command(text: str) -> ControlCommand | None:
    """Accept `resume <run_id> [device_id]` (or patrol's short `r ...`); ignore anything else."""
    parts = text.split()
    if len(parts) < 2 or parts[0].lower() not in ("r", "resume"):
        return None
    return ControlCommand(run_id=parts[1], device_id=parts[2] if len(parts) > 2 else None)


class NtfyAlerter:
    def __init__(
        self,
        settings: Settings,
        runs: RunManager,
        *,
        client: httpx.AsyncClient | None = None,
        retry_delays: Sequence[float] = (1.0, 4.0, 15.0),
        reconnect_delay: float = 5.0,
        stream_timeout: float = 90.0,
    ) -> None:
        self.server = settings.ntfy.server.rstrip("/")
        self.topic = settings.ntfy.topic
        self.control_topic = f"{settings.ntfy.topic}{settings.ntfy.control_suffix}"
        self.public_url = settings.public_url.rstrip("/")
        # The direct Resume button cannot carry the API token: the message, and so the
        # token, would be readable by anyone who knows the topic.
        self.direct_resume = bool(self.public_url) and not settings.api_token
        self.runs = runs
        self.retry_delays = list(retry_delays)
        self.reconnect_delay = reconnect_delay
        # ntfy sends a keepalive about every 45 s, so a stream quiet for longer is dead.
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=stream_timeout))
        self._owns_client = client is None
        self._sends: set[asyncio.Task[bool]] = set()
        self._failed_run_ids: set[str] = set()
        self._alerted_find_ids: set[str] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.topic)

    async def aclose(self) -> None:
        for task in list(self._sends):
            task.cancel()
        if self._sends:
            await asyncio.gather(*self._sends, return_exceptions=True)
        if self._owns_client:
            await self._client.aclose()

    async def drain(self) -> None:
        """Wait for pushes already queued (used by tests and at shutdown)."""
        if self._sends:
            await asyncio.gather(*self._sends, return_exceptions=True)

    # --- outgoing ------------------------------------------------------------

    async def consume(self, events: AsyncIterator[PlatformEvent]) -> None:
        """Turn FIND and failed-RUN events into pushes until cancelled."""
        async for event in events:
            self.handle(event)

    def handle(self, event: PlatformEvent) -> None:
        """Queue the push for an event without waiting for it, so the bus never stalls."""
        message: NtfyMessage | None = None
        if event.kind == EventKind.FIND and isinstance(event.payload, Find):
            find = event.payload
            # The core may re-publish a find (e.g. when it is resumed); alert only the first time.
            if find.id not in self._alerted_find_ids:
                self._alerted_find_ids.add(find.id)
                message = self.find_message(find)
        elif event.kind == EventKind.RUN and isinstance(event.payload, Run):
            run = event.payload
            # RUN events repeat on every step change, so alert once per failed run.
            if run.state == RunState.FAILED and run.id not in self._failed_run_ids:
                self._failed_run_ids.add(run.id)
                message = self.failed_run_message(run)
        if message is not None and self.enabled:
            self.send_soon(message)

    def send_soon(self, message: NtfyMessage) -> None:
        task = asyncio.create_task(self.publish(message))
        self._sends.add(task)
        task.add_done_callback(self._sends.discard)

    def find_message(self, find: Find) -> NtfyMessage:
        sighting = find.sighting
        lines = [
            iv_summary(sighting),
            f"Rule: {find.rule}",
            f"At {sighting.location}",
        ]
        if despawn := despawn_summary(sighting.despawn_at):
            lines.append(despawn[0].upper() + despawn[1:])
        held_note = "held, waiting for Resume" if find.held else "not held"
        lines.append(f"Run {find.run_id} ({held_note})")
        actions = [
            NtfyAction(action="view", label="Open in Maps", url=google_maps_url(sighting.location))
        ]
        if find.held:
            actions.extend(self._resume_actions(find.run_id, find.device_id))
        return NtfyMessage(
            topic=self.topic,
            title=find_title(find),
            message="\n".join(lines),
            priority=PRIORITY_URGENT,
            tags=["sparkles"],
            click=f"{self.public_url}/" if self.public_url else None,
            actions=actions,
        )

    def _resume_actions(self, run_id: str, device_id: str) -> list[NtfyAction]:
        actions: list[NtfyAction] = []
        if self.direct_resume:
            actions.append(
                NtfyAction(
                    action="http",
                    label="Resume",
                    url=f"{self.public_url}/api/runs/{run_id}/resume",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"device_id": device_id}),
                    clear=True,
                )
            )
        actions.append(
            NtfyAction(
                action="http",
                label="Resume via ntfy" if self.direct_resume else "Resume",
                url=f"{self.server}/{self.control_topic}",
                method="POST",
                body=f"resume {run_id} {device_id}",
                clear=True,
            )
        )
        return actions

    def failed_run_message(self, run: Run) -> NtfyMessage:
        devices = ", ".join(run.device_ids)
        return NtfyMessage(
            topic=self.topic,
            title=f"Run {run.recipe} failed on {devices}",
            message=f"Run {run.id}: {run.error or 'no error message'}",
            priority=PRIORITY_HIGH,
            tags=["warning"],
            click=f"{self.public_url}/" if self.public_url else None,
        )

    def confirmation_message(self, title: str, message: str) -> NtfyMessage:
        return NtfyMessage(
            topic=self.topic,
            title=title,
            message=message,
            priority=PRIORITY_LOW,
            tags=["white_check_mark"],
        )

    async def publish(self, message: NtfyMessage) -> bool:
        """POST one message, retrying with backoff. Never raises: a dead network must not
        take the run down with it."""
        body = message.model_dump(mode="json", exclude_none=True)
        body["actions"] = [action.model_dump(exclude_none=True) for action in message.actions]
        for attempt, delay in enumerate([0.0, *self.retry_delays]):
            if delay:
                await asyncio.sleep(delay)
            try:
                response = await self._client.post(f"{self.server}/", json=body)
                if response.status_code < 400:
                    return True
                # A 4xx other than rate limiting will not get better by retrying.
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    logger.warning("ntfy rejected %r: %s", message.title, response.text)
                    return False
                logger.warning("ntfy answered %s (attempt %d)", response.status_code, attempt + 1)
            except httpx.HTTPError as error:
                logger.warning("ntfy: %s (attempt %d)", error, attempt + 1)
        return False

    # --- incoming (control topic) ---------------------------------------------

    async def listen_control(self) -> None:
        """Follow the control topic for good, reconnecting after errors."""
        since = ""
        while True:
            try:
                since = await self.read_control_stream(since)
            except (httpx.HTTPError, ValueError) as error:
                logger.warning("ntfy control: %s", error)
            await asyncio.sleep(self.reconnect_delay)

    async def read_control_stream(self, since: str = "") -> str:
        """Read one streaming connection to the end; return the last message id seen.

        Without `since` ntfy starts from now (it rejects since=now), so commands sent
        while the server was down are not replayed after a restart."""
        url = f"{self.server}/{self.control_topic}/json"
        params = {"since": since} if since else None
        async with self._client.stream("GET", url, params=params) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("event") != "message":
                    continue
                since = str(event.get("id", since))
                await self.handle_control_text(str(event.get("message", "")))
        return since

    async def handle_control_text(self, text: str) -> None:
        command = parse_control_command(text)
        if command is None:
            logger.info("ntfy control: ignored %r", text)
            return
        try:
            run = await self.runs.resume(command.run_id, command.device_id)
        except KeyError as error:
            self.send_soon(self.confirmation_message("Nothing resumed", _reason(error)))
            return
        except ValueError as error:
            self.send_soon(self.confirmation_message("Nothing resumed", str(error)))
            return
        target = command.device_id or ", ".join(run.device_ids)
        self.send_soon(
            self.confirmation_message(f"Resumed {target}", f"Run {run.id} ({run.recipe})")
        )


def _reason(error: KeyError) -> str:
    return str(error.args[0]) if error.args else "not found"


async def run_alerter(alerter: NtfyAlerter, events: AsyncIterator[PlatformEvent]) -> None:
    """Run the outgoing and control loops together until cancelled."""
    async with asyncio.TaskGroup() as group:
        group.create_task(alerter.consume(events))
        group.create_task(alerter.listen_control())
