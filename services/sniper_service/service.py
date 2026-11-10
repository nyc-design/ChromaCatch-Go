"""Core sniper service runtime and state management."""

from __future__ import annotations

import json
import logging
import math
import time
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path

import httpx

from sniper_service.config import SniperSettings
from sniper_service.models import (
    CoordinateQueueItem,
    DispatchResponse,
    EnqueueCoordinateRequest,
    QueueDispatchRequest,
    QueueStateResponse,
    WatchBlock,
)
from sniper_service.parser import (
    extract_coordinate,
    flatten_discord_message_parts,
    parse_despawn_epoch,
    parse_spawn_metadata,
)

logger = logging.getLogger(__name__)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance between two coordinates in km."""
    radius_km = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lon / 2) ** 2
    )
    return 2 * radius_km * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class SniperService:
    def __init__(self, settings: SniperSettings):
        self.settings = settings
        self._watch_blocks: list[WatchBlock] = []
        self._queue: list[CoordinateQueueItem] = []
        self._watch_blocks_path = Path(settings.watch_blocks_path)
        self._active_client_id: str | None = settings.location_client_id
        self._reveal_attempted_message_ids: set[str] = set()
        # A spawn post carries the name, IVs and despawn time but hides the
        # coordinates behind a Reveal button; the reply to the click carries
        # only the coordinates. Remember each post so the two can be joined.
        self._spawn_posts: OrderedDict[str, tuple[dict, float | None]] = OrderedDict()
        self._reveals_awaiting_reply: deque[str] = deque()

    # --------- Watch blocks ---------

    def load_watch_blocks(self) -> None:
        if not self._watch_blocks_path.exists():
            self._watch_blocks = []
            return

        raw = json.loads(self._watch_blocks_path.read_text())
        self._watch_blocks = [WatchBlock.model_validate(item) for item in raw]

    def save_watch_blocks(self) -> None:
        self._watch_blocks_path.parent.mkdir(parents=True, exist_ok=True)
        data = [block.model_dump(mode="json") for block in self._watch_blocks]
        self._watch_blocks_path.write_text(json.dumps(data, indent=2))

    def get_watch_blocks(self) -> list[WatchBlock]:
        return list(self._watch_blocks)

    def set_active_client_id(self, client_id: str | None) -> None:
        normalized = (client_id or "").strip()
        if normalized:
            self._active_client_id = normalized

    @property
    def active_client_id(self) -> str | None:
        return self._active_client_id

    def replace_watch_blocks(
        self,
        watch_blocks: list[WatchBlock],
        client_id: str | None = None,
    ) -> list[WatchBlock]:
        self.set_active_client_id(client_id)
        self._watch_blocks = list(watch_blocks)
        self.save_watch_blocks()
        return self.get_watch_blocks()

    def add_watch_block(self, watch_block: WatchBlock, client_id: str | None = None) -> WatchBlock:
        self.set_active_client_id(client_id)
        self._watch_blocks.append(watch_block)
        self.save_watch_blocks()
        return watch_block

    def delete_watch_block(self, block_id: str) -> bool:
        before = len(self._watch_blocks)
        self._watch_blocks = [block for block in self._watch_blocks if block.id != block_id]
        changed = len(self._watch_blocks) != before
        if changed:
            self.save_watch_blocks()
        return changed

    # --------- Queue ---------

    @property
    def queue_size(self) -> int:
        return len(self._queue)

    def queue_state(self) -> QueueStateResponse:
        self.prune_expired_queue()
        return QueueStateResponse(
            size=len(self._queue),
            max_size=self.settings.queue_max,
            items=list(self._queue),
        )

    def clear_queue(self) -> QueueStateResponse:
        self._queue = []
        return self.queue_state()

    def _dedupe_key(self, lat: float, lon: float) -> str:
        return f"{lat:.6f},{lon:.6f}"

    def prune_expired_queue(self, now_epoch: float | None = None) -> int:
        now = now_epoch or time.time()
        kept: list[CoordinateQueueItem] = []
        removed = 0
        for item in self._queue:
            if item.despawn_epoch is not None and item.despawn_epoch <= now:
                removed += 1
                continue
            kept.append(item)
        self._queue = kept
        return removed

    def enqueue_coordinate(
        self,
        latitude: float,
        longitude: float,
        source: str,
        pokemon_name: str | None = None,
        level: int | None = None,
        cp: int | None = None,
        iv_pct: float | None = None,
        iv_atk: int | None = None,
        iv_def: int | None = None,
        iv_sta: int | None = None,
        despawn_epoch: float | None = None,
        matched_block_id: str | None = None,
        matched_server_id: str | None = None,
        matched_channel_id: str | None = None,
        matched_user_id: str | None = None,
        source_message_id: str | None = None,
    ) -> CoordinateQueueItem | None:
        self.prune_expired_queue()
        key = self._dedupe_key(latitude, longitude)
        for item in self._queue:
            if self._dedupe_key(item.latitude, item.longitude) == key:
                return None

        queued_item = CoordinateQueueItem(
            latitude=latitude,
            longitude=longitude,
            source=source,
            pokemon_name=pokemon_name,
            level=level,
            cp=cp,
            iv_pct=iv_pct,
            iv_atk=iv_atk,
            iv_def=iv_def,
            iv_sta=iv_sta,
            matched_block_id=matched_block_id,
            matched_server_id=matched_server_id,
            matched_channel_id=matched_channel_id,
            matched_user_id=matched_user_id,
            source_message_id=source_message_id,
            despawn_epoch=despawn_epoch,
        )
        self._queue.append(queued_item)

        if len(self._queue) > self.settings.queue_max:
            self._queue = self._queue[-self.settings.queue_max :]

        return queued_item

    def enqueue_manual(self, req: EnqueueCoordinateRequest) -> CoordinateQueueItem | None:
        return self.enqueue_coordinate(
            latitude=req.latitude,
            longitude=req.longitude,
            source=req.source,
        )

    async def dispatch_next(self, req: QueueDispatchRequest) -> DispatchResponse:
        self.prune_expired_queue()
        if not self._queue:
            return DispatchResponse(
                success=False,
                message="Queue is empty",
                queue=self.queue_state(),
            )

        # LIFO by design: newest coordinate is dispatched first.
        index = -1
        item = self._queue[index]

        payload = {
            "client_id": req.client_id or self._active_client_id or self.settings.location_client_id,
            "latitude": item.latitude,
            "longitude": item.longitude,
            "altitude": req.altitude if req.altitude is not None else self.settings.location_altitude,
            "speed_knots": (
                req.speed_knots
                if req.speed_knots is not None
                else self.settings.location_speed_knots
            ),
            "heading": req.heading if req.heading is not None else self.settings.location_heading,
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(self.settings.location_post_url, json=payload)
            response.raise_for_status()
            body = response.json() if response.content else None
        except Exception as exc:
            logger.error("Failed dispatching queued coordinate: %s", exc)
            return DispatchResponse(
                success=False,
                message=str(exc),
                sent=item,
                location_request=payload,
                queue=self.queue_state(),
            )

        self._queue.pop(index)
        return DispatchResponse(
            success=True,
            sent=item,
            location_request=payload,
            location_response=body,
            queue=self.queue_state(),
        )

    # --------- Discord ingestion ---------

    def _enabled_blocks_for_channel(self, server_id: str, channel_id: str) -> list[WatchBlock]:
        return [
            block
            for block in self._watch_blocks
            if block.enabled and block.server_id == server_id and block.channel_id == channel_id
        ]

    def _find_user_matching_block(
        self,
        server_id: str,
        channel_id: str,
        user_id: str,
    ) -> WatchBlock | None:
        for block in self._enabled_blocks_for_channel(server_id, channel_id):
            if user_id in block.user_ids:
                return block
        return None

    async def _maybe_click_reveal_button(self, message: object) -> bool:
        message_id = str(getattr(message, "id", "") or "")
        if message_id and message_id in self._reveal_attempted_message_ids:
            return False

        for row in list(getattr(message, "components", []) or []):
            children = list(getattr(row, "children", []) or getattr(row, "components", []) or [])
            for comp in children:
                label = str(getattr(comp, "label", "") or "").lower()
                if "reveal" not in label:
                    continue
                if bool(getattr(comp, "disabled", False)):
                    continue
                click = getattr(comp, "click", None)
                if not callable(click):
                    continue
                try:
                    # Queued before the click: the reply can arrive before
                    # click() returns.
                    if message_id:
                        self._reveals_awaiting_reply.append(message_id)
                    await click()
                    if message_id:
                        self._reveal_attempted_message_ids.add(message_id)
                    logger.info("Clicked reveal button for message=%s", message_id or "<unknown>")
                    return True
                except Exception as exc:
                    if message_id:
                        self._reveal_attempted_message_ids.add(message_id)
                        if message_id in self._reveals_awaiting_reply:
                            self._reveals_awaiting_reply.remove(message_id)
                    logger.warning(
                        "Failed clicking reveal button for message=%s: %s",
                        message_id or "<unknown>",
                        exc,
                    )
                    return False

        return False

    async def _queue_if_matching(
        self,
        *,
        server_id: str,
        channel_id: str,
        user_id: str,
        flattened: str,
        source: str,
        source_message_id: str | None,
        reference_time: object = None,
        spawn_post: tuple[dict, float | None] | None = None,
    ) -> None:
        matching_block = self._find_user_matching_block(server_id, channel_id, user_id)
        if matching_block is None:
            return

        coords = extract_coordinate(flattened)
        if coords is None:
            return

        lat, lon = coords
        metadata = parse_spawn_metadata(flattened)
        parsed_reference_time = reference_time if isinstance(reference_time, datetime) else None
        despawn_epoch = parse_despawn_epoch(
            flattened,
            reference_time=parsed_reference_time,
        )
        if spawn_post is not None:
            post_metadata, post_despawn = spawn_post
            metadata = {k: v if v is not None else post_metadata.get(k) for k, v in metadata.items()}
            despawn_epoch = despawn_epoch if despawn_epoch is not None else post_despawn

        geofence = matching_block.geofence
        if geofence is not None:
            distance = haversine_km(lat, lon, geofence.latitude, geofence.longitude)
            if distance > geofence.radius_km:
                return

        queued = self.enqueue_coordinate(
            latitude=lat,
            longitude=lon,
            source=source,
            pokemon_name=metadata["pokemon_name"],
            level=metadata["level"],
            cp=metadata["cp"],
            iv_pct=metadata["iv_pct"],
            iv_atk=metadata["iv_atk"],
            iv_def=metadata["iv_def"],
            iv_sta=metadata["iv_sta"],
            despawn_epoch=despawn_epoch,
            matched_block_id=matching_block.id,
            matched_server_id=server_id,
            matched_channel_id=channel_id,
            matched_user_id=user_id,
            source_message_id=source_message_id,
        )

        if queued is not None:
            logger.info(
                "Queued coordinate %.6f, %.6f from guild=%s channel=%s user=%s source=%s (queue=%d)",
                lat,
                lon,
                server_id,
                channel_id,
                user_id,
                source,
                len(self._queue),
            )

    async def handle_discord_message(self, message: object) -> None:
        """Parse/queue coords from a discord.py(-self) message object."""
        guild = getattr(message, "guild", None)
        channel = getattr(message, "channel", None)
        author = getattr(message, "author", None)

        server_id = str(getattr(guild, "id", "")) if guild else ""
        channel_id = str(getattr(channel, "id", "")) if channel else ""
        user_id = str(getattr(author, "id", "")) if author else ""

        if not server_id or not channel_id or not user_id:
            return

        channel_blocks = self._enabled_blocks_for_channel(server_id, channel_id)
        if not channel_blocks:
            return

        content = str(getattr(message, "content", "") or "")
        embeds = []
        for embed in list(getattr(message, "embeds", []) or []):
            embeds.append(embed.to_dict() if hasattr(embed, "to_dict") else {})

        components = []
        for row in list(getattr(message, "components", []) or []):
            row_data = {"components": []}
            for comp in list(getattr(row, "children", []) or getattr(row, "components", []) or []):
                row_data["components"].append(
                    {
                        "label": getattr(comp, "label", None),
                        "custom_id": getattr(comp, "custom_id", None),
                        "url": getattr(comp, "url", None),
                    }
                )
            components.append(row_data)

        flattened = flatten_discord_message_parts(content, embeds, components)
        message_id = str(getattr(message, "id", "") or "")
        if extract_coordinate(flattened) is None:
            if message_id and message_id not in self._spawn_posts:
                created = getattr(message, "created_at", None)
                self._spawn_posts[message_id] = (
                    parse_spawn_metadata(flattened),
                    parse_despawn_epoch(
                        flattened,
                        reference_time=created if isinstance(created, datetime) else None,
                    ),
                )
                while len(self._spawn_posts) > self.settings.queue_max:
                    self._spawn_posts.popitem(last=False)
            await self._maybe_click_reveal_button(message)
            return

        await self._queue_if_matching(
            server_id=server_id,
            channel_id=channel_id,
            user_id=user_id,
            flattened=flattened,
            source="discord",
            source_message_id=message_id or None,
            reference_time=getattr(message, "created_at", None),
            spawn_post=self._spawn_post_for(message),
        )

    def _spawn_post_for(self, reply: object) -> tuple[dict, float | None] | None:
        """The spawn post a coordinates-only reveal reply belongs to, if any."""
        candidates = {
            "reference": getattr(getattr(reply, "reference", None), "message_id", None),
            "interaction": getattr(
                getattr(reply, "interaction_metadata", None), "interacted_message_id", None
            ),
            # The post itself, edited to show its coordinates.
            "edit": getattr(reply, "id", None),
        }
        for how, candidate in candidates.items():
            post_id = str(candidate or "")
            if post_id in self._spawn_posts:
                if post_id in self._reveals_awaiting_reply:
                    self._reveals_awaiting_reply.remove(post_id)
                logger.info("Reveal reply joined to post=%s by %s", post_id, how)
                return self._spawn_posts[post_id]
        # No link on the reply: replies come back in the order we clicked.
        while self._reveals_awaiting_reply:
            post_id = self._reveals_awaiting_reply.popleft()
            if post_id in self._spawn_posts:
                logger.info("Reveal reply joined to post=%s by click order", post_id)
                return self._spawn_posts[post_id]
        return None
