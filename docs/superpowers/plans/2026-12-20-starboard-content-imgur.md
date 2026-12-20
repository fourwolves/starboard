# Starboard Full Message Content & Imgur Image Hosting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Permanently host starred unspoilered images on Imgur via the Imgur v3 API, re-attach non-image files and spoilers inline as Discord files, and preserve every part of a starred message (text, attachments, embeds, replies, stickers, polls, and forwarded snapshots) in one starboard post.

**Architecture:** Extract media classification, Pillow WebP conversion, concurrent Imgur v3 uploads, Option A Discord file fallback routing, and Discord embed-grid assembly into a dedicated `post_builder.py` module returning `StarboardPost(embeds, files)`. Manage a shared `aiohttp.ClientSession` on the `Starboard` cog lifecycle in `starboard.py` and call the builder in a single pass from `StarboardEvents._update_stars` in `events.py`.

**Tech Stack:** Python 3.11 / Red-DiscordBot >= 3.5.0 (`discord.py` 2.x), `aiohttp`, `Pillow`, `pytest` + `pytest-asyncio`.

**Spec:** [docs/superpowers/specs/2026-12-20-starboard-content-imgur-design.md](file:///c:/Users/laika/code/starboard/docs/superpowers/specs/2026-12-20-starboard-content-imgur-design.md)

## Global Constraints

- Target Red-DiscordBot `>= 3.5.0` (`discord.py` 2.x), `aiohttp`, and `"Pillow"` added to `requirements` in `info.json` (plus `"attach_files"` added to `permissions` in `info.json`).
- Read Imgur API credentials via `await bot.get_shared_api_tokens("imgur")` (`client_id` key); upload unspoilered raster images (`png`, `jpg`/`jpeg`, `gif`, `apng`, `tiff`/`tif`, `bmp`, `webp`, and raster stickers; never `svg`) `<= 10 MB` (`10 * 1024 * 1024` bytes) to `POST https://api.imgur.com/3/image` with header `Authorization: Client-ID <client_id>`, `asyncio.Semaphore(4)` concurrency cap, and `15.0` second per-upload timeout.
- Convert `.webp` images in memory via `Pillow` before Imgur upload (static WebP -> PNG; multi-frame animated WebP -> animated GIF preserving frame durations and loop count) off the event loop (`asyncio.to_thread`), checking the `10 MB` Imgur cap *after* normalization.
- Option A media routing: videos, audio, non-image files, SVGs, spoilered media (`spoiler=True`), and any raster images that cannot upload to Imgur (missing `client_id`, Imgur error/timeout/rate-limit, or `> 10 MB`) are attached as `discord.File(..., spoiler=...)` up to `10` files and `95%` of `guild.filesize_limit` (default `25 * 1024 * 1024` if missing) when `star_channel.permissions_for(guild.me).attach_files` is `True`; items exceeding file count/size or lacking `attach_files` degrade to clickable embed field links (`||[filename](url)||` when spoilered).
- Never mutate `message.embeds` in place. Respect all Discord per-message caps: `<= 10` embeds, `<= 6000` total characters across all embeds, `<= 4096` embed description chars, `<= 1024` embed field value chars, `<= 25` fields per embed, `<= 10` files.
- Display multiple Imgur-hosted images using Discord's shared-URL multi-image grids (images 1..4 share `url=message.jump_url` with text/metadata only on embed 1; images 5..8 share `f"{message.jump_url}#2"`, etc.) without repeating message text, author, reply, or footer.

## Review Focus

1. **Signed Discord CDN URLs with query params & missing `content_type`:** `https://cdn.discordapp.com/.../cat.png?ex=6583&is=6570&hm=abcd` with `content_type=None` must be detected as a raster image by parsing URL/filename path before `?` (Task 1).
2. **WebP `< 10 MB` expanding `> 10 MB` after PNG/GIF conversion:** `upload_to_imgur` must enforce `IMGUR_MAX_BYTES` *after* WebP normalization and return `None` so the original `< 10 MB` `.webp` falls back to `discord.File` instead of failing or vanishing (Task 1).
3. **Oversized attachments (`attachment.size > filesize_budget` and `> 10 MB`):** `build_starboard_post` must inspect known `size` *before* calling `attachment.read()` and emit a fallback link without loading 50-500 MB into RAM (Task 2).
4. **Forwarded messages (`message_snapshots`) with `MessageReferenceType.forward`:** Forward references must NOT render a bogus `"Replying to ..."` field, while forwarded text, attachments, stickers, and embeds from `message_snapshots` all render on the starboard post (Task 2).
5. **Image-only or `> 1024`-char replies:** Replying to an attachment/sticker/embed-only message (`system_content == ""`) must produce a non-empty media summary in the reply field, and `> 1024`-char replies must slice to `1024 - len(ref_link) - 1` chars rather than the old `len(ref_link) - 1` bug (Task 2).

---

### Task 1: Test Harness, Media Classification, WebP Normalization & Imgur v3 Client

**Files:**
- Create: `c:\Users\laika\code\starboard\tests\conftest.py`
- Create: `c:\Users\laika\code\starboard\post_builder.py`
- Create: `c:\Users\laika\code\starboard\tests\test_imgur_media.py`

**Interfaces:**
- Consumes: `aiohttp`, `Pillow` (`PIL.Image`, `PIL.ImageSequence`), Red i18n/logging fallbacks
- Produces (`starboard.post_builder`):
  - `IMGUR_UPLOAD_URL = "https://api.imgur.com/3/image"`
  - `IMGUR_MAX_BYTES = 10 * 1024 * 1024`
  - `IMGUR_CONCURRENCY = 4`
  - `IMGUR_TIMEOUT_SECONDS = 15.0`
  - `is_raster_image_media(filename_or_url: str, content_type: Optional[str]) -> bool`
  - `normalize_image_for_imgur(data: bytes, filename: str, content_type: Optional[str]) -> Tuple[bytes, str, str]`
  - `async def upload_to_imgur(session: Optional[aiohttp.ClientSession], data: bytes, filename: str, content_type: Optional[str], client_id: Optional[str], *, timeout: float = IMGUR_TIMEOUT_SECONDS, upload_url: str = IMGUR_UPLOAD_URL) -> Optional[str]`

- [ ] **Step 1: Create `tests/conftest.py` and write failing TDD tests in `tests/test_imgur_media.py`**

`tests/conftest.py` registers the workspace package as `starboard` in `sys.modules` and provides lightweight stubs for `red_commons` and `redbot` when not installed. `tests/test_imgur_media.py` tests:
- `test_is_raster_image_media_handles_signed_cdn_urls_and_excludes_svg_and_video` (signed URL with `?ex=...&is=...&hm=...` and `content_type=None`, `.webp`, `.svg`/`image/svg+xml`, `.mp4`, `.mp3`, `.pdf`).
- `test_normalize_image_for_imgur_converts_static_and_animated_webp` (static WebP -> PNG magic `b"\x89PNG"`; 2-frame animated WebP -> animated GIF with `n_frames == 2`).
- `test_upload_to_imgur_success_and_webp_conversion` (local `aiohttp.web` mock server checking `Authorization: Client-ID test-id`, multipart `image` upload, converted PNG bytes for `.webp`, returns `data.link`).
- `test_upload_to_imgur_handles_missing_key_http_error_timeout_and_post_conversion_size_cap` (missing `client_id`, HTTP 429/500, timeout, and WebP expanding above monkeypatched `IMGUR_MAX_BYTES`).

- [ ] **Step 2: Run pytest to verify tests fail cleanly before implementation**

Run: `uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest tests/test_imgur_media.py -o asyncio_mode=auto -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'starboard.post_builder'`).

- [ ] **Step 3: Implement media classification, WebP normalization, and `upload_to_imgur` in `post_builder.py`**

Implement `is_raster_image_media`, `normalize_image_for_imgur` (lossless PNG for static WebP; `PIL.ImageSequence.Iterator` animated GIF preserving durations, `loop`, and `disposal=2` for animated WebP), and `upload_to_imgur` (running WebP conversion in `asyncio.to_thread`, checking `IMGUR_MAX_BYTES` after normalization, sending multipart `aiohttp.FormData` with `Authorization: Client-ID <client_id>` inside `asyncio.wait_for(..., timeout=timeout)`, returning `None` safely on any error without logging `client_id`).

- [ ] **Step 4: Run pytest to verify Task 1 tests pass**

Run: `uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest tests/test_imgur_media.py -o asyncio_mode=auto -v`
Expected: PASS (all tests in `tests/test_imgur_media.py` pass with pristine output).

---

### Task 2: Unified Starboard Post & Full Message Content Builder

**Files:**
- Modify: `c:\Users\laika\code\starboard\post_builder.py`
- Create: `c:\Users\laika\code\starboard\tests\test_post_builder.py`

**Interfaces:**
- Consumes: `is_raster_image_media`, `upload_to_imgur`, `IMGUR_MAX_BYTES`, `IMGUR_CONCURRENCY`, `IMGUR_UPLOAD_URL` (`starboard.post_builder`); `StarboardEntry` (`starboard.starboard_entry`)
- Produces (`starboard.post_builder`):
  - `@dataclass class StarboardPost: embeds: List[discord.Embed]; files: List[discord.File]`
  - `async def build_starboard_post(*, bot: Any, guild: discord.Guild, star_channel: Any, message: discord.Message, starboard: StarboardEntry, session: Optional[aiohttp.ClientSession], warn_missing_imgur_once: Optional[Callable[[], None]] = None, upload_url: str = IMGUR_UPLOAD_URL) -> StarboardPost`

- [ ] **Step 1: Write failing TDD tests in `tests/test_post_builder.py`**

Cover:
- `test_multi_image_grid_and_no_text_duplication` (5 unspoilered images -> Imgur URLs grouped `jump_url` for embeds 0..3 and `jump_url#2` for embed 4; message text/author/footer only on embed 0).
- `test_message_with_both_rich_embed_and_attachment_does_not_mutate_original` (keeps Imgur image on embed 0 AND copied rich embed; asserts `message.embeds[0]` was NOT mutated).
- `test_option_a_routes_video_audio_pdf_and_spoilers_to_discord_files` (`.mp4`, `.mp3`, `.pdf`, and `SPOILER_secret.png` routed to `post.files` with `spoiler=True` on the spoiler; Imgur NOT called).
- `test_oversized_attachment_skips_read_and_emits_link` (100 MB attachment -> `read` NOT awaited; link in embed field).
- `test_missing_imgur_token_or_attach_files_permission_fallbacks` (missing `client_id` + `attach_files=True` attaches image as `discord.File` and calls `warn_missing_imgur_once`; `attach_files=False` degrades media to links with `||...||` on spoilers).
- `test_uncached_long_and_media_only_replies` (fetches uncached reply via `fetch_message`; `>1024`-char reply preserves `>900` chars + jump link; media-only reply has non-empty indicator).
- `test_forwarded_message_snapshots_and_forward_reference_skip` (`MessageReferenceType.forward` skips `"Replying to ..."` field while forwarded snapshot text, attachments, stickers, and embeds render).
- `test_polls_and_raster_vs_lottie_stickers` (poll question/options/votes/status field; raster PNG sticker uploaded to Imgur; Lottie sticker listed by name).

- [ ] **Step 2: Run pytest to verify new tests fail cleanly**

Run: `uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest tests/test_post_builder.py -o asyncio_mode=auto -v`
Expected: FAIL (`ImportError: cannot import name 'build_starboard_post'`).

- [ ] **Step 3: Implement `StarboardPost` and `build_starboard_post` in `post_builder.py`**

Implement unified extraction across `message` and `message_snapshots`, reply resolution/formatting (skipping forward references), poll formatting, sticker routing (raster vs Lottie), non-mutating embed copying/extraction (`image`/`gifv`/`video`/`rich`), concurrent Option A attachment/Imgur routing with pre-read size guards, and 10-embed / 6,000-char grid assembly.

- [ ] **Step 4: Run pytest across Task 1 and Task 2 tests**

Run: `uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest tests/test_imgur_media.py tests/test_post_builder.py -o asyncio_mode=auto -v`
Expected: PASS (all tests in both suites pass cleanly).

---

### Task 3: Cog Session Lifecycle, Settings Display & Event Wiring

**Files:**
- Modify: `c:\Users\laika\code\starboard\info.json`
- Modify: `c:\Users\laika\code\starboard\starboard.py`
- Modify: `c:\Users\laika\code\starboard\events.py`
- Create: `c:\Users\laika\code\starboard\tests\test_cog_integration.py`

**Interfaces:**
- Consumes: `StarboardPost`, `build_starboard_post` from `starboard.post_builder`

- [ ] **Step 1: Write failing TDD integration tests in `tests/test_cog_integration.py`**

Cover:
- `test_cog_load_and_unload_manage_aiohttp_session_safely` (`cog_load` opens `aiohttp.ClientSession`; `cog_unload` closes session without `AttributeError` on `init_task`).
- `test_format_starboard_and_api_token_listener` (`format_starboard` shows `Configured` vs `Not configured`; `on_red_api_tokens_update("imgur", ...)` resets `_imgur_missing_warned`).
- `test_update_stars_sends_imgur_embeds_and_closes_files` (end-to-end `_update_stars` with local mock Imgur server on a message containing `.webp` + `.mp4` + reply + rich embed, including thread starboard lookup via `get_channel_or_thread`).
- `test_build_embed_compat_wrapper_returns_embeds_and_closes_files`.

- [ ] **Step 2: Run pytest to verify Task 3 tests fail cleanly**

Run: `uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest tests/test_cog_integration.py -o asyncio_mode=auto -v`
Expected: FAIL before `starboard.py` / `events.py` updates.

- [ ] **Step 3: Update `info.json`, `starboard.py`, and `events.py`**

- `info.json`: add `"attach_files"` to `"permissions"`, `"Pillow"` to `"requirements"`.
- `starboard.py`: manage `self.session` and `self._imgur_missing_warned` in `__init__`/`cog_load`/`cog_unload` (guarding `init_task`), add `on_red_api_tokens_update`, and show Imgur API status in `format_starboard`.
- `events.py`: wire `_warn_missing_imgur_once`, `_build_starboard_post`, backwards-compatible `_build_embed` wrapper, `get_channel_or_thread` in `_update_stars`, and single-pass `star_channel.send(count_msg, embeds=..., files=...)` with `finally:` file cleanup.

- [ ] **Step 4: Run full pytest suite & compile check**

Run:
`uv run --no-project --python 3.11 --with pytest --with pytest-asyncio --with discord.py --with aiohttp --with Pillow pytest -o asyncio_mode=auto -v`
`uv run --no-project --python 3.11 python -m py_compile __init__.py converters.py events.py menus.py post_builder.py starboard.py starboard_entry.py`
Expected: all tests PASS and `py_compile` exits 0.
