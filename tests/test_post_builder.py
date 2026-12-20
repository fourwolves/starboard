# noqa: SIZE_OK — comprehensive Task 2 starboard post builder test suite
from __future__ import annotations

import asyncio  # noqa: ANYIO_OK
from collections.abc import Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import io
from typing import AsyncIterator, Awaitable, Callable, Optional

import aiohttp
from aiohttp import web
import discord
from PIL import Image
import pytest

import starboard_new.post_builder as post_builder
from starboard_new.post_builder import (
    IMGUR_CONCURRENCY,
    IMGUR_MAX_BYTES,
    StarboardPost,
    build_starboard_post,
)
from starboard_new.starboard_entry import StarboardEntry


def _make_png_bytes(color: tuple[int, int, int, int] = (255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_webp_bytes(color: tuple[int, int, int, int] = (10, 180, 230, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), color).save(buf, format="WEBP", lossless=True)
    return buf.getvalue()


def _close_post_files(post: StarboardPost) -> None:
    for f in post.files:
        f.close()


@dataclass(frozen=True)
class _FakeAuthor:
    id: int = 42
    display_name: str = "Alice"
    name: str = "alice"
    colour: discord.Colour = field(default_factory=lambda: discord.Colour.teal())
    display_avatar: str = "https://cdn.discordapp.com/avatars/42/avatar.png"


@dataclass  # noqa: MUTABLE_OK — mutable test double records fetch_message calls
class _FakeChannel:
    id: int = 100
    name: str = "general"
    guild: Optional[_FakeGuild] = None
    attach_files: bool = True
    messages_by_id: dict[int, _FakeMessage] = field(default_factory=dict)
    fetch_calls: list[int] = field(default_factory=list)
    fetch_error: Optional[Exception] = None

    def permissions_for(self, member: _FakeAuthor) -> discord.Permissions:
        return discord.Permissions(send_messages=True, embed_links=True, attach_files=self.attach_files)

    async def fetch_message(self, message_id: int) -> _FakeMessage:
        self.fetch_calls.append(message_id)
        if self.fetch_error is not None:
            raise self.fetch_error
        if message_id not in self.messages_by_id:
            raise discord.NotFound(response=type("_Resp", (), {"status": 404, "reason": "Not Found"})(), message="missing")
        return self.messages_by_id[message_id]


@dataclass  # noqa: MUTABLE_OK — mutable test double tracks channel map and filesize limit
class _FakeGuild:
    id: int = 1
    name: str = "Test Guild"
    me: _FakeAuthor = field(default_factory=lambda: _FakeAuthor(id=999, display_name="Bot"))
    filesize_limit: int = 25 * 1024 * 1024
    channels: dict[int, _FakeChannel] = field(default_factory=dict)

    def get_channel_or_thread(self, channel_id: int) -> Optional[_FakeChannel]:
        return self.channels.get(channel_id)

    def get_channel(self, channel_id: int) -> Optional[_FakeChannel]:
        return self.channels.get(channel_id)


@dataclass  # noqa: MUTABLE_OK — mutable test double counts attachment read() invocations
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


@dataclass  # noqa: MUTABLE_OK — mutable test double counts sticker read() invocations
class _FakeSticker:
    name: str
    format: discord.StickerFormatType
    url: str
    payload: Optional[bytes] = None
    read_calls: int = 0
    fail_read: bool = False

    async def read(self) -> bytes:
        self.read_calls += 1
        if self.fail_read or self.payload is None:
            raise discord.HTTPException(
                response=type("_Resp", (), {"status": 500, "reason": "Error"})(),
                message="sticker read failed",
            )
        return self.payload


@dataclass(frozen=True)
class _FakeSnapshot:
    content: str = ""
    attachments: list[_FakeAttachment] = field(default_factory=list)
    stickers: list[_FakeSticker] = field(default_factory=list)
    embeds: list[discord.Embed] = field(default_factory=list)


@dataclass  # noqa: MUTABLE_OK — mutable message test double
class _FakeMessage:
    id: int = 500
    channel: _FakeChannel = field(default_factory=_FakeChannel)
    author: _FakeAuthor = field(default_factory=_FakeAuthor)
    system_content: str = ""
    created_at: datetime = field(default_factory=lambda: datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
    jump_url: str = "https://discord.com/channels/1/100/500"
    attachments: list[_FakeAttachment] = field(default_factory=list)
    embeds: list[discord.Embed] = field(default_factory=list)
    stickers: list[_FakeSticker] = field(default_factory=list)
    reference: Optional[discord.MessageReference] = None
    message_snapshots: list[_FakeSnapshot] = field(default_factory=list)
    poll: Optional[discord.Poll] = None


@dataclass  # noqa: MUTABLE_OK — fake bot holds configurable API tokens and embed colour
class _FakeBot:
    imgur_client_id: Optional[str] = "test-id"
    bot_colour: discord.Colour = field(default_factory=lambda: discord.Colour.purple())

    async def get_shared_api_tokens(self, service: str) -> Mapping[str, str]:
        if service == "imgur" and self.imgur_client_id is not None:
            return {"client_id": self.imgur_client_id}
        return {}

    async def get_embed_colour(self, channel: _FakeChannel) -> discord.Colour:
        return self.bot_colour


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


def _make_context(
    *,
    attach_files: bool = True,
    imgur_client_id: Optional[str] = "test-id",
    colour: str | int = "user",
    filesize_limit: int = 25 * 1024 * 1024,
) -> tuple[_FakeBot, _FakeGuild, _FakeChannel, _FakeChannel, StarboardEntry]:
    source_channel = _FakeChannel(id=100, name="showcase", attach_files=attach_files)
    star_channel = _FakeChannel(id=200, name="starboard", attach_files=attach_files)
    guild = _FakeGuild(
        id=1,
        name="Star Guild",
        filesize_limit=filesize_limit,
        channels={100: source_channel, 200: star_channel},
    )
    source_channel.guild = guild
    star_channel.guild = guild
    bot = _FakeBot(imgur_client_id=imgur_client_id)
    entry = StarboardEntry(guild=1, channel=200, colour=colour)
    return bot, guild, source_channel, star_channel, entry


async def test_multi_image_grid_and_no_text_duplication() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    active_uploads = 0
    max_active_uploads = 0

    async def handle_imgur(request: web.Request) -> web.Response:
        nonlocal active_uploads, max_active_uploads
        assert request.headers.get("Authorization") == "Client-ID test-id"
        active_uploads += 1
        max_active_uploads = max(max_active_uploads, active_uploads)
        try:
            post_data = await request.post()
            uploaded_name = post_data["image"].filename
            await asyncio.sleep(0.03)
            return web.json_response(
                {"data": {"link": f"https://i.imgur.com/{uploaded_name}"}, "success": True}
            )
        finally:
            active_uploads -= 1

    attachments = [
        _FakeAttachment(
            filename=f"photo_{idx}.webp" if idx == 2 else f"photo_{idx}.png",
            url=f"https://cdn.discordapp.com/attachments/100/{idx}/photo_{idx}.png?ex=6583&hm=abc",
            content_type="image/webp" if idx == 2 else None,
            size=1024,
            payload=_make_webp_bytes() if idx == 2 else _make_png_bytes(),
        )
        for idx in range(5)
    ]
    msg = _FakeMessage(channel=src_ch, system_content="Look at these 5 photos!", attachments=attachments)

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert 2 <= max_active_uploads <= IMGUR_CONCURRENCY
        assert post.files == []
        assert len(post.embeds) == 5

        primary = post.embeds[0]
        assert primary.url == msg.jump_url
        assert "Look at these 5 photos!" in (primary.description or "")
        assert msg.jump_url in (primary.description or "")
        assert primary.author.name == msg.author.display_name
        assert primary.footer.text == "Star Guild | showcase"
        assert primary.image.url == "https://i.imgur.com/photo_0.png"

        for idx in range(1, 4):
            em = post.embeds[idx]
            assert em.url == msg.jump_url
            assert em.image.url == f"https://i.imgur.com/photo_{idx}.png"
            assert not em.description
            assert not em.author.name
            assert not em.footer.text
            assert em.fields == []

        fifth = post.embeds[4]
        assert fifth.url == f"{msg.jump_url}#2"
        assert fifth.image.url == "https://i.imgur.com/photo_4.png"
        assert not fifth.description
        assert not fifth.author.name
        assert not fifth.footer.text
    finally:
        _close_post_files(post)


async def test_message_with_both_rich_embed_and_attachment_does_not_mutate_original() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()

    async def handle_imgur(request: web.Request) -> web.Response:
        await request.post()
        return web.json_response({"data": {"link": "https://i.imgur.com/attached.png"}, "success": True})

    rich_embed = discord.Embed(
        title="Release Notes v2.0",
        description="Highlights inside",
        url="https://example.com/release",
        colour=discord.Colour.blue(),
    )
    rich_embed.add_field(name="Checksums", value="sha256:abc123", inline=False)
    video_embed = discord.Embed.from_dict(
        {
            "type": "video",
            "title": "Demo Video",
            "url": "https://youtube.com/watch?v=dQw4w9WgXcQ",
            "description": "Watch the walkthrough",
            "color": 0xFF0000,
            "author": {"name": "Channel Name", "url": "https://youtube.com/@chan"},
            "provider": {"name": "YouTube", "url": "https://youtube.com"},
            "thumbnail": {"url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"},
            "video": {"url": "https://youtube.com/embed/dQw4w9WgXcQ"},
        }
    )
    orig_rich_snapshot = deepcopy(rich_embed.to_dict())
    orig_video_snapshot = deepcopy(video_embed.to_dict())

    png_att = _FakeAttachment(
        filename="banner.png",
        url="https://cdn.discordapp.com/attachments/100/1/banner.png?ex=999",
        content_type="image/png",
        size=512,
        payload=_make_png_bytes(),
    )
    msg = _FakeMessage(
        channel=src_ch,
        system_content="Shipping today!",
        attachments=[png_att],
        embeds=[rich_embed, video_embed],
    )

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert rich_embed.to_dict() == orig_rich_snapshot
        assert video_embed.to_dict() == orig_video_snapshot

        assert len(post.embeds) == 3
        assert post.embeds[0].image.url == "https://i.imgur.com/attached.png"
        assert "Shipping today!" in (post.embeds[0].description or "")

        copied_rich = post.embeds[1]
        assert copied_rich.title == "Release Notes v2.0"
        assert copied_rich.description == "Highlights inside"
        assert copied_rich.fields[0].name == "Checksums"

        copied_video = post.embeds[2]
        assert copied_video.type == "rich"
        assert copied_video.title == "Demo Video"
        assert copied_video.url == "https://youtube.com/watch?v=dQw4w9WgXcQ"
        assert copied_video.author.name == "Channel Name"
        assert copied_video.provider.name == "YouTube"
        assert copied_video.thumbnail.url == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
        assert copied_video.colour == discord.Colour(0xFF0000)
    finally:
        _close_post_files(post)


async def test_image_and_gifv_embeds_prefer_media_url_and_avoid_html_page_as_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    imgur_uploads = 0
    big_fetched = False

    async def handle_imgur(request: web.Request) -> web.Response:
        nonlocal imgur_uploads
        await request.post()
        imgur_uploads += 1
        return web.json_response({"data": {"link": f"https://i.imgur.com/em{imgur_uploads}.png"}, "success": True})

    async def handle_small_img(request: web.Request) -> web.Response:
        return web.Response(body=_make_png_bytes(), content_type="image/png")

    async def handle_huge_img(request: web.Request) -> web.Response:
        nonlocal big_fetched
        big_fetched = True
        return web.Response(
            status=200,
            body=b"\x89PNG\r\n\x1a\n" + (b"\x00" * 2048),
            content_type="image/png",
        )

    monkeypatch.setattr(post_builder, "IMGUR_MAX_BYTES", 1024)

    async with _http_test_server(
        {
            ("POST", "/3/image"): handle_imgur,
            ("GET", "/small.png"): handle_small_img,
            ("GET", "/huge.png"): handle_huge_img,
        }
    ) as base_url:
        image_em = discord.Embed.from_dict(
            {"type": "image", "url": f"{base_url}/small.png", "thumbnail": {"url": f"{base_url}/small.png"}}
        )
        huge_em = discord.Embed.from_dict(
            {"type": "image", "url": f"{base_url}/huge.png", "image": {"url": f"{base_url}/huge.png"}}
        )
        gifv_em = discord.Embed.from_dict(
            {
                "type": "gifv",
                "url": "https://tenor.com/view/happy-cat-12345",
                "thumbnail": {"url": "https://media.tenor.com/happy-cat.gif"},
            }
        )
        gifv_no_thumb = discord.Embed.from_dict(
            {"type": "gifv", "url": "https://tenor.com/view/no-thumb-999"}
        )
        msg = _FakeMessage(
            channel=src_ch,
            system_content="Embed previews",
            embeds=[image_em, huge_em, gifv_em, gifv_no_thumb],
        )

        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert big_fetched is True
        assert imgur_uploads == 1
        urls = [em.image.url for em in post.embeds if em.image and em.image.url]
        assert "https://i.imgur.com/em1.png" in urls
        assert f"{base_url}/huge.png" in urls
        assert "https://media.tenor.com/happy-cat.gif" in urls
        assert "https://tenor.com/view/happy-cat-12345" not in urls
        assert "https://tenor.com/view/no-thumb-999" not in urls
    finally:
        _close_post_files(post)


async def test_option_a_routes_video_audio_pdf_svg_and_spoilers_to_discord_files() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    uploaded_filenames: list[Optional[str]] = []

    async def handle_imgur(request: web.Request) -> web.Response:
        post_data = await request.post()
        uploaded_filenames.append(post_data["image"].filename)
        return web.json_response({"data": {"link": "https://i.imgur.com/clean.png"}, "success": True})

    attachments = [
        _FakeAttachment("clip.mp4", "https://cdn.discordapp.com/1/clip.mp4", "video/mp4", 64, b"mp4bytes"),
        _FakeAttachment("song.mp3", "https://cdn.discordapp.com/1/song.mp3", "audio/mpeg", 64, b"mp3bytes"),
        _FakeAttachment("notes.pdf", "https://cdn.discordapp.com/1/notes.pdf", "application/pdf", 64, b"%PDF-1.4"),
        _FakeAttachment("icon.svg", "https://cdn.discordapp.com/1/icon.svg", "image/svg+xml", 64, b"<svg/>"),
        _FakeAttachment(
            "SPOILER_secret.png",
            "https://cdn.discordapp.com/1/SPOILER_secret.png",
            "image/png",
            64,
            _make_png_bytes((0, 0, 255, 255)),
            spoiler=True,
        ),
        _FakeAttachment(
            "public.png",
            "https://cdn.discordapp.com/1/public.png",
            "image/png",
            64,
            _make_png_bytes((0, 255, 0, 255)),
            spoiler=False,
        ),
    ]
    msg = _FakeMessage(channel=src_ch, system_content="Mixed media", attachments=attachments)

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert uploaded_filenames == ["public.png"]
        assert len(post.embeds) == 1
        assert post.embeds[0].image.url == "https://i.imgur.com/clean.png"
        assert [(f.filename, f.spoiler) for f in post.files] == [
            ("clip.mp4", False),
            ("song.mp3", False),
            ("notes.pdf", False),
            ("icon.svg", False),
            ("SPOILER_secret.png", True),
        ]
    finally:
        _close_post_files(post)


async def test_oversized_and_file_overflow_attachments_skip_read_and_emit_links() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context(filesize_limit=25 * 1024 * 1024)
    huge_video = _FakeAttachment(
        filename="movie.mp4",
        url="https://cdn.discordapp.com/1/movie.mp4",
        content_type="video/mp4",
        size=100 * 1024 * 1024,
        payload=b"should-never-be-read",
    )
    huge_spoiler = _FakeAttachment(
        filename="SPOILER_huge.png",
        url="https://cdn.discordapp.com/1/SPOILER_huge.png",
        content_type="image/png",
        size=100 * 1024 * 1024,
        payload=b"should-never-be-read",
        spoiler=True,
    )
    msg = _FakeMessage(channel=src_ch, system_content="Too big", attachments=[huge_video, huge_spoiler])

    post = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg, starboard=entry, session=None
    )
    try:
        assert huge_video.read_calls == 0
        assert huge_spoiler.read_calls == 0
        assert post.files == []
        field_text = "\n".join(f.value for f in post.embeds[0].fields)
        assert "[movie.mp4](https://cdn.discordapp.com/1/movie.mp4)" in field_text
        assert "||[SPOILER_huge.png](https://cdn.discordapp.com/1/SPOILER_huge.png)||" in field_text
    finally:
        _close_post_files(post)

    small_videos = [
        _FakeAttachment(
            filename=f"vid_{idx}.mp4",
            url=f"https://cdn.discordapp.com/1/vid_{idx}.mp4",
            content_type="video/mp4",
            size=16,
            payload=f"payload-{idx}".encode(),
        )
        for idx in range(11)
    ]
    msg_many = _FakeMessage(channel=src_ch, system_content="11 videos", attachments=small_videos)
    post_many = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_many, starboard=entry, session=None
    )
    try:
        assert len(post_many.files) == 10
        assert small_videos[10].read_calls == 0
        field_text = "\n".join(f.value for f in post_many.embeds[0].fields)
        assert "[vid_10.mp4](https://cdn.discordapp.com/1/vid_10.mp4)" in field_text
    finally:
        _close_post_files(post_many)


async def test_missing_imgur_token_error_and_attach_files_permission_fallbacks() -> None:
    # 1) Missing client_id + attach_files=True -> attaches as discord.File & calls warn_missing_imgur_once
    bot_no_key, guild, src_ch, star_ch, entry = _make_context(attach_files=True, imgur_client_id=None)
    warn_calls = 0

    def warn_once() -> None:
        nonlocal warn_calls
        warn_calls += 1

    png_bytes = _make_png_bytes()
    att_ok = _FakeAttachment("pic.png", "https://cdn.discordapp.com/1/pic.png", "image/png", len(png_bytes), png_bytes)
    msg_ok = _FakeMessage(channel=src_ch, system_content="No token", attachments=[att_ok])

    post_no_key = await build_starboard_post(
        bot=bot_no_key,
        guild=guild,
        star_channel=star_ch,
        message=msg_ok,
        starboard=entry,
        session=None,
        warn_missing_imgur_once=warn_once,
    )
    try:
        assert warn_calls == 1
        assert len(post_no_key.files) == 1
        assert post_no_key.files[0].filename == "pic.png"
        assert post_no_key.files[0].spoiler is False
    finally:
        _close_post_files(post_no_key)

    # 2) Imgur HTTP 500 -> falls back to discord.File without dropping media
    bot_with_key, guild2, src2, star2, entry2 = _make_context(attach_files=True, imgur_client_id="test-id")

    async def handle_500(request: web.Request) -> web.Response:
        await request.post()
        return web.Response(status=500, text="Imgur down")

    att_err = _FakeAttachment("fallback.png", "https://cdn.discordapp.com/1/fallback.png", "image/png", len(png_bytes), png_bytes)
    msg_err = _FakeMessage(channel=src2, system_content="Imgur 500", attachments=[att_err])
    async with _http_test_server({("POST", "/3/image"): handle_500}) as base_url:
        async with aiohttp.ClientSession() as session:
            post_err = await build_starboard_post(
                bot=bot_with_key,
                guild=guild2,
                star_channel=star2,
                message=msg_err,
                starboard=entry2,
                session=session,
                upload_url=f"{base_url}/3/image",
            )
    try:
        assert len(post_err.files) == 1
        assert post_err.files[0].filename == "fallback.png"
    finally:
        _close_post_files(post_err)

    # 3) attach_files=False + missing client_id -> never calls read(), emits links (with ||...|| on spoilers)
    bot_no_perm, guild3, src3, star3, entry3 = _make_context(attach_files=False, imgur_client_id=None)
    warn_calls_perm = 0

    def warn_perm() -> None:
        nonlocal warn_calls_perm
        warn_calls_perm += 1

    pub_att = _FakeAttachment("pic.png", "https://cdn.discordapp.com/1/pic.png", "image/png", len(png_bytes), png_bytes)
    sp_att = _FakeAttachment(
        "SPOILER_hid.png", "https://cdn.discordapp.com/1/SPOILER_hid.png", "image/png", len(png_bytes), png_bytes, spoiler=True
    )
    msg_no_perm = _FakeMessage(channel=src3, system_content="No attach perm", attachments=[pub_att, sp_att])
    post_no_perm = await build_starboard_post(
        bot=bot_no_perm,
        guild=guild3,
        star_channel=star3,
        message=msg_no_perm,
        starboard=entry3,
        session=None,
        warn_missing_imgur_once=warn_perm,
    )
    try:
        assert warn_calls_perm == 1
        assert post_no_perm.files == []
        assert pub_att.read_calls == 0
        assert sp_att.read_calls == 0
        fields_text = "\n".join(f.value for f in post_no_perm.embeds[0].fields)
        assert "[pic.png](https://cdn.discordapp.com/1/pic.png)" in fields_text
        assert "||[SPOILER_hid.png](https://cdn.discordapp.com/1/SPOILER_hid.png)||" in fields_text
    finally:
        _close_post_files(post_no_perm)


async def test_uncached_long_media_only_and_deleted_replies() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()

    # 1) Uncached long reply (>1024 chars)
    long_text = "A" * 1500
    orig_long = _FakeMessage(
        id=777,
        channel=src_ch,
        author=_FakeAuthor(id=77, display_name="Bob"),
        system_content=long_text,
        jump_url="https://discord.com/channels/1/100/777",
    )
    src_ch.messages_by_id[777] = orig_long
    ref_uncached = discord.MessageReference(message_id=777, channel_id=100, guild_id=1)
    msg_long = _FakeMessage(channel=src_ch, system_content="Good point!", reference=ref_uncached)

    post_long = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_long, starboard=entry, session=None
    )
    try:
        assert src_ch.fetch_calls == [777]
        reply_field = next(f for f in post_long.embeds[0].fields if "Replying to Bob" in f.name)
        assert len(reply_field.value) == 1024
        assert reply_field.value.count("A") > 900
        assert "\N{HORIZONTAL ELLIPSIS}" in reply_field.value
        assert reply_field.value.endswith("\n\nhttps://discord.com/channels/1/100/777")
    finally:
        _close_post_files(post_long)

    # 2) Media-only reply (empty system_content, has attachment + sticker)
    media_only = _FakeMessage(
        id=778,
        channel=src_ch,
        author=_FakeAuthor(id=78, display_name="Carol"),
        system_content="",
        jump_url="https://discord.com/channels/1/100/778",
        attachments=[_FakeAttachment("cat.png", "https://cdn.discordapp.com/1/cat.png")],
    )
    ref_media = discord.MessageReference(message_id=778, channel_id=100, guild_id=1)
    ref_media.resolved = media_only
    msg_media_reply = _FakeMessage(channel=src_ch, system_content="Haha nice", reference=ref_media)

    post_media_reply = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_media_reply, starboard=entry, session=None
    )
    try:
        reply_field = next(f for f in post_media_reply.embeds[0].fields if "Replying to Carol" in f.name)
        prefix, sep, jump = reply_field.value.partition("\n\n")
        assert sep == "\n\n"
        assert prefix.strip() != ""
        assert jump == "https://discord.com/channels/1/100/778"
    finally:
        _close_post_files(post_media_reply)

    # 3) DeletedReferencedMessage
    ref_deleted = discord.MessageReference(message_id=779, channel_id=100, guild_id=1)
    ref_deleted.resolved = discord.DeletedReferencedMessage(ref_deleted)
    msg_deleted = _FakeMessage(channel=src_ch, system_content="RIP", reference=ref_deleted)

    post_deleted = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_deleted, starboard=entry, session=None
    )
    try:
        del_field = next(f for f in post_deleted.embeds[0].fields if "deleted" in f.name.lower())
        assert "deleted" in del_field.value.lower()
    finally:
        _close_post_files(post_deleted)

    # 4) Uncached fetch raises NotFound -> safely omitted
    src_ch.fetch_error = discord.NotFound(
        response=type("_Resp", (), {"status": 404, "reason": "Not Found"})(),
        message="Unknown Message",
    )
    ref_missing = discord.MessageReference(message_id=780, channel_id=100, guild_id=1)
    msg_missing = _FakeMessage(channel=src_ch, system_content="Lost reply", reference=ref_missing)
    post_missing = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_missing, starboard=entry, session=None
    )
    try:
        assert not any(f.name.startswith("Replying to") for f in post_missing.embeds[0].fields)
    finally:
        _close_post_files(post_missing)


async def test_forwarded_message_snapshots_and_forward_reference_skip() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    upload_idx = 0

    async def handle_imgur(request: web.Request) -> web.Response:
        nonlocal upload_idx
        await request.post()
        upload_idx += 1
        return web.json_response({"data": {"link": f"https://i.imgur.com/fwd{upload_idx}.png"}, "success": True})

    src_ch.messages_by_id[888] = _FakeMessage(id=888, channel=src_ch, system_content="Should not be fetched")
    fwd_ref = discord.MessageReference(
        message_id=888,
        channel_id=100,
        guild_id=1,
        type=discord.MessageReferenceType.forward,
    )
    snap_embed = discord.Embed(title="Forwarded Card", description="Inside snapshot")
    snapshot = _FakeSnapshot(
        content="Original forwarded announcement",
        attachments=[
            _FakeAttachment("snap.png", "https://cdn.discordapp.com/1/snap.png", "image/png", 64, _make_png_bytes())
        ],
        stickers=[
            _FakeSticker(
                name="Cheer",
                format=discord.StickerFormatType.png,
                url="https://media.discordapp.net/stickers/101.png",
                payload=_make_png_bytes((255, 255, 0, 255)),
            )
        ],
        embeds=[snap_embed],
    )
    msg = _FakeMessage(
        channel=src_ch,
        system_content="",
        reference=fwd_ref,
        message_snapshots=[snapshot],
    )

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert src_ch.fetch_calls == []
        assert not any(f.name.startswith("Replying to") for f in post.embeds[0].fields)
        desc = post.embeds[0].description or ""
        assert "Forwarded" in desc
        assert "Original forwarded announcement" in desc
        img_urls = [em.image.url for em in post.embeds if em.image and em.image.url]
        assert img_urls == ["https://i.imgur.com/fwd1.png", "https://i.imgur.com/fwd2.png"]
        assert any(em.title == "Forwarded Card" for em in post.embeds)
    finally:
        _close_post_files(post)


async def test_polls_and_raster_vs_lottie_stickers() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    uploaded: list[Optional[str]] = []

    async def handle_imgur(request: web.Request) -> web.Response:
        post_data = await request.post()
        uploaded.append(post_data["image"].filename)
        return web.json_response({"data": {"link": "https://i.imgur.com/sticker.png"}, "success": True})

    poll = discord.Poll("Best language?", timedelta(hours=24))
    poll.add_answer(text="Python", emoji="🐍")
    poll.add_answer(text="Rust")
    poll._answers[1]._vote_count = 12
    poll._answers[2]._vote_count = 4
    poll._finalized = True

    raster_sticker = _FakeSticker(
        name="PartyBlob",
        format=discord.StickerFormatType.png,
        url="https://media.discordapp.net/stickers/1.png",
        payload=_make_png_bytes(),
    )
    lottie_sticker = _FakeSticker(
        name="WavingWumpus",
        format=discord.StickerFormatType.lottie,
        url="https://cdn.discordapp.com/stickers/2.json",
        payload=b"{}",
    )
    msg = _FakeMessage(
        channel=src_ch,
        system_content="Vote now!",
        poll=poll,
        stickers=[raster_sticker, lottie_sticker],
    )

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert uploaded == ["PartyBlob.png"]
        assert lottie_sticker.read_calls == 0
        assert post.files == []
        assert post.embeds[0].image.url == "https://i.imgur.com/sticker.png"

        poll_field = next(f for f in post.embeds[0].fields if "poll" in f.name.lower())
        assert len(poll_field.value) <= 1024
        assert "Best language?" in poll_field.value
        assert "Python" in poll_field.value
        assert "🐍" in poll_field.value
        assert "12" in poll_field.value
        assert "Rust" in poll_field.value
        assert "4" in poll_field.value
        assert "closed" in poll_field.value.lower()

        sticker_field = next(f for f in post.embeds[0].fields if "sticker" in f.name.lower())
        assert "WavingWumpus" in sticker_field.value
    finally:
        _close_post_files(post)

    # Open poll + raster sticker fallback when Imgur client_id is missing
    open_poll = discord.Poll("Next meeting?", timedelta(hours=12))
    open_poll.add_answer(text="Monday")
    open_poll.add_answer(text="Tuesday")
    open_poll._answers[1]._vote_count = 3
    open_poll._finalized = False

    bot_no_key, guild2, src2, star2, entry2 = _make_context(imgur_client_id=None)
    fallback_sticker = _FakeSticker(
        name="WaveBlob",
        format=discord.StickerFormatType.apng,
        url="https://media.discordapp.net/stickers/99.png",
        payload=_make_png_bytes((0, 128, 255, 255)),
    )
    msg_open = _FakeMessage(channel=src2, system_content="Open poll", poll=open_poll, stickers=[fallback_sticker])
    post_open = await build_starboard_post(
        bot=bot_no_key, guild=guild2, star_channel=star2, message=msg_open, starboard=entry2, session=None
    )
    try:
        open_poll_field = next(f for f in post_open.embeds[0].fields if "poll" in f.name.lower())
        assert "open" in open_poll_field.value.lower()
        assert "Monday" in open_poll_field.value
        assert len(post_open.files) == 1
        assert post_open.files[0].filename == "WaveBlob.png"
    finally:
        _close_post_files(post_open)


async def test_embed_caps_slot_reservation_colour_modes_and_char_budget() -> None:
    # 1) Colour resolution modes: "user", "bot", numeric
    for mode, expected in (
        ("user", discord.Colour.teal()),
        ("bot", discord.Colour.purple()),
        ("16711680", discord.Colour(16711680)),
    ):
        bot, guild, src_ch, star_ch, entry = _make_context(colour=mode)
        msg = _FakeMessage(channel=src_ch, system_content="Colour check")
        post = await build_starboard_post(
            bot=bot, guild=guild, star_channel=star_ch, message=msg, starboard=entry, session=None
        )
        try:
            assert post.embeds[0].colour == expected
        finally:
            _close_post_files(post)

    # 2) 9 Imgur images + 3 rich embeds -> 1 primary + 6 extra image embeds + 3 rich embeds = 10 total,
    #    images 8 & 9 spilled to "Additional Images" field; 6,000-char embed budget enforced.
    bot, guild, src_ch, star_ch, entry = _make_context()
    img_counter = 0

    async def handle_imgur(request: web.Request) -> web.Response:
        nonlocal img_counter
        await request.post()
        img_counter += 1
        return web.json_response({"data": {"link": f"https://i.imgur.com/cap{img_counter}.png"}, "success": True})

    attachments = [
        _FakeAttachment(f"p{i}.png", f"https://cdn.discordapp.com/1/p{i}.png", "image/png", 64, _make_png_bytes())
        for i in range(9)
    ]
    heavy_embeds = [
        discord.Embed(title=f"Rich {i}", description="X" * 1800)
        for i in range(3)
    ]
    msg_heavy = _FakeMessage(
        channel=src_ch,
        system_content="Y" * 4060,
        attachments=attachments,
        embeds=heavy_embeds,
    )

    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post_heavy = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg_heavy,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )

    try:
        assert len(post_heavy.embeds) <= 10
        assert sum(len(em) for em in post_heavy.embeds) <= 6000
        assert len(post_heavy.embeds[0].description or "") <= 4096
        context_field = next(f for f in post_heavy.embeds[0].fields if "Context" in f.name)
        assert msg_heavy.jump_url in context_field.value
        spill_field = next(f for f in post_heavy.embeds[0].fields if "Additional Images" in f.name)
        assert "https://i.imgur.com/cap8.png" in spill_field.value
        assert "https://i.imgur.com/cap9.png" in spill_field.value
        assert any(em.title == "Rich 0" for em in post_heavy.embeds)
    finally:
        _close_post_files(post_heavy)

    # 3) 10 images with no extra embeds -> embeds 0..3 (#1), 4..7 (#2), 8..9 (#3)
    ten_attachments = [
        _FakeAttachment(f"ten_{i}.png", f"https://cdn.discordapp.com/1/ten_{i}.png", "image/png", 64, _make_png_bytes())
        for i in range(10)
    ]
    msg_ten = _FakeMessage(channel=src_ch, system_content="Ten images", attachments=ten_attachments)
    async with _http_test_server({("POST", "/3/image"): handle_imgur}) as base_url:
        async with aiohttp.ClientSession() as session:
            post_ten = await build_starboard_post(
                bot=bot,
                guild=guild,
                star_channel=star_ch,
                message=msg_ten,
                starboard=entry,
                session=session,
                upload_url=f"{base_url}/3/image",
            )
    try:
        assert len(post_ten.embeds) == 10
        assert [em.url for em in post_ten.embeds[0:4]] == [msg_ten.jump_url] * 4
        assert [em.url for em in post_ten.embeds[4:8]] == [f"{msg_ten.jump_url}#2"] * 4
        assert [em.url for em in post_ten.embeds[8:10]] == [f"{msg_ten.jump_url}#3"] * 2
    finally:
        _close_post_files(post_ten)


async def test_cross_channel_uncached_reply_missing_channel_does_not_fetch_source_channel() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    other_channel_id = 9999
    assert guild.get_channel_or_thread(other_channel_id) is None
    src_ch.messages_by_id[888] = _FakeMessage(
        id=888,
        channel=src_ch,
        author=_FakeAuthor(id=77, display_name="WrongChannelAuthor"),
        system_content="Should never be fetched from src_ch",
    )
    ref_other = discord.MessageReference(
        message_id=888, channel_id=other_channel_id, guild_id=guild.id
    )
    msg = _FakeMessage(channel=src_ch, system_content="Cross-channel reply", reference=ref_other)

    post = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg, starboard=entry, session=None
    )
    try:
        assert src_ch.fetch_calls == []
        assert not any(f.name.startswith("Replying to") for f in post.embeds[0].fields)
    finally:
        _close_post_files(post)


async def test_long_poll_truncates_answers_within_1024_chars() -> None:
    bot, guild, src_ch, star_ch, entry = _make_context()
    long_poll = discord.Poll("Which option should we pick?", timedelta(hours=24))
    for idx in range(20):
        long_poll.add_answer(text=f"Option {idx:02d}: " + ("Z" * 44))
        long_poll._answers[idx + 1]._vote_count = idx
    msg = _FakeMessage(channel=src_ch, system_content="Long poll", poll=long_poll)

    post = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg, starboard=entry, session=None
    )
    try:
        poll_field = next(f for f in post.embeds[0].fields if "poll" in f.name.lower())
        assert len(poll_field.value) <= 1024
        assert "... (+" in poll_field.value
        assert " more)" in poll_field.value
        assert "Status: Open" in poll_field.value
        assert "Option 00:" in poll_field.value
        assert "Option 19:" not in poll_field.value
    finally:
        _close_post_files(post)


async def test_single_primary_embed_over_6000_chars_and_trailing_small_extra_embed_budget() -> None:
    # 1) Single primary embed exceeding 6,000 chars across description, footer, and fields
    bot, guild, src_ch, star_ch, entry = _make_context()
    guild.name = "G" * 1800
    oversized_attachments = [
        _FakeAttachment(
            filename=f"huge_{i}_{'a' * 120}.bin",
            url=f"https://cdn.discordapp.com/attachments/1/100/huge_{i}.bin",
            content_type="application/octet-stream",
            size=50 * 1024 * 1024,
        )
        for i in range(18)
    ]
    msg_single = _FakeMessage(
        channel=src_ch,
        system_content="S" * 4050,
        attachments=oversized_attachments,
    )
    post_single = await build_starboard_post(
        bot=bot, guild=guild, star_channel=star_ch, message=msg_single, starboard=entry, session=None
    )
    try:
        assert len(post_single.embeds) == 1
        assert 5000 < len(post_single.embeds[0]) <= 6000
    finally:
        _close_post_files(post_single)

    # 2) _enforce_total_embed_budget skips an oversized untrimmable embed and keeps a smaller trailing one
    bot2, guild2, src_ch2, star_ch2, entry2 = _make_context()
    untrimmable_fields_embed = discord.Embed(title="Big Fields Only")
    for idx in range(5):
        untrimmable_fields_embed.add_field(name=f"F{idx}", value="F" * 100, inline=False)
    small_trailing_embed = discord.Embed(title="Small Trailing", description="Fits remaining budget")

    filler_attachments = [
        _FakeAttachment(
            filename=f"link_{i}_{'b' * 80}.bin",
            url=f"https://cdn.discordapp.com/attachments/1/100/link_{i}.bin",
            content_type="application/octet-stream",
            size=50 * 1024 * 1024,
        )
        for i in range(11)
    ]
    msg_trailing = _FakeMessage(
        channel=src_ch2,
        system_content="M" * 3900,
        attachments=filler_attachments,
        embeds=[untrimmable_fields_embed, small_trailing_embed],
    )
    post_trailing = await build_starboard_post(
        bot=bot2, guild=guild2, star_channel=star_ch2, message=msg_trailing, starboard=entry2, session=None
    )
    try:
        assert sum(len(em) for em in post_trailing.embeds) <= 6000
        assert not any(em.title == "Big Fields Only" for em in post_trailing.embeds)
        assert any(em.title == "Small Trailing" for em in post_trailing.embeds)
    finally:
        _close_post_files(post_trailing)
