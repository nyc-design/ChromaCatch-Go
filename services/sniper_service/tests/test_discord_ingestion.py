from datetime import UTC, datetime, timedelta

import pytest

from sniper_service.main import service
from sniper_service.models import WatchBlock


class FakeGuild:
    def __init__(self, gid: str):
        self.id = gid


class FakeChannel:
    def __init__(self, cid: str):
        self.id = cid


class FakeAuthor:
    def __init__(self, uid: str):
        self.id = uid


class FakeEmbed:
    def __init__(self, description: str):
        self.description = description

    def to_dict(self):
        return {"description": self.description}


class FakeButton:
    def __init__(self, label: str):
        self.label = label
        self.custom_id = "reveal_btn"
        self.disabled = False
        self.clicked = False

    async def click(self):
        self.clicked = True


class FakeRow:
    def __init__(self, children):
        self.children = children


class FakeMessage:
    def __init__(self, *, message_id: str, content: str, components=None, embeds=None):
        self.id = message_id
        self.guild = FakeGuild("111")
        self.channel = FakeChannel("222")
        self.author = FakeAuthor("333")
        self.content = content
        self.components = components or []
        self.embeds = embeds or []
        self.created_at = datetime.now(UTC)


def setup_function() -> None:
    service.replace_watch_blocks(
        [WatchBlock(id="wb-1", server_id="111", channel_id="222", user_ids=["333"])]
    )
    service.clear_queue()
    service._reveal_attempted_message_ids.clear()  # type: ignore[attr-defined]
    service._spawn_posts.clear()  # type: ignore[attr-defined]
    service._reveals_awaiting_reply.clear()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_message_without_coords_clicks_reveal_button():
    button = FakeButton("Reveal")
    message = FakeMessage(
        message_id="msg-reveal",
        content="Spawn alert incoming",
        components=[FakeRow([button])],
    )

    await service.handle_discord_message(message)

    assert button.clicked is True
    assert service.queue_size == 0


@pytest.mark.asyncio
async def test_message_edit_payload_with_coords_is_queued():
    future_epoch = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    message = FakeMessage(
        message_id="msg-coords-meta",
        content=f"Pikachu CP 1234 L35 IV 96% (15/14/14) Despawn <t:{future_epoch}:R>",
        embeds=[FakeEmbed("37.774900, -122.419400 (05:00)")],
    )

    await service.handle_discord_message(message)

    state = service.queue_state()
    assert state.size == 1
    assert state.items[0].latitude == 37.7749
    assert state.items[0].longitude == -122.4194
    assert state.items[0].pokemon_name == "Pikachu"
    assert state.items[0].cp == 1234
    assert state.items[0].level == 35
    assert state.items[0].iv_pct == 96.0
    assert state.items[0].iv_atk == 15
    assert state.items[0].iv_def == 14
    assert state.items[0].iv_sta == 14


def _spawn_post(message_id: str, name: str, despawn_epoch: int) -> FakeMessage:
    return FakeMessage(
        message_id=message_id,
        content=(
            f"**{name}** (05:05) (<t:{despawn_epoch}:R>)\n"
            "**<:Iv:1> 💯** (15/15/15) **<:Cp:2> 453** **<:Lv:3> 16**"
        ),
        components=[FakeRow([FakeButton("Reveal")])],
    )


class FakeReference:
    def __init__(self, message_id: str):
        self.message_id = message_id


@pytest.mark.asyncio
async def test_reveal_reply_takes_its_details_from_the_post_it_references():
    future_epoch = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    await service.handle_discord_message(_spawn_post("post-a", "Mareep", future_epoch))
    await service.handle_discord_message(_spawn_post("post-b", "Bagon", future_epoch + 60))

    reply = FakeMessage(message_id="reply-b", content="29.424100, -98.493600")
    reply.reference = FakeReference("post-b")
    await service.handle_discord_message(reply)

    item = service.queue_state().items[0]
    assert item.pokemon_name == "Bagon"
    assert item.iv_pct == 100.0
    assert item.level == 16
    assert item.despawn_epoch == future_epoch + 60


@pytest.mark.asyncio
async def test_unlinked_reveal_replies_are_matched_in_click_order():
    future_epoch = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    await service.handle_discord_message(_spawn_post("post-a", "Mareep", future_epoch))
    await service.handle_discord_message(_spawn_post("post-b", "Bagon", future_epoch + 60))

    await service.handle_discord_message(
        FakeMessage(message_id="reply-1", content="35.281900, -80.821600")
    )
    await service.handle_discord_message(
        FakeMessage(message_id="reply-2", content="29.424100, -98.493600")
    )

    names = [item.pokemon_name for item in service.queue_state().items]
    assert names == ["Mareep", "Bagon"]


@pytest.mark.asyncio
async def test_reply_with_no_known_post_is_still_queued():
    await service.handle_discord_message(
        FakeMessage(message_id="reply-x", content="35.281900, -80.821600")
    )

    item = service.queue_state().items[0]
    assert item.pokemon_name is None
    assert item.despawn_epoch is None
