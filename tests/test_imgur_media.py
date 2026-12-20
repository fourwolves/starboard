from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import io
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import AsyncIterator, Awaitable, Callable, Optional, Sequence

import aiohttp
from aiohttp import web
from PIL import Image
import pytest
from redbot.core import Config

import starboard_new.post_builder as post_builder
from starboard_new.post_builder import (
    IMGUR_CONCURRENCY,
    IMGUR_MAX_BYTES,
    IMGUR_TIMEOUT_SECONDS,
    IMGUR_UPLOAD_URL,
    is_raster_image_media,
    normalize_image_for_imgur,
    upload_to_imgur,
)


def _make_png_bytes(size: tuple[int, int] = (4, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (255, 0, 0, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _make_static_webp_bytes(size: tuple[int, int] = (8, 6)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (12, 180, 220, 255)).save(buf, format="WEBP", lossless=True)
    return buf.getvalue()


def _make_animated_webp_bytes(durations: Sequence[int] = (120, 240), loop: int = 2) -> bytes:
    frames = [
        Image.new("RGBA", (6, 6), (255, 0, 0, 255)),
        Image.new("RGBA", (6, 6), (0, 255, 0, 255)),
    ]
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=list(durations),
        loop=loop,
    )
    return buf.getvalue()


@dataclass(frozen=True)
class _CapturedUpload:
    authorization: Optional[str]
    filename: Optional[str]
    content_type: Optional[str]
    payload: bytes


@asynccontextmanager
async def _imgur_test_server(
    handler: Callable[[web.Request], Awaitable[web.Response]],
) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_post("/3/image", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/3/image"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    ("filename_or_url", "content_type", "expected"),
    [
        ("https://cdn.discordapp.com/attachments/1/2/cat.png?ex=6583&is=6570&hm=abcd", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/cat.jpeg?ex=6583&is=6570&hm=abcd", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/cat.jpg?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/anim.gif?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/anim.apng?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/scan.tiff?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/scan.tif?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/raw.bmp?ex=6583", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/pic.webp?ex=6583&is=6570&hm=abcd", None, True),
        ("https://cdn.discordapp.com/attachments/1/2/PIC.WEBP?ex=6583", None, True),
        ("blob_without_extension", "image/webp; charset=utf-8", True),
        ("blob_without_extension", "image/png", True),
        ("cat.png", "application/octet-stream", True),
        ("https://cdn.discordapp.com/attachments/1/2/vector.svg?ex=6583", None, False),
        ("vector.svg", "image/svg+xml", False),
        ("cat.png", "image/svg+xml", False),
        ("https://cdn.discordapp.com/attachments/1/2/video.mp4?ex=6583", None, False),
        ("video.mp4", "video/mp4", False),
        ("track.mp3", "audio/mpeg", False),
        ("document.pdf", "application/pdf", False),
        ("https://cdn.discordapp.com/attachments/1/2/no_ext?ex=6583", None, False),
    ],
)
def test_is_raster_image_media_handles_signed_cdn_urls_and_excludes_svg_and_video(
    filename_or_url: str,
    content_type: Optional[str],
    expected: bool,
) -> None:
    assert is_raster_image_media(filename_or_url, content_type) is expected


def test_normalize_image_for_imgur_converts_static_and_animated_webp() -> None:
    static_webp = _make_static_webp_bytes(size=(10, 8))
    png_bytes, png_name, png_ct = normalize_image_for_imgur(static_webp, "sticker.webp", "image/webp")

    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert png_name == "sticker.png"
    assert png_ct == "image/png"
    with Image.open(io.BytesIO(png_bytes)) as converted:
        assert converted.format == "PNG"
        assert converted.size == (10, 8)
        assert not getattr(converted, "is_animated", False)

    animated_webp = _make_animated_webp_bytes(durations=(120, 240), loop=2)
    gif_bytes, gif_name, gif_ct = normalize_image_for_imgur(animated_webp, "party.WEBP", None)

    assert gif_name == "party.gif"
    assert gif_ct == "image/gif"
    with Image.open(io.BytesIO(gif_bytes)) as gif_img:
        assert gif_img.format == "GIF"
        assert gif_img.is_animated is True
        assert gif_img.n_frames == 2
        assert gif_img.info.get("loop") == 2
        frame_durations: list[int] = []
        disposals: list[int] = []
        for idx in range(gif_img.n_frames):
            gif_img.seek(idx)
            frame_durations.append(int(gif_img.info.get("duration", 0)))
            disposals.append(int(getattr(gif_img, "disposal_method", 0)))
        assert frame_durations == [120, 240]
        assert disposals == [2, 2]

    raw_png = _make_png_bytes()
    assert normalize_image_for_imgur(raw_png, "plain.png", None) == (raw_png, "plain.png", "image/png")


async def test_upload_to_imgur_success_and_webp_conversion() -> None:
    assert IMGUR_UPLOAD_URL == "https://api.imgur.com/3/image"
    assert IMGUR_MAX_BYTES == 10 * 1024 * 1024
    assert IMGUR_CONCURRENCY == 4
    assert IMGUR_TIMEOUT_SECONDS == 15.0

    captured: list[_CapturedUpload] = []

    async def handle_upload(request: web.Request) -> web.Response:
        post = await request.post()
        image_field = post["image"]
        captured.append(_CapturedUpload(
            request.headers.get("Authorization"), image_field.filename, image_field.content_type, image_field.file.read()
        ))
        return web.json_response({"data": {"link": f"https://i.imgur.com/{len(captured)}.png"}, "success": True})

    async with _imgur_test_server(handle_upload) as upload_url:
        async with aiohttp.ClientSession() as session:
            link_static = await upload_to_imgur(session, _make_static_webp_bytes(), "cat.webp", "image/webp", "test-id", upload_url=upload_url)
            link_anim = await upload_to_imgur(session, _make_animated_webp_bytes(), "dance.webp", "image/webp", "test-id", upload_url=upload_url)
            png_data = _make_png_bytes()
            link_png = await upload_to_imgur(session, png_data, "dog.png", "image/png", "test-id", upload_url=upload_url)

    assert link_static == "https://i.imgur.com/1.png"
    assert (captured[0].authorization, captured[0].filename, captured[0].content_type) == ("Client-ID test-id", "cat.png", "image/png")
    assert captured[0].payload.startswith(b"\x89PNG\r\n\x1a\n")

    assert link_anim == "https://i.imgur.com/2.png"
    assert (captured[1].authorization, captured[1].filename, captured[1].content_type) == ("Client-ID test-id", "dance.gif", "image/gif")
    assert captured[1].payload.startswith(b"GIF8")

    assert link_png == "https://i.imgur.com/3.png"
    assert captured[2] == _CapturedUpload("Client-ID test-id", "dog.png", "image/png", png_data)


async def test_upload_to_imgur_handles_missing_key_http_error_timeout_and_post_conversion_size_cap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    requests_received = 0
    mode = "429"

    async def handle_upload(request: web.Request) -> web.Response:
        nonlocal requests_received
        requests_received += 1
        if mode == "429":
            return web.json_response({"data": {"error": "rate limited"}, "success": False, "status": 429}, status=429)
        if mode == "500":
            return web.Response(status=500, text="Internal Server Error")
        if mode == "slow":
            await asyncio.sleep(0.3)
        return web.json_response({"data": {"link": "https://i.imgur.com/ok.png"}, "success": True})

    secret_client_id = "super-secret-client-id"
    png_data = _make_png_bytes()

    async with _imgur_test_server(handle_upload) as upload_url:
        async with aiohttp.ClientSession() as session:
            assert await upload_to_imgur(session, png_data, "a.png", "image/png", None, upload_url=upload_url) is None
            assert await upload_to_imgur(session, png_data, "a.png", "image/png", "", upload_url=upload_url) is None
            assert requests_received == 0

            for bad_mode, timeout in (("429", 15.0), ("500", 15.0), ("slow", 0.05)):
                mode = bad_mode
                assert await upload_to_imgur(session, png_data, "a.png", "image/png", secret_client_id, timeout=timeout, upload_url=upload_url) is None

            requests_before_cap = requests_received
            webp_data = _make_static_webp_bytes(size=(40, 40))
            converted_png, _, _ = normalize_image_for_imgur(webp_data, "big.webp", "image/webp")
            assert len(webp_data) < len(converted_png)
            monkeypatch.setattr(post_builder, "IMGUR_MAX_BYTES", len(webp_data) + 1)

            mode = "ok"
            assert await upload_to_imgur(session, webp_data, "big.webp", "image/webp", secret_client_id, upload_url=upload_url) is None
            assert requests_received == requests_before_cap

    assert secret_client_id not in caplog.text


async def test_upload_to_imgur_logs_warning_on_http_200_success_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handle_upload(request: web.Request) -> web.Response:
        return web.json_response({"data": {"error": "bad image"}, "success": False}, status=200)

    caplog.set_level(logging.WARNING, logger="red.trusty-cogs.Starboard")
    async with _imgur_test_server(handle_upload) as upload_url:
        async with aiohttp.ClientSession() as session:
            result = await upload_to_imgur(
                session,
                _make_png_bytes(),
                "bad.png",
                "image/png",
                "secret-client-id",
                upload_url=upload_url,
            )

    assert result is None
    assert any(
        rec.levelno == logging.WARNING
        and "bad.png" in rec.getMessage()
        and "success=false" in rec.getMessage()
        for rec in caplog.records
    )
    assert "secret-client-id" not in caplog.text


async def test_upload_to_imgur_handles_closed_session_decompression_bomb_and_corrupt_webp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests_received = 0

    async def handle_upload(request: web.Request) -> web.Response:
        nonlocal requests_received
        requests_received += 1
        return web.json_response({"data": {"link": "https://i.imgur.com/ok.png"}, "success": True})

    webp_data = _make_static_webp_bytes(size=(10, 10))
    async with _imgur_test_server(handle_upload) as upload_url:
        async with aiohttp.ClientSession() as session:
            monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
            assert await upload_to_imgur(session, webp_data, "bomb.webp", "image/webp", "test-id", upload_url=upload_url) is None
            assert await upload_to_imgur(session, b"RIFF\x10\x00\x00\x00WEBPbad!", "bad.webp", "image/webp", "test-id", upload_url=upload_url) is None
        assert session.closed is True
        assert await upload_to_imgur(session, _make_png_bytes(), "closed.png", "image/png", "test-id", upload_url=upload_url) is None

    assert requests_received == 0


def test_normalize_image_for_imgur_handles_none_frame_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoneMetaImage:
        info = {"duration": None, "loop": None}
        is_animated, n_frames, mode, _frame = True, 2, "RGBA", 0

        def __enter__(self) -> _NoneMetaImage:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def seek(self, frame: int) -> None:
            if frame >= 2:
                raise EOFError
            self._frame = frame

        def convert(self, mode: str) -> Image.Image:
            color = (255, 0, 0, 255) if self._frame == 0 else (0, 255, 0, 255)
            return Image.new(mode, (4, 4), color)

    orig_open = Image.open
    monkeypatch.setattr(post_builder.Image, "open", lambda *a, **kw: _NoneMetaImage())
    gif_bytes, gif_name, gif_ct = normalize_image_for_imgur(b"RIFF\x00\x00\x00\x00WEBP", "none.webp", "image/webp")
    assert (gif_name, gif_ct) == ("none.gif", "image/gif")
    with orig_open(io.BytesIO(gif_bytes)) as gif_img:
        assert gif_img.n_frames == 2
        assert gif_img.info.get("duration") == 100


async def test_stub_config_supports_callable_await_and_context_manager() -> None:
    cfg = Config.get_conf(SimpleNamespace(), 356488795)
    cfg.register_global(purge_time=None)
    cfg.register_guild(starboards={})
    assert await cfg.purge_time() is None
    await cfg.purge_time.set(604800)
    assert await cfg.purge_time() == 604800
    assert await cfg.guild_from_id(123).starboards() == {}
    async with cfg.guild(SimpleNamespace(id=123)).starboards() as boards:
        boards["main"] = {"enabled": True}
    assert await cfg.guild_from_id(123).starboards() == {"main": {"enabled": True}}
