from __future__ import annotations

import asyncio  # noqa: ANYIO_OK
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import functools
import io
import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional, Union, get_args

import aiohttp
from aiohttp import web
import discord
from discord.ext import commands as dpy_commands
from PIL import Image
import pytest

import starboard
from starboard.converters import StarboardExists
import starboard.events as events_mod
import starboard.post_builder as post_builder
import starboard.starboard as starboard_mod
from starboard.starboard import Starboard
from starboard.starboard_entry import FakePayload, StarboardEntry


def _make_png_bytes(color: tuple[int, int, int, int] = (255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_webp_bytes(color: tuple[int, int, int, int] = (20, 160, 220, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), color).save(buf, format="WEBP", lossless=True)
    return buf.getvalue()


@dataclass(frozen=True)
class _FakeAuthor:
    id: int = 42
    display_name: str = "Alice"
    name: str = "alice"
    bot: bool = False
    colour: discord.Colour = field(default_factory=lambda: discord.Colour.teal())
    display_avatar: str = "https://cdn.discordapp.com/avatars/42/avatar.png"

    def is_timed_out(self) -> bool:
        return False


@dataclass(frozen=True)
class _FakeSentMessage:
    id: int
    reactions_added: list[Any] = field(default_factory=list)

    async def add_reaction(self, emoji: Any) -> None:
        self.reactions_added.append(emoji)


@dataclass(frozen=True)
class _RecordedSend:
    content: Optional[str]
    embeds: list[discord.Embed]
    files: list[discord.File]
    files_closed_during_send: list[bool]


class _FakeChannelMixin:
    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def is_nsfw(self) -> bool:
        return self.nsfw

    def permissions_for(self, member: _FakeAuthor) -> discord.Permissions:
        return discord.Permissions(
            send_messages=self.send_messages,
            send_messages_in_threads=self.send_messages_in_threads,
            embed_links=self.embed_links,
            attach_files=self.attach_files,
        )

    async def fetch_message(self, message_id: int) -> _FakeMessage:
        if message_id not in self.messages_by_id:
            raise discord.NotFound(
                response=type("_Resp", (), {"status": 404, "reason": "Not Found"})(),
                message="missing",
            )
        return self.messages_by_id[message_id]

    async def send(
        self,
        content: Optional[str] = None,
        *,
        embeds: Optional[list[discord.Embed]] = None,
        files: Optional[list[discord.File]] = None,
    ) -> _FakeSentMessage:
        recorded_embeds = list(embeds or [])
        recorded_files = list(files or [])
        self.sent_calls.append(
            _RecordedSend(
                content=content,
                embeds=recorded_embeds,
                files=recorded_files,
                files_closed_during_send=[bool(f.fp.closed) for f in recorded_files],
            )
        )
        if self.send_error is not None:
            raise self.send_error
        self._next_sent_id += 1
        return _FakeSentMessage(id=self._next_sent_id)


@dataclass  # noqa: MUTABLE_OK — mutable test double records sent posts and message lookups
class _FakeChannel(_FakeChannelMixin):
    id: int = 100
    name: str = "general"
    guild: Optional[_FakeGuild] = None
    send_messages: bool = True
    send_messages_in_threads: bool = True
    embed_links: bool = True
    attach_files: bool = True
    nsfw: bool = False
    messages_by_id: dict[int, _FakeMessage] = field(default_factory=dict)
    sent_calls: list[_RecordedSend] = field(default_factory=list)
    send_error: Optional[Exception] = None
    _next_sent_id: int = 9000


class _FakeTextChannel(_FakeChannelMixin, discord.TextChannel):
    def __init__(
        self,
        *,
        id: int = 100,
        name: str = "general",
        guild: Optional[_FakeGuild] = None,
        send_messages: bool = True,
        send_messages_in_threads: bool = True,
        embed_links: bool = True,
        attach_files: bool = True,
        nsfw: bool = False,
    ) -> None:
        self.id = id
        self.name = name
        self.guild = guild
        self.send_messages = send_messages
        self.send_messages_in_threads = send_messages_in_threads
        self.embed_links = embed_links
        self.attach_files = attach_files
        self.nsfw = nsfw
        self.messages_by_id: dict[int, _FakeMessage] = {}
        self.sent_calls: list[_RecordedSend] = []
        self.send_error: Optional[Exception] = None
        self._next_sent_id: int = 9000


class _FakeThreadChannel(_FakeChannelMixin, discord.Thread):
    def __init__(
        self,
        *,
        id: int = 200,
        name: str = "starboard-thread",
        guild: Optional[_FakeGuild] = None,
        send_messages: bool = True,
        send_messages_in_threads: bool = True,
        embed_links: bool = True,
        attach_files: bool = True,
        nsfw: bool = False,
    ) -> None:
        self.id = id
        self.name = name
        self.guild = guild
        self.send_messages = send_messages
        self.send_messages_in_threads = send_messages_in_threads
        self.embed_links = embed_links
        self.attach_files = attach_files
        self.nsfw = nsfw
        self.messages_by_id: dict[int, _FakeMessage] = {}
        self.sent_calls: list[_RecordedSend] = []
        self.send_error: Optional[Exception] = None
        self._next_sent_id: int = 9000


@dataclass  # noqa: MUTABLE_OK — mutable state stub mimics discord.py Guild._state
class _FakeState:
    cached_messages: dict[int, _FakeMessage] = field(default_factory=dict)

    def _get_message(self, message_id: int) -> Optional[_FakeMessage]:
        return self.cached_messages.get(message_id)


@dataclass(frozen=True)
class _FakeRole:
    id: int
    name: str = "Role"

    @property
    def mention(self) -> str:
        return f"<@&{self.id}>"


@dataclass  # noqa: MUTABLE_OK — mutable guild double distinguishes text channels from threads
class _FakeGuild:
    id: int = 1
    name: str = "Star Guild"
    owner_id: int = 10
    me: _FakeAuthor = field(default_factory=lambda: _FakeAuthor(id=999, display_name="Bot"))
    filesize_limit: int = 25 * 1024 * 1024
    text_channels: dict[int, Union[_FakeChannel, _FakeTextChannel]] = field(default_factory=dict)
    threads: dict[int, Union[_FakeChannel, _FakeThreadChannel]] = field(default_factory=dict)
    members: dict[int, _FakeAuthor] = field(default_factory=dict)
    roles: dict[int, _FakeRole] = field(default_factory=dict)
    _state: _FakeState = field(default_factory=_FakeState)

    def get_channel(self, channel_id: int) -> Optional[Union[_FakeChannel, _FakeTextChannel]]:
        return self.text_channels.get(channel_id)

    def get_channel_or_thread(
        self, channel_id: int
    ) -> Optional[Union[_FakeChannel, _FakeTextChannel, _FakeThreadChannel]]:
        return self.text_channels.get(channel_id) or self.threads.get(channel_id)

    def get_member(self, user_id: int) -> Optional[_FakeAuthor]:
        return self.members.get(user_id)

    def get_role(self, role_id: int) -> Optional[_FakeRole]:
        return self.roles.get(role_id)


@dataclass  # noqa: MUTABLE_OK — mutable attachment double counts reads
class _FakeAttachment:
    filename: str
    url: str
    content_type: Optional[str] = None
    size: Optional[int] = None
    payload: bytes = b""
    spoiler: bool = False
    read_calls: int = 0

    def is_spoiler(self) -> bool:
        return self.spoiler or self.filename.startswith("SPOILER_")

    async def read(self) -> bytes:
        self.read_calls += 1
        return self.payload


@dataclass  # noqa: MUTABLE_OK — mutable message test double
class _FakeMessage:
    id: int = 500
    channel: Union[_FakeChannel, _FakeTextChannel, _FakeThreadChannel] = field(
        default_factory=_FakeChannel
    )
    author: _FakeAuthor = field(default_factory=_FakeAuthor)
    guild: Optional[_FakeGuild] = None
    system_content: str = ""
    created_at: datetime = field(default_factory=lambda: datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
    jump_url: str = "https://discord.com/channels/1/100/500"
    attachments: list[_FakeAttachment] = field(default_factory=list)
    embeds: list[discord.Embed] = field(default_factory=list)
    stickers: list[Any] = field(default_factory=list)
    reference: Optional[discord.MessageReference] = None
    message_snapshots: list[Any] = field(default_factory=list)
    poll: Optional[Any] = None


@dataclass  # noqa: MUTABLE_OK — fake bot double supports Red cog lifecycle and token lookup
class _FakeBot:
    guilds_by_id: dict[int, _FakeGuild] = field(default_factory=dict)
    imgur_client_id: Optional[str] = "test-id"
    bot_colour: discord.Colour = field(default_factory=lambda: discord.Colour.purple())

    def get_guild(self, guild_id: int) -> Optional[_FakeGuild]:
        return self.guilds_by_id.get(guild_id)

    async def cog_disabled_in_guild(self, cog: object, guild: _FakeGuild) -> bool:
        return False

    async def get_shared_api_tokens(self, service: str) -> Mapping[str, str]:
        if service == "imgur" and self.imgur_client_id is not None:
            return {"client_id": self.imgur_client_id}
        return {}

    async def get_embed_colour(self, channel: _FakeChannel) -> discord.Colour:
        return self.bot_colour

    async def is_owner(self, user: object) -> bool:
        return False


class _FakeTyping:
    def __await__(self):
        async def _noop() -> None:
            return None

        return _noop().__await__()

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


@dataclass  # noqa: MUTABLE_OK — mutable context double records command replies
class _FakeContext:
    bot: _FakeBot
    guild: _FakeGuild
    channel: Union[_FakeChannel, _FakeTextChannel, _FakeThreadChannel]
    author: _FakeAuthor = field(default_factory=_FakeAuthor)
    cog: Optional[Any] = None
    message: Optional[_FakeMessage] = None
    sent_messages: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.message is None:
            self.message = _FakeMessage(
                id=1,
                channel=self.channel,
                author=self.author,
                guild=self.guild,
            )

    def typing(self) -> _FakeTyping:
        return _FakeTyping()

    async def send(self, content: Optional[str] = None, **_: Any) -> _FakeSentMessage:
        self.sent_messages.append(content or "")
        return _FakeSentMessage(id=9999)


@asynccontextmanager
async def _http_test_server(
    routes: dict[tuple[str, str], Callable[[web.Request], Awaitable[web.Response]]],
) -> AsyncIterator[str]:
    app = web.Application()
    for (method, path), handler in routes.items():
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def _make_setup(
    *,
    imgur_client_id: Optional[str] = "test-id",
    starboard_in_thread: bool = False,
) -> tuple[_FakeBot, _FakeGuild, _FakeChannel, Union[_FakeChannel, _FakeThreadChannel], Starboard, StarboardEntry]:
    src_channel = _FakeChannel(id=100, name="showcase")
    star_channel: Union[_FakeChannel, _FakeThreadChannel] = (
        _FakeThreadChannel(id=200, name="starboard-thread")
        if starboard_in_thread
        else _FakeChannel(id=200, name="starboard")
    )
    guild = _FakeGuild(
        id=1,
        name="Star Guild",
        text_channels={100: src_channel} if starboard_in_thread else {100: src_channel, 200: star_channel},
        threads={200: star_channel} if starboard_in_thread else {},
        members={
            42: _FakeAuthor(id=42, display_name="Alice", name="alice"),
            99: _FakeAuthor(id=99, display_name="Reactor", name="reactor"),
        },
    )
    src_channel.guild = guild
    star_channel.guild = guild
    bot = _FakeBot(guilds_by_id={1: guild}, imgur_client_id=imgur_client_id)
    cog = Starboard(bot)
    entry = StarboardEntry(
        name="main",
        guild=guild.id,
        channel=star_channel.id,
        emoji="⭐",
        threshold=1,
        enabled=True,
        colour="user",
    )
    cog.starboards[guild.id] = {"main": entry}
    return bot, guild, src_channel, star_channel, cog, entry


async def test_cog_load_and_unload_manage_aiohttp_session_safely() -> None:
    bot = _FakeBot()
    cog = Starboard(bot)

    assert cog.session is None
    assert cog._imgur_missing_warned is False
    assert not cog.ready.is_set()

    # Unloading before cog_load must not raise AttributeError on init_task/session.
    await cog.cog_unload()

    await cog.cog_load()
    assert isinstance(cog.session, aiohttp.ClientSession)
    assert not cog.session.closed
    assert cog.ready.is_set()

    await cog.cog_unload()
    assert not cog.ready.is_set()
    assert cog.session.closed

    # Idempotent unload when already closed.
    await cog.cog_unload()

    # Guard also cancels init_task when present.
    await cog.cog_load()
    cog.init_task = asyncio.create_task(asyncio.sleep(60))
    await cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await cog.init_task
    assert cog.init_task.cancelled()

    # Active cleanup_loop is cancelled on cog_unload when purge_time is configured.
    await cog.config.purge_time.set(604800)
    await cog.cog_load()
    await asyncio.sleep(0)
    assert cog.cleanup_loop is not None
    assert not cog.cleanup_loop.done()
    cleanup_task = cog.cleanup_loop
    await cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await cleanup_task
    assert cleanup_task.cancelled()


async def test_thread_starboard_permissions_and_format_starboard() -> None:
    # 1) Thread starboard skips when send_messages=True but send_messages_in_threads=False.
    _bot, guild, src_channel, star_thread, cog, entry = _make_setup(
        imgur_client_id=None,
        starboard_in_thread=True,
    )
    assert isinstance(star_thread, discord.Thread)
    star_thread.send_messages = True
    star_thread.send_messages_in_threads = False
    src_channel.messages_by_id[800] = _FakeMessage(
        id=800,
        channel=src_channel,
        author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
        system_content="Thread perm check",
        jump_url="https://discord.com/channels/1/100/800",
    )

    await cog.cog_load()
    try:
        payload = FakePayload(
            guild_id=guild.id,
            channel_id=src_channel.id,
            message_id=800,
            user_id=99,
            emoji=discord.PartialEmoji.from_str("⭐"),
            event_type="REACTION_ADD",
        )
        await cog._update_stars(payload)
        assert star_thread.sent_calls == []

        # 2) Thread starboard posts when send_messages=False but send_messages_in_threads=True.
        star_thread.send_messages = False
        star_thread.send_messages_in_threads = True
        await cog._update_stars(payload)
        assert len(star_thread.sent_calls) == 1

        # 3) format_starboard displays thread channel mention (<#id>), not deleted_channel.
        ctx = _FakeContext(bot=_bot, guild=guild, channel=src_channel)
        embed_thread = await cog.format_starboard(ctx, entry)
        desc = embed_thread.description or ""
        assert f"<#{star_thread.id}>" in desc
        assert "deleted_channel" not in desc
    finally:
        await cog.cog_unload()


async def test_format_starboard_and_api_token_listener() -> None:
    bot, guild, src_channel, _star_channel, cog, entry = _make_setup(imgur_client_id=None)
    ctx = _FakeContext(bot=bot, guild=guild, channel=src_channel)

    embed_unset = await cog.format_starboard(ctx, entry)
    assert "Imgur API: **Not configured**" in (embed_unset.description or "")

    bot.imgur_client_id = "client-xyz"
    embed_set = await cog.format_starboard(ctx, entry)
    assert "Imgur API: **Configured**" in (embed_set.description or "")

    cog._imgur_missing_warned = True
    await cog.on_red_api_tokens_update("github", {"token": "abc"})
    assert cog._imgur_missing_warned is True

    await cog.on_red_api_tokens_update("imgur", {"client_id": "client-xyz"})
    assert cog._imgur_missing_warned is False


async def test_update_stars_sends_imgur_embeds_and_closes_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, guild, src_channel, star_thread, cog, entry = _make_setup(
        imgur_client_id="test-id",
        starboard_in_thread=True,
    )
    assert guild.get_channel(star_thread.id) is None
    assert guild.get_channel_or_thread(star_thread.id) is star_thread

    uploaded_files: list[tuple[Optional[str], bytes]] = []

    async def handle_imgur(request: web.Request) -> web.Response:
        assert request.headers.get("Authorization") == "Client-ID test-id"
        post_data = await request.post()
        field_obj = post_data["image"]
        uploaded_files.append((field_obj.filename, field_obj.file.read()))
        return web.json_response({"data": {"link": "https://i.imgur.com/mockwebp.png"}, "success": True})

    parent_msg = _FakeMessage(
        id=400,
        channel=src_channel,
        author=_FakeAuthor(id=77, display_name="Bob", name="bob"),
        system_content="Original question",
        jump_url="https://discord.com/channels/1/100/400",
    )
    src_channel.messages_by_id[400] = parent_msg

    webp_bytes = _make_webp_bytes()
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    rich_embed = discord.Embed(title="Release Card", description="Changelog summary")
    starred_msg = _FakeMessage(
        id=500,
        channel=src_channel,
        author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
        system_content="Look at this clip and image!",
        attachments=[
            _FakeAttachment(
                filename="pic.webp",
                url="https://cdn.discordapp.com/attachments/1/100/pic.webp?ex=1",
                content_type="image/webp",
                size=len(webp_bytes),
                payload=webp_bytes,
            ),
            _FakeAttachment(
                filename="clip.mp4",
                url="https://cdn.discordapp.com/attachments/1/100/clip.mp4?ex=1",
                content_type="video/mp4",
                size=len(mp4_bytes),
                payload=mp4_bytes,
            ),
        ],
        embeds=[rich_embed],
        reference=discord.MessageReference(message_id=400, channel_id=src_channel.id, guild_id=guild.id),
    )
    src_channel.messages_by_id[500] = starred_msg

    await cog.cog_load()
    try:
        async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
            monkeypatch.setattr(
                events_mod,
                "build_starboard_post",
                functools.partial(post_builder.build_starboard_post, upload_url=f"{base_url}/3/image"),
            )
            payload = FakePayload(
                guild_id=guild.id,
                channel_id=src_channel.id,
                message_id=starred_msg.id,
                user_id=99,
                emoji=discord.PartialEmoji.from_str("⭐"),
                event_type="REACTION_ADD",
            )
            await cog._update_stars(payload)

            assert len(uploaded_files) == 1
            assert uploaded_files[0][0] == "pic.png"
            assert uploaded_files[0][1].startswith(b"\x89PNG\r\n\x1a\n")

            assert len(star_thread.sent_calls) == 1
            sent = star_thread.sent_calls[0]
            assert sent.content == "⭐ **#1**"
            assert any(em.image and em.image.url == "https://i.imgur.com/mockwebp.png" for em in sent.embeds)
            assert any(em.title == "Release Card" and em.description == "Changelog summary" for em in sent.embeds)
            reply_field = next(f for f in sent.embeds[0].fields if f.name == "Replying to Bob")
            assert "Original question" in reply_field.value
            assert parent_msg.jump_url in reply_field.value

            assert len(sent.files) == 1
            assert sent.files[0].filename == "clip.mp4"
            assert sent.files_closed_during_send == [False]
            assert sent.files[0].fp.closed is True

            assert entry.starred_messages == 1
            assert entry.stars_added == 1
            saved = await cog.config.guild(guild).starboards()
            assert saved["main"]["starred_messages"] == 1

            # Files must also close if star_channel.send raises.
            msg_err = _FakeMessage(
                id=501,
                channel=src_channel,
                author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
                system_content="Failure path",
                attachments=[
                    _FakeAttachment(
                        filename="err.mp4",
                        url="https://cdn.discordapp.com/attachments/1/100/err.mp4",
                        content_type="video/mp4",
                        size=len(mp4_bytes),
                        payload=mp4_bytes,
                    )
                ],
            )
            src_channel.messages_by_id[501] = msg_err
            star_thread.send_error = RuntimeError("discord send failure")
            with pytest.raises(RuntimeError, match="discord send failure"):
                await cog._update_stars(
                    FakePayload(
                        guild_id=guild.id,
                        channel_id=src_channel.id,
                        message_id=501,
                        user_id=99,
                        emoji=discord.PartialEmoji.from_str("⭐"),
                        event_type="REACTION_ADD",
                    )
                )
            failed_send = star_thread.sent_calls[-1]
            assert len(failed_send.files) == 1
            assert failed_send.files_closed_during_send == [False]
            assert failed_send.files[0].fp.closed is True
    finally:
        await cog.cog_unload()


async def test_missing_imgur_client_id_warns_once_until_tokens_update(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _bot, guild, src_channel, star_channel, cog, _entry = _make_setup(imgur_client_id=None)
    png_bytes = _make_png_bytes()

    for msg_id in (601, 602, 603, 604):
        src_channel.messages_by_id[msg_id] = _FakeMessage(
            id=msg_id,
            channel=src_channel,
            author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
            system_content=f"Message {msg_id}",
            jump_url=f"https://discord.com/channels/1/100/{msg_id}",
            attachments=[
                _FakeAttachment(
                    filename=f"img_{msg_id}.png",
                    url=f"https://cdn.discordapp.com/attachments/1/100/img_{msg_id}.png",
                    content_type="image/png",
                    size=len(png_bytes),
                    payload=png_bytes,
                )
            ],
        )

    await cog.cog_load()
    try:
        with caplog.at_level(logging.WARNING, logger="red.trusty-cogs.Starboard"):
            await cog._update_stars(
                FakePayload(
                    guild_id=guild.id,
                    channel_id=src_channel.id,
                    message_id=601,
                    user_id=99,
                    emoji=discord.PartialEmoji.from_str("⭐"),
                    event_type="REACTION_ADD",
                )
            )
            await cog._update_stars(
                FakePayload(
                    guild_id=guild.id,
                    channel_id=src_channel.id,
                    message_id=602,
                    user_id=99,
                    emoji=discord.PartialEmoji.from_str("⭐"),
                    event_type="REACTION_ADD",
                )
            )

            warnings = [
                rec.getMessage()
                for rec in caplog.records
                if rec.levelno == logging.WARNING and "Imgur API client_id is not configured" in rec.getMessage()
            ]
            assert len(warnings) == 1
            assert cog._imgur_missing_warned is True

            # Non-imgur token updates must NOT clear the warning guard.
            await cog.on_red_api_tokens_update("youtube", {"api_key": "yt"})
            assert cog._imgur_missing_warned is True
            await cog._update_stars(
                FakePayload(
                    guild_id=guild.id,
                    channel_id=src_channel.id,
                    message_id=603,
                    user_id=99,
                    emoji=discord.PartialEmoji.from_str("⭐"),
                    event_type="REACTION_ADD",
                )
            )
            warnings = [
                rec.getMessage()
                for rec in caplog.records
                if rec.levelno == logging.WARNING and "Imgur API client_id is not configured" in rec.getMessage()
            ]
            assert len(warnings) == 1

            # Updating imgur tokens clears the guard so a missing key warns again on next star.
            await cog.on_red_api_tokens_update("imgur", {})
            assert cog._imgur_missing_warned is False
            await cog._update_stars(
                FakePayload(
                    guild_id=guild.id,
                    channel_id=src_channel.id,
                    message_id=604,
                    user_id=99,
                    emoji=discord.PartialEmoji.from_str("⭐"),
                    event_type="REACTION_ADD",
                )
            )
            warnings = [
                rec.getMessage()
                for rec in caplog.records
                if rec.levelno == logging.WARNING and "Imgur API client_id is not configured" in rec.getMessage()
            ]
            assert len(warnings) == 2

        assert len(star_channel.sent_calls) == 4
        assert all(sent.files[0].fp.closed for sent in star_channel.sent_calls)
    finally:
        await cog.cog_unload()


async def test_build_embed_compat_wrapper_returns_embeds_and_closes_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bot, guild, src_channel, _star_channel, cog, entry = _make_setup(imgur_client_id=None)
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    msg = _FakeMessage(
        id=700,
        channel=src_channel,
        author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
        system_content="Compat wrapper check",
        attachments=[
            _FakeAttachment(
                filename="clip.mp4",
                url="https://cdn.discordapp.com/attachments/1/100/clip.mp4",
                content_type="video/mp4",
                size=len(mp4_bytes),
                payload=mp4_bytes,
            )
        ],
    )

    captured_posts: list[post_builder.StarboardPost] = []
    orig_builder = cog._build_starboard_post

    async def spy_build_starboard_post(
        g: discord.Guild,
        sc: Any,
        m: discord.Message,
        sb: StarboardEntry,
    ) -> post_builder.StarboardPost:
        post = await orig_builder(g, sc, m, sb)
        captured_posts.append(post)
        return post

    monkeypatch.setattr(cog, "_build_starboard_post", spy_build_starboard_post)

    await cog.cog_load()
    try:
        embeds = await cog._build_embed(guild, msg, entry)
    finally:
        await cog.cog_unload()

    assert len(captured_posts) == 1
    post = captured_posts[0]
    assert embeds == post.embeds
    assert len(embeds) == 1
    assert "Compat wrapper check" in (embeds[0].description or "")
    assert len(post.files) == 1
    assert post.files[0].filename == "clip.mp4"
    assert post.files[0].fp.closed is True


async def test_starboard_downloader_layout_and_cog_registration() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    root_info = json.loads((repo_root / "info.json").read_text(encoding="utf-8"))
    cog_info = json.loads((repo_root / "starboard" / "info.json").read_text(encoding="utf-8"))

    assert root_info.get("type") != "COG"
    assert cog_info["name"] == "Starboard"
    assert cog_info["type"] == "COG"

    dpy_bot = dpy_commands.Bot(command_prefix="!", intents=discord.Intents.none())
    try:
        await starboard.setup(dpy_bot)

        cog = dpy_bot.get_cog("Starboard")
        assert isinstance(cog, Starboard)
        assert cog.qualified_name == "Starboard"
        assert cog.config._cog_name == "Starboard"
        assert cog.config._identifier == 356488795

        expected_commands = (
            "starboard",
            "starboard purge",
            "starboard info",
            "starboard list",
            "starboard create",
            "starboard add",
            "starboard cleanup",
            "starboard remove",
            "starboard delete",
            "starboard del",
            "starboard allowlist add",
            "starboard allowlist remove",
            "starboard whitelist add",
            "starboard blocklist add",
            "starboard blocklist remove",
            "starboard blacklist add",
            "starboard inherit",
            "starboard channel",
            "starboard toggle",
            "starboard selfstar",
            "starboard autostar",
            "starboard colour",
            "starboard color",
            "starboard emoji",
            "starboard threshold",
            "star",
            "unstar",
        )
        for cmd_name in expected_commands:
            cmd = dpy_bot.get_command(cmd_name)
            assert cmd is not None, f"Missing command: {cmd_name}"
            assert cmd.cog is cog

        for removed_name in (
            "starboard-new",
            "starboardnew",
            "star-new",
            "starnew",
            "unstar-new",
            "unstarnew",
        ):
            assert dpy_bot.get_command(removed_name) is None, (
                f"Unexpected legacy-new command: {removed_name}"
            )
    finally:
        await dpy_bot.close()


async def test_empty_guild_starboards_dict_handled_gracefully_across_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, guild, src_channel, star_channel, cog, _entry = _make_setup(imgur_client_id=None)
    cog.starboards[guild.id] = {}
    ctx = _FakeContext(bot=bot, guild=guild, channel=src_channel, cog=cog)
    target_msg = _FakeMessage(id=500, channel=src_channel, guild=guild)

    menu_calls: list[list[object]] = []

    class _SpySimpleMenu:
        def __init__(self, pages: list[object], **kwargs: object) -> None:
            menu_calls.append(list(pages))

        async def start(self, menu_ctx: object) -> None:
            raise AssertionError("SimpleMenu.start should not be called when guild has no starboards")

    monkeypatch.setattr(starboard_mod, "SimpleMenu", _SpySimpleMenu)

    with pytest.raises(dpy_commands.BadArgument, match="(?i)no starboards"):
        await StarboardExists().convert(ctx, "main")

    await cog.starboard_info.callback(cog, ctx)
    assert menu_calls == []
    assert "no starboards" in ctx.sent_messages[-1].lower()

    await cog.cleanup.callback(cog, ctx)
    assert "no starboards" in ctx.sent_messages[-1].lower()

    await cog.remove_starboard.callback(cog, ctx, None)
    assert "no starboards" in ctx.sent_messages[-1].lower()

    await cog.toggle_starboard.callback(cog, ctx, None)
    assert "no starboards" in ctx.sent_messages[-1].lower()

    await cog.star.callback(cog, ctx, None, target_msg)
    assert "no starboards" in ctx.sent_messages[-1].lower()
    assert star_channel.sent_calls == []

    await cog.unstar.callback(cog, ctx, None, target_msg)
    assert "no starboards" in ctx.sent_messages[-1].lower()
    assert star_channel.sent_calls == []

    await cog.set_emoji.callback(cog, ctx, None, "🌟")
    assert "no starboards" in ctx.sent_messages[-1].lower()

    await cog.set_threshold.callback(cog, ctx, None, 3)
    assert "no starboards" in ctx.sent_messages[-1].lower()


async def test_set_emoji_stores_partial_emoji_and_matches_reaction_events() -> None:
    bot, guild, src_channel, star_channel, cog, entry = _make_setup(imgur_client_id=None)
    ctx = _FakeContext(bot=bot, guild=guild, channel=src_channel, cog=cog)
    src_channel.messages_by_id[501] = _FakeMessage(
        id=501,
        channel=src_channel,
        guild=guild,
        author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
        system_content="React after emoji change",
        jump_url="https://discord.com/channels/1/100/501",
    )
    src_channel.messages_by_id[502] = _FakeMessage(
        id=502,
        channel=src_channel,
        guild=guild,
        author=_FakeAuthor(id=42, display_name="Alice", name="alice"),
        system_content="React after custom emoji change",
        jump_url="https://discord.com/channels/1/100/502",
    )

    await cog.cog_load()
    try:
        await cog.set_emoji.callback(cog, ctx, entry, "🌟")
        assert isinstance(entry.emoji, discord.PartialEmoji)
        assert entry.emoji == discord.PartialEmoji.from_str("🌟")

        await cog._update_stars(
            FakePayload(
                guild_id=guild.id,
                channel_id=src_channel.id,
                message_id=501,
                user_id=99,
                emoji=discord.PartialEmoji.from_str("🌟"),
                event_type="REACTION_ADD",
            )
        )
        assert len(star_channel.sent_calls) == 1
        assert "🌟" in (star_channel.sent_calls[0].content or "")

        custom_str = "<:customstar:123456789>"
        await cog.set_emoji.callback(cog, ctx, entry, custom_str)
        assert isinstance(entry.emoji, discord.PartialEmoji)
        assert entry.emoji == discord.PartialEmoji.from_str(custom_str)

        await cog._update_stars(
            FakePayload(
                guild_id=guild.id,
                channel_id=src_channel.id,
                message_id=502,
                user_id=99,
                emoji=discord.PartialEmoji.from_str(custom_str),
                event_type="REACTION_ADD",
            )
        )
        assert len(star_channel.sent_calls) == 2
        assert custom_str in (star_channel.sent_calls[1].content or "")
    finally:
        await cog.cog_unload()


async def test_cleanup_removes_deleted_boards_and_stale_lists_preserving_threads() -> None:
    bot, guild, src_channel, star_channel, cog, _entry = _make_setup(imgur_client_id=None)
    star_thread = _FakeThreadChannel(id=300, name="starboard-thread", guild=guild)
    blocked_thread = _FakeThreadChannel(id=301, name="blocked-thread", guild=guild)
    allowed_thread = _FakeThreadChannel(id=302, name="allowed-thread", guild=guild)
    vip_role = _FakeRole(id=401, name="VIP")

    guild.threads[300] = star_thread
    guild.threads[301] = blocked_thread
    guild.threads[302] = allowed_thread
    guild.roles[401] = vip_role

    cog.starboards[guild.id] = {
        "deleted_one": StarboardEntry(name="deleted_one", guild=guild.id, channel=9991),
        "deleted_two": StarboardEntry(name="deleted_two", guild=guild.id, channel=9992),
        "thread_board": StarboardEntry(
            name="thread_board",
            guild=guild.id,
            channel=star_thread.id,
            blacklist=[9001, 9002, blocked_thread.id, 9003, 9004, vip_role.id],
            whitelist=[9101, 9102, src_channel.id, allowed_thread.id, 9103, 9104],
        ),
        "text_board": StarboardEntry(name="text_board", guild=guild.id, channel=star_channel.id),
    }
    await cog._save_starboards(guild)

    ctx = _FakeContext(bot=bot, guild=guild, channel=src_channel, cog=cog)
    await cog.cleanup.callback(cog, ctx)

    assert set(cog.starboards[guild.id].keys()) == {"thread_board", "text_board"}
    thread_board = cog.starboards[guild.id]["thread_board"]
    assert thread_board.blacklist == [blocked_thread.id, vip_role.id]
    assert thread_board.whitelist == [src_channel.id, allowed_thread.id]

    saved = await cog.config.guild(guild).starboards()
    assert set(saved.keys()) == {"thread_board", "text_board"}
    assert "8 channels and roles" in ctx.sent_messages[-1]
    assert "2 boards" in ctx.sent_messages[-1]


async def test_thread_channel_commands_whitelist_nsfw_guard_and_format_starboard_pagination() -> None:
    bot, guild, src_channel, star_channel, cog, entry = _make_setup(imgur_client_id=None)
    star_thread = _FakeThreadChannel(id=300, name="starboard-thread", guild=guild)
    guild.threads[300] = star_thread
    ctx = _FakeContext(bot=bot, guild=guild, channel=src_channel, cog=cog)

    setup_ann = cog.setup_starboard.clean_params["channel"].annotation
    change_ann = cog.change_channel.clean_params["channel"].annotation
    assert discord.Thread in get_args(setup_ann)
    assert discord.Thread in get_args(change_ann)

    # 1) setup_starboard checks send_messages_in_threads for Thread targets.
    star_thread.send_messages = True
    star_thread.send_messages_in_threads = False
    await cog.setup_starboard.callback(cog, ctx, "threadboard", star_thread)
    assert "threadboard" not in cog.starboards[guild.id]
    assert star_thread.mention in ctx.sent_messages[-1]

    star_thread.send_messages = False
    star_thread.send_messages_in_threads = True
    await cog.setup_starboard.callback(cog, ctx, "threadboard", star_thread)
    assert "threadboard" in cog.starboards[guild.id]
    assert cog.starboards[guild.id]["threadboard"].channel == star_thread.id

    # 2) change_channel checks send_messages_in_threads for Thread targets.
    star_thread.send_messages = True
    star_thread.send_messages_in_threads = False
    await cog.change_channel.callback(cog, ctx, entry, star_thread)
    assert entry.channel == star_channel.id

    star_thread.send_messages = False
    star_thread.send_messages_in_threads = True
    await cog.change_channel.callback(cog, ctx, entry, star_thread)
    assert entry.channel == star_thread.id

    # 3) whitelist_add handles NSFW TextChannel when star_channel is None or a Thread.
    nsfw_src_1 = _FakeTextChannel(id=101, name="nsfw-1", guild=guild, nsfw=True)
    nsfw_src_2 = _FakeTextChannel(id=102, name="nsfw-2", guild=guild, nsfw=True)
    nsfw_src_3 = _FakeTextChannel(id=103, name="nsfw-3", guild=guild, nsfw=True)

    entry.channel = 9999  # deleted / missing starboard channel
    await cog.whitelist_add.callback(cog, ctx, entry, nsfw_src_1)
    assert nsfw_src_1.id in entry.whitelist

    entry.channel = star_thread.id
    star_thread.nsfw = False
    await cog.whitelist_add.callback(cog, ctx, entry, nsfw_src_2)
    assert nsfw_src_2.id in entry.whitelist
    assert "NSFW" in ctx.sent_messages[-1]

    ctx.sent_messages.clear()
    star_thread.nsfw = True
    await cog.whitelist_add.callback(cog, ctx, entry, nsfw_src_3)
    assert nsfw_src_3.id in entry.whitelist
    assert all("NSFW" not in m for m in ctx.sent_messages)

    # 4) format_starboard paginates > 2048-char text without duplicating msg.
    entry.whitelist.clear()
    many_channels: list[int] = []
    for idx in range(250):
        cid = 5000 + idx
        guild.text_channels[cid] = _FakeChannel(id=cid, name=f"chan-{idx}", guild=guild)
        many_channels.append(cid)
    entry.blacklist = many_channels

    embed = await cog.format_starboard(ctx, entry)
    desc = embed.description or ""
    assert 1024 < len(desc) <= 2048
    assert desc.count(f"Name: **{entry.name}**") == 1
    assert len(embed.fields) >= 1
    assert all(len(f.value) <= 1024 for f in embed.fields)

    combined = desc + "".join(f.value for f in embed.fields)
    assert combined.count(f"Name: **{entry.name}**") == 1
    for cid in many_channels:
        assert f"<#{cid}>" in combined
