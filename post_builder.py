# noqa: SIZE_OK — unified Task 1 & Task 2 starboard media and post builder
from __future__ import annotations

import asyncio  # noqa: ANYIO_OK
import copy
from dataclasses import dataclass, field
import io
import mimetypes
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Final, FrozenSet, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import aiohttp
import discord
from PIL import Image, ImageSequence

from .starboard_entry import StarboardEntry

try:
    from red_commons.logging import getLogger
except ImportError:
    from logging import getLogger

try:
    from redbot.core.i18n import Translator
except ImportError:
    def Translator(name: str, file_path: str):
        return lambda text: text

_ = Translator("Starboard", __file__)
log = getLogger("red.trusty-cogs.Starboard")

IMGUR_UPLOAD_URL: Final[str] = "https://api.imgur.com/3/image"
IMGUR_MAX_BYTES: Final[int] = 10 * 1024 * 1024
IMGUR_CONCURRENCY: Final[int] = 4
IMGUR_TIMEOUT_SECONDS: Final[float] = 15.0

_MAX_EMBEDS: Final[int] = 10
_MAX_FILES: Final[int] = 10
_MAX_EMBED_CHARS: Final[int] = 6000
_MAX_DESC_CHARS: Final[int] = 4096
_MAX_FIELD_NAME_CHARS: Final[int] = 256
_MAX_FIELD_VALUE_CHARS: Final[int] = 1024
_MAX_FIELDS: Final[int] = 25
_MAX_RESERVED_EXTRA_EMBEDS: Final[int] = 3
_DEFAULT_FILESIZE_LIMIT: Final[int] = 25 * 1024 * 1024
_DISCORD_CDN_HOSTS: Final[FrozenSet[str]] = frozenset(
    {"cdn.discordapp.com", "media.discordapp.net"}
)

_EXTENSION_MIME_MAP: Final[Dict[str, str]] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "apng": "image/apng",
    "tiff": "image/tiff",
    "tif": "image/tiff",
    "bmp": "image/bmp",
    "webp": "image/webp",
}
_RASTER_EXTENSIONS: Final[FrozenSet[str]] = frozenset(_EXTENSION_MIME_MAP)
_RASTER_CONTENT_TYPES: Final[FrozenSet[str]] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/pjpeg",
        "image/gif",
        "image/apng",
        "image/tiff",
        "image/x-tiff",
        "image/bmp",
        "image/x-bmp",
        "image/x-ms-bmp",
        "image/webp",
    }
)
_GENERIC_CONTENT_TYPES: Final[FrozenSet[str]] = frozenset(
    {"", "application/octet-stream", "binary/octet-stream"}
)


def _normalize_mime(content_type: Optional[str]) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _extract_path(filename_or_url: str) -> str:
    text = filename_or_url.strip()
    if "://" in text or text.startswith("//"):
        return urlparse(text).path
    return text.split("?", 1)[0]


def _extract_extension(filename_or_url: str) -> str:
    path = _extract_path(filename_or_url)
    return PurePosixPath(path.replace("\\", "/")).suffix.lower().lstrip(".")


def _clean_filename(filename: str) -> str:
    path = _extract_path(filename)
    name = PurePosixPath(path.replace("\\", "/")).name
    return name or "image"


def _replace_extension(filename: str, new_suffix: str) -> str:
    stem_path = Path(filename)
    if stem_path.suffix:
        return stem_path.with_suffix(new_suffix).name
    return f"{filename}{new_suffix}"


def _resolve_content_type(filename: str, content_type: Optional[str]) -> str:
    mime = _normalize_mime(content_type)
    if mime and mime not in _GENERIC_CONTENT_TYPES:
        return mime
    ext = _extract_extension(filename)
    if ext in _EXTENSION_MIME_MAP:
        return _EXTENSION_MIME_MAP[ext]
    guessed, _encoding = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _is_webp_media(data: bytes, filename: str, content_type: Optional[str]) -> bool:
    if _normalize_mime(content_type) == "image/webp":
        return True
    if _extract_extension(filename) == "webp":
        return True
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def is_raster_image_media(filename_or_url: str, content_type: Optional[str]) -> bool:
    """Return True when the URL/filename or content type identifies a raster image."""
    mime = _normalize_mime(content_type)
    ext = _extract_extension(filename_or_url)

    if mime == "image/svg+xml" or ext == "svg":
        return False
    if mime:
        if mime in _RASTER_CONTENT_TYPES:
            return True
        if mime not in _GENERIC_CONTENT_TYPES:
            return False
    return ext in _RASTER_EXTENSIONS


def normalize_image_for_imgur(
    data: bytes, filename: str, content_type: Optional[str]
) -> Tuple[bytes, str, str]:
    """Convert static WebP to PNG and animated WebP to GIF; pass other images through."""
    clean_name = _clean_filename(filename)
    if not _is_webp_media(data, clean_name, content_type):
        return data, clean_name, _resolve_content_type(clean_name, content_type)

    with Image.open(io.BytesIO(data)) as img:
        is_animated = bool(getattr(img, "is_animated", False)) and getattr(img, "n_frames", 1) > 1
        out = io.BytesIO()
        if is_animated:
            raw_default_duration = img.info.get("duration")
            default_duration = 100 if raw_default_duration is None else int(raw_default_duration)
            raw_loop = img.info.get("loop")
            loop_count = 0 if raw_loop is None else int(raw_loop)
            frames: List[Image.Image] = []
            durations: List[int] = []
            try:
                for frame in ImageSequence.Iterator(img):
                    converted_frame = frame.convert("RGBA")
                    frames.append(converted_frame)
                    raw_frame_duration = frame.info.get("duration")
                    durations.append(
                        default_duration if raw_frame_duration is None else int(raw_frame_duration)
                    )
                frames[0].save(
                    out,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=loop_count,
                    disposal=2,
                )
                return out.getvalue(), _replace_extension(clean_name, ".gif"), "image/gif"
            finally:
                for f in frames:
                    f.close()

        export_img = img
        try:
            if img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                target_mode = "RGBA" if "transparency" in img.info else "RGB"
                export_img = img.convert(target_mode)
            export_img.save(out, format="PNG")
            return out.getvalue(), _replace_extension(clean_name, ".png"), "image/png"
        finally:
            if export_img is not img:
                export_img.close()


async def upload_to_imgur(
    session: Optional[aiohttp.ClientSession],
    data: bytes,
    filename: str,
    content_type: Optional[str],
    client_id: Optional[str],
    *,
    timeout: float = IMGUR_TIMEOUT_SECONDS,
    upload_url: str = IMGUR_UPLOAD_URL,
) -> Optional[str]:
    """Upload a raster image (converting WebP first) to Imgur v3 and return its link."""
    if session is None or session.closed or not client_id or not client_id.strip() or not data:
        return None

    is_webp = _is_webp_media(data, filename, content_type)
    if not is_webp and len(data) > IMGUR_MAX_BYTES:
        return None

    try:
        if is_webp:
            upload_data, upload_name, upload_ct = await asyncio.get_running_loop().run_in_executor(
                None, normalize_image_for_imgur, data, filename, content_type
            )
        else:
            upload_data, upload_name, upload_ct = normalize_image_for_imgur(
                data, filename, content_type
            )
    except (Image.DecompressionBombError, OSError, ValueError, EOFError, TypeError) as exc:
        log.warning("Failed to normalize image %s for Imgur: %s", filename, type(exc).__name__)
        return None

    if len(upload_data) > IMGUR_MAX_BYTES:
        log.debug(
            "Skipping Imgur upload for %s: normalized size %d exceeds %d bytes",
            upload_name,
            len(upload_data),
            IMGUR_MAX_BYTES,
        )
        return None

    form = aiohttp.FormData()
    form.add_field("image", upload_data, filename=upload_name, content_type=upload_ct)
    headers = {"Authorization": f"Client-ID {client_id.strip()}"}

    async def _post_image() -> Optional[str]:
        request_timeout = aiohttp.ClientTimeout(total=timeout)
        async with session.post(upload_url, data=form, headers=headers, timeout=request_timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                log.warning("Imgur upload for %s failed with HTTP %d", upload_name, resp.status)
                return None
            payload = await resp.json(content_type=None)
            if not isinstance(payload, dict):
                return None
            if payload.get("success") is False:
                log.warning("Imgur upload for %s returned success=false", upload_name)
                return None
            body = payload.get("data")
            if not isinstance(body, dict):
                return None
            link = body.get("link")
            if isinstance(link, str) and link.startswith(("https://", "http://")):
                return link
            return None

    try:
        return await asyncio.wait_for(_post_image(), timeout=timeout)
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError, TypeError) as exc:
        log.warning("Imgur upload for %s failed: %s", upload_name, type(exc).__name__)
        return None


@dataclass(frozen=True)
class StarboardPost:
    """Compiled Discord embeds and file attachments for a single starboard message."""

    embeds: List[discord.Embed]
    files: List[discord.File]


@dataclass(frozen=True)
class _MediaItem:
    kind: str  # "attachment" | "sticker" | "embed_image"
    filename: str
    url: str
    content_type: Optional[str]
    size: Optional[int]
    is_spoiler: bool
    is_raster: bool
    source: Any


@dataclass(frozen=True)
class _ImgurStageResult:
    imgur_url: Optional[str] = None
    raw_bytes: Optional[bytes] = None
    direct_url_fallback: Optional[str] = None


@dataclass  # noqa: MUTABLE_OK — per-post accumulator tracks remaining Discord file and embed budgets
class _PostMediaState:
    can_attach: bool
    remaining_file_bytes: int
    files: List[discord.File] = field(default_factory=list)
    embed_image_urls: List[str] = field(default_factory=list)
    fallback_links: List[str] = field(default_factory=list)
    missing_imgur_notified: bool = False


def _is_session_open(session: Optional[aiohttp.ClientSession]) -> bool:
    return session is not None and not session.closed


def _is_http_url(url: Optional[str]) -> bool:
    return isinstance(url, str) and url.startswith(("https://", "http://"))


def _is_discord_cdn_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _DISCORD_CDN_HOSTS


def _can_attach_files(star_channel: Any, guild: discord.Guild) -> bool:
    perms_fn = getattr(star_channel, "permissions_for", None)
    me = getattr(guild, "me", None)
    if not callable(perms_fn) or me is None:
        return True
    perms = perms_fn(me)
    if perms is None:
        return True
    attach_files = getattr(perms, "attach_files", True)
    return True if attach_files is None else bool(attach_files)


def _format_link(label: str, url: str, is_spoiler: bool) -> str:
    link = f"[{label}]({url})" if url else label
    return f"||{link}||" if is_spoiler else link


def _is_attachment_raster(filename: str, url: str, content_type: Optional[str]) -> bool:
    if _extract_extension(filename) or _normalize_mime(content_type):
        return is_raster_image_media(filename, content_type)
    return bool(url) and is_raster_image_media(url, content_type)


def _is_forward_reference(msg_ref: Any) -> bool:
    ref_type = getattr(msg_ref, "type", None)
    if ref_type is None:
        return False
    if getattr(ref_type, "name", None) == "forward":
        return True
    if getattr(ref_type, "value", None) == 1:
        return True
    return ref_type == 1


async def _resolve_client_id(bot: Any) -> Optional[str]:
    get_tokens = getattr(bot, "get_shared_api_tokens", None)
    if not callable(get_tokens):
        return None
    tokens = await get_tokens("imgur")
    if isinstance(tokens, dict):
        raw_id = tokens.get("client_id")
        if isinstance(raw_id, str) and raw_id.strip():
            return raw_id.strip()
    return None


async def _resolve_embed_colour(
    bot: Any, channel: Any, author: Any, starboard: StarboardEntry
) -> discord.Colour:
    raw_colour = getattr(starboard, "colour", "user")
    if isinstance(raw_colour, discord.Colour):
        return raw_colour
    if isinstance(raw_colour, str):
        lowered = raw_colour.strip().lower()
        if lowered in ("user", "member", "author"):
            return getattr(author, "colour", discord.Colour.default())
        if lowered == "bot":
            get_colour = getattr(bot, "get_embed_colour", None)
            if callable(get_colour):
                return await get_colour(channel)
            return discord.Colour.default()
        try:
            if lowered.startswith("#"):
                return discord.Colour.from_str(lowered)
            return discord.Colour(int(lowered, 0) if lowered.startswith("0x") else int(lowered))
        except (ValueError, TypeError):
            return discord.Colour.default()
    try:
        return discord.Colour(int(raw_colour))
    except (ValueError, TypeError):
        return discord.Colour.default()


async def _fetch_url_bytes(
    session: Optional[aiohttp.ClientSession], url: str, *, max_bytes: int
) -> Tuple[Optional[bytes], Optional[str]]:
    if not _is_session_open(session) or not _is_http_url(url) or max_bytes <= 0:
        return None, None
    assert session is not None
    timeout = aiohttp.ClientTimeout(total=IMGUR_TIMEOUT_SECONDS)
    try:
        async with session.get(url, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                return None, None
            raw_cl = resp.headers.get("Content-Length")
            if raw_cl is not None:
                try:
                    if int(raw_cl) > max_bytes:
                        return None, None
                except ValueError:
                    pass
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return None, None
            return bytes(buf), _normalize_mime(resp.headers.get("Content-Type")) or None
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError):
        return None, None


async def _read_sticker_bytes(
    sticker: Any, session: Optional[aiohttp.ClientSession], url: str, max_bytes: int
) -> Optional[bytes]:
    read_fn = getattr(sticker, "read", None)
    if callable(read_fn):
        try:
            raw = await read_fn()
            if isinstance(raw, (bytes, bytearray)) and len(raw) <= max_bytes:
                return bytes(raw)
        except (discord.DiscordException, AttributeError, OSError, RuntimeError, TypeError, ValueError):
            pass
    fetched, _ct = await _fetch_url_bytes(session, url, max_bytes=max_bytes)
    return fetched


def _sticker_filename(sticker: Any, fmt: str, url: str) -> str:
    name = (getattr(sticker, "name", None) or "sticker").strip() or "sticker"
    url_ext = _extract_extension(url)
    if url_ext in _RASTER_EXTENSIONS:
        ext = url_ext
    elif fmt == "apng":
        ext = "png"
    elif fmt in _RASTER_EXTENSIONS:
        ext = fmt
    else:
        ext = "png"
    clean = _clean_filename(name)
    if _extract_extension(clean) == ext:
        return clean
    return f"{clean}.{ext}"


def _extract_image_embed_url(em: discord.Embed) -> Optional[str]:
    img_url = getattr(getattr(em, "image", None), "url", None)
    if isinstance(img_url, str) and img_url:
        return img_url
    thumb_url = getattr(getattr(em, "thumbnail", None), "url", None)
    if isinstance(thumb_url, str) and thumb_url:
        return thumb_url
    page_url = getattr(em, "url", None)
    if isinstance(page_url, str) and page_url and is_raster_image_media(page_url, None):
        return page_url
    return None


def _copy_video_embed(em: discord.Embed, default_colour: discord.Colour) -> Optional[discord.Embed]:
    payload: Dict[str, Any] = {"type": "rich"}
    if em.title:
        payload["title"] = em.title
    if em.url:
        payload["url"] = em.url
    if em.description:
        payload["description"] = em.description
    colour = em.colour if em.colour is not None else default_colour
    if colour is not None:
        payload["color"] = colour.value
    author = getattr(em, "author", None)
    if author and getattr(author, "name", None):
        author_data: Dict[str, str] = {"name": author.name}
        if getattr(author, "url", None):
            author_data["url"] = author.url
        if getattr(author, "icon_url", None):
            author_data["icon_url"] = author.icon_url
        payload["author"] = author_data
    provider = getattr(em, "provider", None)
    if provider and (getattr(provider, "name", None) or getattr(provider, "url", None)):
        provider_data: Dict[str, str] = {}
        if getattr(provider, "name", None):
            provider_data["name"] = provider.name
        if getattr(provider, "url", None):
            provider_data["url"] = provider.url
        payload["provider"] = provider_data
    thumbnail = getattr(em, "thumbnail", None)
    if thumbnail and getattr(thumbnail, "url", None):
        payload["thumbnail"] = {"url": thumbnail.url}
    if len(payload) <= 1:
        return None
    return discord.Embed.from_dict(payload)


def _copy_extra_embed(em: discord.Embed, default_colour: discord.Colour) -> Optional[discord.Embed]:
    em_type = (getattr(em, "type", None) or "rich").lower()
    if em_type in ("image", "gifv"):
        return None
    if em_type == "video":
        return _copy_video_embed(em, default_colour)
    has_content = any(
        (
            getattr(em, "title", None),
            getattr(em, "description", None),
            getattr(em, "fields", None),
            getattr(getattr(em, "author", None), "name", None),
            getattr(getattr(em, "footer", None), "text", None),
            getattr(getattr(em, "image", None), "url", None),
            getattr(getattr(em, "thumbnail", None), "url", None),
        )
    )
    if not has_content:
        return None
    copy_fn = getattr(em, "copy", None)
    return copy_fn() if callable(copy_fn) else copy.deepcopy(em)


def _format_reply_summary(ref_msg: Any) -> Tuple[str, str]:
    ref_author = getattr(ref_msg, "author", None)
    author_name = (
        getattr(ref_author, "display_name", None)
        or getattr(ref_author, "name", None)
        or _("Unknown")
    )
    field_name = _("Replying to {author}").format(author=author_name)[:_MAX_FIELD_NAME_CHARS]

    ref_content = getattr(ref_msg, "system_content", None) or getattr(ref_msg, "content", "") or ""
    media_parts: List[str] = []
    ref_attachments = getattr(ref_msg, "attachments", None) or []
    if ref_attachments:
        if len(ref_attachments) == 1:
            att_name = getattr(ref_attachments[0], "filename", None)
            media_parts.append(
                f"[{_('Attachment')}: {att_name}]" if att_name else f"[{_('1 attachment')}]"
            )
        else:
            media_parts.append(f"[{len(ref_attachments)} {_('attachments')}]")
    ref_stickers = getattr(ref_msg, "stickers", None) or []
    if ref_stickers:
        names = [getattr(s, "name", None) or _("sticker") for s in ref_stickers]
        media_parts.append(f"[{_('Sticker')}: {', '.join(names)}]")
    ref_embeds = getattr(ref_msg, "embeds", None) or []
    if ref_embeds:
        label = _("embed") if len(ref_embeds) == 1 else _("embeds")
        media_parts.append(f"[{len(ref_embeds)} {label}]")

    media_summary = " ".join(media_parts)
    if ref_content and media_summary:
        body = f"{ref_content}\n{media_summary}"
    elif ref_content:
        body = ref_content
    elif media_summary:
        body = media_summary
    else:
        body = _("*Empty message*")

    ref_jump = getattr(ref_msg, "jump_url", "") or ""
    ref_link = f"\n\n{ref_jump}" if ref_jump else ""
    max_body = _MAX_FIELD_VALUE_CHARS - len(ref_link)
    if len(body) > max_body:
        cut = max(0, max_body - 1)
        body = f"{body[:cut]}\N{HORIZONTAL ELLIPSIS}" if cut > 0 else "\N{HORIZONTAL ELLIPSIS}"
    value = f"{body}{ref_link}"
    if len(value) > _MAX_FIELD_VALUE_CHARS:
        value = value[:_MAX_FIELD_VALUE_CHARS]
    return field_name, value


async def _format_reply_field(
    guild: discord.Guild, message: discord.Message
) -> Optional[Tuple[str, str]]:
    msg_ref = getattr(message, "reference", None)
    if msg_ref is None or _is_forward_reference(msg_ref):
        return None

    ref_msg = getattr(msg_ref, "resolved", None)
    if ref_msg is None and getattr(msg_ref, "message_id", None):
        ref_channel_id = getattr(msg_ref, "channel_id", None)
        ref_channel = None
        if ref_channel_id is not None:
            get_cot = getattr(guild, "get_channel_or_thread", None)
            if callable(get_cot):
                ref_channel = get_cot(ref_channel_id)
            if ref_channel is None:
                get_ch = getattr(guild, "get_channel", None)
                if callable(get_ch):
                    ref_channel = get_ch(ref_channel_id)
        if ref_channel is None and (
            ref_channel_id is None
            or ref_channel_id == getattr(getattr(message, "channel", None), "id", None)
        ):
            ref_channel = getattr(message, "channel", None)
        fetch_fn = getattr(ref_channel, "fetch_message", None)
        if callable(fetch_fn):
            try:
                ref_msg = await fetch_fn(msg_ref.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
                ref_msg = None

    if ref_msg is None:
        return None
    if isinstance(ref_msg, discord.DeletedReferencedMessage):
        return _("Replying to deleted message"), _("*Original message was deleted.*")
    return _format_reply_summary(ref_msg)


def _format_poll_field(poll: Any) -> Optional[Tuple[str, str]]:
    if poll is None:
        return None
    raw_q = getattr(poll, "question", "")
    question = (getattr(raw_q, "text", raw_q) or _("Poll")).strip()

    is_closed = False
    for attr in ("is_finalized", "is_finalised"):
        fn = getattr(poll, attr, None)
        if callable(fn):
            is_closed = bool(fn())
            break
    if not is_closed and getattr(poll, "closed", False) is True:
        is_closed = True
    status_line = _("Status: Closed") if is_closed else _("Status: Open")

    answer_lines: List[str] = []
    for ans in getattr(poll, "answers", None) or []:
        text = getattr(ans, "text", None) or getattr(getattr(ans, "media", None), "text", "") or ""
        emoji = getattr(ans, "emoji", None) or getattr(getattr(ans, "media", None), "emoji", None)
        votes = getattr(ans, "vote_count", 0) or 0
        vote_label = _("vote") if votes == 1 else _("votes")
        prefix = f"{emoji} " if emoji else ""
        answer_lines.append(f"- {prefix}{text} ({votes} {vote_label})")

    header = f"**{question}**"
    footer = status_line
    parts = [header, *answer_lines, footer]
    value = "\n".join(parts)
    if len(value) <= _MAX_FIELD_VALUE_CHARS:
        return _("Poll"), value

    kept: List[str] = []
    overhead = len(header) + len(footer) + 2  # surrounding newlines
    available = _MAX_FIELD_VALUE_CHARS - overhead
    for idx, line in enumerate(answer_lines):
        remaining_note = f"\n... (+{len(answer_lines) - idx} more)"
        needed = len(line) + (1 if kept else 0)
        if sum(len(k) for k in kept) + max(0, len(kept) - 1) + needed + len(remaining_note) <= available:
            kept.append(line)
        else:
            if len(remaining_note) <= available - sum(len(k) for k in kept) - max(0, len(kept) - 1):
                kept.append(remaining_note.lstrip("\n"))
            break
    trimmed = "\n".join([header, *kept, footer])
    if len(trimmed) > _MAX_FIELD_VALUE_CHARS:
        trimmed = f"{trimmed[:_MAX_FIELD_VALUE_CHARS - 1]}\N{HORIZONTAL ELLIPSIS}"
    return _("Poll"), trimmed


def _extract_message_parts(
    message: discord.Message,
) -> Tuple[str, List[Any], List[Any], List[discord.Embed]]:
    base_text = getattr(message, "system_content", None) or getattr(message, "content", "") or ""
    attachments = list(getattr(message, "attachments", None) or [])
    stickers = list(getattr(message, "stickers", None) or [])
    embeds = list(getattr(message, "embeds", None) or [])

    snapshots = list(getattr(message, "message_snapshots", None) or [])
    fwd_blocks: List[str] = []
    for snap in snapshots:
        snap_text = getattr(snap, "system_content", None) or getattr(snap, "content", "") or ""
        if snap_text:
            quoted = "\n".join(f"> {line}" for line in snap_text.splitlines())
            fwd_blocks.append(f"> **{_('Forwarded message')}**\n{quoted}")
        else:
            fwd_blocks.append(f"> **{_('Forwarded message')}**")
        attachments.extend(getattr(snap, "attachments", None) or [])
        stickers.extend(getattr(snap, "stickers", None) or [])
        embeds.extend(getattr(snap, "embeds", None) or [])

    sections = [part for part in (base_text, *fwd_blocks) if part]
    return "\n\n".join(sections), attachments, stickers, embeds


def _build_media_items(
    attachments: Sequence[Any],
    stickers: Sequence[Any],
    embeds: Sequence[discord.Embed],
) -> Tuple[List[_MediaItem], List[str], List[discord.Embed]]:
    items: List[_MediaItem] = []
    lottie_names: List[str] = []
    non_image_embeds: List[discord.Embed] = []

    for att in attachments:
        filename = getattr(att, "filename", None) or "attachment"
        url = getattr(att, "url", "") or ""
        content_type = getattr(att, "content_type", None)
        size = getattr(att, "size", None)
        spoiler_attr = getattr(att, "is_spoiler", False)
        is_spoiler = (
            bool(spoiler_attr())
            if callable(spoiler_attr)
            else (bool(spoiler_attr) or filename.startswith("SPOILER_"))
        )
        is_raster = _is_attachment_raster(filename, url, content_type)
        items.append(
            _MediaItem(
                kind="attachment",
                filename=filename,
                url=url,
                content_type=content_type,
                size=size,
                is_spoiler=is_spoiler,
                is_raster=is_raster,
                source=att,
            )
        )

    for sticker in stickers:
        fmt = getattr(getattr(sticker, "format", None), "name", "").lower()
        url = getattr(sticker, "url", "") or ""
        name = getattr(sticker, "name", None) or _("Sticker")
        if fmt == "lottie" or url.lower().split("?", 1)[0].endswith(".json"):
            lottie_names.append(str(name))
            continue
        filename = _sticker_filename(sticker, fmt, url)
        ext = _extract_extension(filename)
        items.append(
            _MediaItem(
                kind="sticker",
                filename=filename,
                url=url,
                content_type=_EXTENSION_MIME_MAP.get(ext),
                size=None,
                is_spoiler=False,
                is_raster=True,
                source=sticker,
            )
        )

    for em in embeds:
        em_type = (getattr(em, "type", None) or "rich").lower()
        if em_type in ("image", "gifv"):
            media_url = _extract_image_embed_url(em)
            if media_url:
                items.append(
                    _MediaItem(
                        kind="embed_image",
                        filename=_clean_filename(media_url),
                        url=media_url,
                        content_type=None,
                        size=None,
                        is_spoiler=False,
                        is_raster=is_raster_image_media(media_url, None),
                        source=em,
                    )
                )
        else:
            non_image_embeds.append(em)

    return items, lottie_names, non_image_embeds


async def _try_imgur_stage(
    item: _MediaItem,
    *,
    session: Optional[aiohttp.ClientSession],
    client_id: Optional[str],
    upload_url: str,
    semaphore: asyncio.Semaphore,
) -> _ImgurStageResult:
    if item.is_spoiler or not item.is_raster or not client_id or not _is_session_open(session):
        if item.kind == "embed_image":
            return _ImgurStageResult(direct_url_fallback=item.url)
        if item.kind == "sticker" and _is_http_url(item.url):
            return _ImgurStageResult(direct_url_fallback=item.url)
        return _ImgurStageResult()

    if item.size is not None and item.size > IMGUR_MAX_BYTES:
        return _ImgurStageResult()

    async with semaphore:
        if item.kind == "attachment":
            try:
                raw = await item.source.read()
            except (discord.DiscordException, AttributeError, OSError, RuntimeError, TypeError):
                return _ImgurStageResult()
            if not isinstance(raw, (bytes, bytearray)):
                return _ImgurStageResult()
            raw_bytes = bytes(raw)
            imgur_url = await upload_to_imgur(
                session, raw_bytes, item.filename, item.content_type, client_id, upload_url=upload_url
            )
            return _ImgurStageResult(imgur_url=imgur_url, raw_bytes=raw_bytes if imgur_url is None else None)

        if item.kind == "sticker":
            raw_bytes = await _read_sticker_bytes(item.source, session, item.url, IMGUR_MAX_BYTES)
            if raw_bytes is None:
                return _ImgurStageResult(direct_url_fallback=item.url if _is_http_url(item.url) else None)
            imgur_url = await upload_to_imgur(
                session, raw_bytes, item.filename, item.content_type, client_id, upload_url=upload_url
            )
            return _ImgurStageResult(
                imgur_url=imgur_url,
                raw_bytes=raw_bytes if imgur_url is None else None,
                direct_url_fallback=item.url if _is_http_url(item.url) else None,
            )

        # embed_image
        fetched_bytes, resp_ct = await _fetch_url_bytes(session, item.url, max_bytes=IMGUR_MAX_BYTES)
        if fetched_bytes is None or not is_raster_image_media(item.url, resp_ct):
            return _ImgurStageResult(direct_url_fallback=item.url)
        imgur_url = await upload_to_imgur(
            session, fetched_bytes, item.filename, resp_ct or item.content_type, client_id, upload_url=upload_url
        )
        return _ImgurStageResult(
            imgur_url=imgur_url,
            raw_bytes=fetched_bytes if imgur_url is None else None,
            direct_url_fallback=item.url,
        )


async def _allocate_media_result(
    item: _MediaItem,
    stage: _ImgurStageResult,
    state: _PostMediaState,
    session: Optional[aiohttp.ClientSession],
) -> None:
    if stage.imgur_url:
        state.embed_image_urls.append(stage.imgur_url)
        return

    if item.kind == "embed_image":
        raw = stage.raw_bytes
        if (
            raw is None
            and _is_discord_cdn_url(item.url)
            and state.can_attach
            and len(state.files) < _MAX_FILES
        ):
            raw, _ct = await _fetch_url_bytes(session, item.url, max_bytes=state.remaining_file_bytes)
        if (
            raw is not None
            and _is_discord_cdn_url(item.url)
            and state.can_attach
            and len(state.files) < _MAX_FILES
            and len(raw) <= state.remaining_file_bytes
        ):
            state.files.append(discord.File(io.BytesIO(raw), filename=item.filename, spoiler=False))
            state.remaining_file_bytes -= len(raw)
            return
        if stage.direct_url_fallback:
            state.embed_image_urls.append(stage.direct_url_fallback)
        return

    can_fit_file = (
        state.can_attach
        and len(state.files) < _MAX_FILES
        and (item.size is None or item.size <= state.remaining_file_bytes)
    )
    if not can_fit_file:
        if item.kind == "sticker" and stage.direct_url_fallback:
            state.embed_image_urls.append(stage.direct_url_fallback)
        else:
            state.fallback_links.append(_format_link(item.filename, item.url, item.is_spoiler))
        return

    raw = stage.raw_bytes
    if raw is None:
        if item.kind == "attachment":
            try:
                loaded = await item.source.read()
                raw = bytes(loaded) if isinstance(loaded, (bytes, bytearray)) else None
            except (discord.DiscordException, AttributeError, OSError, RuntimeError, TypeError):
                raw = None
        else:
            raw = await _read_sticker_bytes(item.source, session, item.url, state.remaining_file_bytes)

    if raw is not None and len(raw) <= state.remaining_file_bytes:
        state.files.append(discord.File(io.BytesIO(raw), filename=item.filename, spoiler=item.is_spoiler))
        state.remaining_file_bytes -= len(raw)
        return

    if item.kind == "sticker" and stage.direct_url_fallback:
        state.embed_image_urls.append(stage.direct_url_fallback)
    else:
        state.fallback_links.append(_format_link(item.filename, item.url, item.is_spoiler))


def _pack_link_fields(title_single: str, title_multi: str, links: Sequence[str]) -> List[Tuple[str, str]]:
    if not links:
        return []
    name = title_single if len(links) == 1 else title_multi
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    for link in links:
        entry = link[:_MAX_FIELD_VALUE_CHARS]
        sep_len = 1 if current else 0
        if current and current_len + sep_len + len(entry) > _MAX_FIELD_VALUE_CHARS:
            chunks.append("\n".join(current))
            current = [entry]
            current_len = len(entry)
        else:
            current.append(entry)
            current_len += sep_len + len(entry)
    if current:
        chunks.append("\n".join(current))
    return [(name, chunk) for chunk in chunks]


def _enforce_primary_char_budget(primary: discord.Embed, jump_url: str = "") -> None:
    if len(primary) <= _MAX_EMBED_CHARS:
        return
    if primary.description:
        excess = len(primary) - _MAX_EMBED_CHARS
        keep = len(primary.description) - excess
        suffix = f"\n\n{jump_url}" if jump_url and primary.description.endswith(f"\n\n{jump_url}") else ""
        if suffix and keep > len(suffix) + 10:
            body_keep = keep - len(suffix)
            primary.description = (
                f"{primary.description[:body_keep - 1]}\N{HORIZONTAL ELLIPSIS}{suffix}"
                if body_keep > 1
                else suffix.lstrip()
            )
        elif keep >= 1:
            primary.description = (
                f"{primary.description[:keep - 1]}\N{HORIZONTAL ELLIPSIS}" if keep > 1 else "\N{HORIZONTAL ELLIPSIS}"
            )
        else:
            primary.description = None
    while len(primary) > _MAX_EMBED_CHARS and primary.fields:
        last_idx = len(primary.fields) - 1
        last_field = primary.fields[last_idx]
        excess = len(primary) - _MAX_EMBED_CHARS
        if len(last_field.value) > excess + 20:
            new_val = f"{last_field.value[:len(last_field.value) - excess - 1]}\N{HORIZONTAL ELLIPSIS}"
            primary.set_field_at(last_idx, name=last_field.name, value=new_val, inline=last_field.inline)
        else:
            primary.remove_field(last_idx)


def _enforce_total_embed_budget(embeds: List[discord.Embed], jump_url: str = "") -> List[discord.Embed]:
    if not embeds:
        return embeds
    _enforce_primary_char_budget(embeds[0], jump_url=jump_url)
    result: List[discord.Embed] = [embeds[0]]
    total_chars = len(embeds[0])

    for em in embeds[1:]:
        em_len = len(em)
        if total_chars + em_len <= _MAX_EMBED_CHARS:
            result.append(em)
            total_chars += em_len
            continue
        remaining = _MAX_EMBED_CHARS - total_chars
        if remaining <= 0:
            break
        desc = em.description or ""
        overhead = em_len - len(desc)
        avail_desc = remaining - overhead
        if desc and avail_desc >= 50:
            em.description = f"{desc[:avail_desc - 1]}\N{HORIZONTAL ELLIPSIS}"
            if total_chars + len(em) <= _MAX_EMBED_CHARS:
                result.append(em)
                total_chars += len(em)
                continue
        continue
    return result


def _assemble_embeds(
    *,
    guild: discord.Guild,
    message: discord.Message,
    colour: discord.Colour,
    combined_text: str,
    pending_fields: List[Tuple[str, str]],
    media_state: _PostMediaState,
    extra_embeds: Sequence[discord.Embed],
) -> List[discord.Embed]:
    channel = getattr(message, "channel", None)
    author = getattr(message, "author", None)
    jump_url = getattr(message, "jump_url", "") or ""

    primary = discord.Embed(timestamp=getattr(message, "created_at", None), url=jump_url, color=colour)
    author_name = (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or _("Unknown")
    )[:_MAX_FIELD_NAME_CHARS]
    primary.set_author(
        name=author_name,
        url=jump_url or None,
        icon_url=getattr(author, "display_avatar", None),
    )
    channel_name = getattr(channel, "name", None) or _("unknown")
    primary.set_footer(text=f"{guild.name} | {channel_name}"[:2048])

    if combined_text:
        with_context = f"{combined_text}\n\n{jump_url}" if jump_url else combined_text
        if len(with_context) <= _MAX_DESC_CHARS:
            primary.description = with_context
        else:
            primary.description = (
                combined_text
                if len(combined_text) <= _MAX_DESC_CHARS
                else f"{combined_text[:_MAX_DESC_CHARS - 1]}\N{HORIZONTAL ELLIPSIS}"
            )
            if jump_url:
                pending_fields.insert(0, (_("Context"), jump_url))
    elif jump_url:
        primary.description = jump_url

    image_urls = media_state.embed_image_urls
    if image_urls:
        primary.set_image(url=image_urls[0])

    extra_image_urls = image_urls[1:]
    reserved_for_extra = min(len(extra_embeds), _MAX_RESERVED_EXTRA_EMBEDS)
    max_extra_images = (_MAX_EMBEDS - 1) - reserved_for_extra
    kept_extra_images = extra_image_urls[:max_extra_images]
    spilled_images = extra_image_urls[max_extra_images:]

    if spilled_images:
        spill_links = [
            f"[{_('Image')} {idx + 1}]({url})"
            for idx, url in enumerate(spilled_images, start=1 + len(kept_extra_images))
        ]
        pending_fields.extend(
            _pack_link_fields(_("Additional Images"), _("Additional Images"), spill_links)
        )

    for fname, fval in pending_fields[:_MAX_FIELDS]:
        primary.add_field(name=fname[:_MAX_FIELD_NAME_CHARS], value=fval[:_MAX_FIELD_VALUE_CHARS], inline=False)

    extra_image_embeds: List[discord.Embed] = []
    for img_idx, img_url in enumerate(kept_extra_images, start=1):
        group = img_idx // 4
        grid_url = jump_url if group == 0 else f"{jump_url}#{group + 1}"
        img_em = discord.Embed(url=grid_url, color=colour)
        img_em.set_image(url=img_url)
        extra_image_embeds.append(img_em)

    remaining_slots = _MAX_EMBEDS - (1 + len(extra_image_embeds))
    assembled = [primary, *extra_image_embeds, *extra_embeds[:remaining_slots]]
    return _enforce_total_embed_budget(assembled, jump_url=jump_url)


async def build_starboard_post(
    *,
    bot: Any,
    guild: discord.Guild,
    star_channel: Any,
    message: discord.Message,
    starboard: StarboardEntry,
    session: Optional[aiohttp.ClientSession],
    warn_missing_imgur_once: Optional[Callable[[], None]] = None,
    upload_url: str = IMGUR_UPLOAD_URL,
) -> StarboardPost:
    """Extract all message content, route media via Imgur/Discord files, and assemble embeds."""
    channel = getattr(message, "channel", None)
    author = getattr(message, "author", None)

    client_id = await _resolve_client_id(bot)
    colour = await _resolve_embed_colour(bot, channel, author, starboard)

    combined_text, attachments, stickers, raw_embeds = _extract_message_parts(message)
    media_items, lottie_names, non_image_embeds = _build_media_items(
        attachments, stickers, raw_embeds
    )

    raw_limit = getattr(guild, "filesize_limit", None) or _DEFAULT_FILESIZE_LIMIT
    media_state = _PostMediaState(
        can_attach=_can_attach_files(star_channel, guild),
        remaining_file_bytes=int(raw_limit * 0.95),
    )

    if not client_id and any(not item.is_spoiler and item.is_raster for item in media_items):
        if callable(warn_missing_imgur_once) and not media_state.missing_imgur_notified:
            media_state.missing_imgur_notified = True
            warn_missing_imgur_once()

    semaphore = asyncio.Semaphore(IMGUR_CONCURRENCY)
    stage_results = await asyncio.gather(
        *(
            _try_imgur_stage(
                item,
                session=session,
                client_id=client_id,
                upload_url=upload_url,
                semaphore=semaphore,
            )
            for item in media_items
        )
    )
    for item, stage in zip(media_items, stage_results):
        await _allocate_media_result(item, stage, media_state, session)

    pending_fields: List[Tuple[str, str]] = []
    reply_field = await _format_reply_field(guild, message)
    if reply_field is not None:
        pending_fields.append(reply_field)

    poll_field = _format_poll_field(getattr(message, "poll", None))
    if poll_field is not None:
        pending_fields.append(poll_field)

    if lottie_names:
        stickers_val = ", ".join(lottie_names)
        if len(stickers_val) > _MAX_FIELD_VALUE_CHARS:
            stickers_val = f"{stickers_val[:_MAX_FIELD_VALUE_CHARS - 1]}\N{HORIZONTAL ELLIPSIS}"
        pending_fields.append((_("Stickers"), stickers_val))

    pending_fields.extend(
        _pack_link_fields(_("Attachment"), _("Attachments"), media_state.fallback_links)
    )

    copied_extra_embeds = [
        copied
        for em in non_image_embeds
        if (copied := _copy_extra_embed(em, colour)) is not None
    ]

    final_embeds = _assemble_embeds(
        guild=guild,
        message=message,
        colour=colour,
        combined_text=combined_text,
        pending_fields=pending_fields,
        media_state=media_state,
        extra_embeds=copied_extra_embeds,
    )
    return StarboardPost(embeds=final_embeds, files=media_state.files)
