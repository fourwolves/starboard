# Starboard Full Message Content & Imgur Image Hosting — Design Spec

## 1. Intent & Why
Starboard posts built by `_build_embed` in `events.py` currently fail to embed uploaded images because Discord appends signed `?ex=...&is=...&hm=...` query parameters to CDN URLs, causing `attachment.url.lower().endswith(...)` to fail and emit `[filename](url)` text links instead. Signed Discord CDN links also expire externally and break permanently if the original message is deleted. Meanwhile, other message content—attachments paired with link embeds, videos/audio, spoilers, stickers, polls, forwarded messages, and uncached or long replies—is dropped or truncated.

The goal is for every starboard post to permanently host unspoilered images on Imgur via the Imgur v3 API, attach non-image files and spoilered media directly as Discord attachments so they play or blur inline, and display all content from the starred message in one clean starboard post.

## 2. Goals, Non-Goals, and Anti-Goals
### Goals
- Re-upload unspoilered raster images (`png`, `jpg`/`jpeg`, `gif`, `apng`, `tiff`, `bmp`, `webp`, and raster stickers) <= 10 MB to Imgur (`POST https://api.imgur.com/3/image`) using Red's shared API token store (`bot.get_shared_api_tokens("imgur")`, key `client_id`).
- Convert `.webp` images in memory via `Pillow` before uploading to Imgur (static WebP -> PNG; animated WebP -> animated GIF), since Imgur's v3 API rejects raw WebP.
- Display multiple Imgur-hosted images using Discord's shared-URL multi-image embed grids without duplicating the message text, author, reply, or footer.
- Re-attach videos, audio, non-image documents, spoilered images/files, and any images that cannot go to Imgur (missing `client_id`, Imgur error/timeout/rate-limit, or > 10 MB) directly as `discord.File(..., spoiler=...)` on the starboard post when within `guild.filesize_limit` and `star_channel` grants `attach_files` (falling back to embed field links, wrapped in `||...||` for spoilers, when oversized or lacking `attach_files`).
- Preserve all content from a starred message together:
  - Message text (`system_content`).
  - Both `message.attachments` and `message.embeds` when present on the same message.
  - Original rich/link embeds (copied via `.copy()` rather than mutating `message.embeds` in place). For `image`/`gifv` link embeds (e.g., direct image links, Tenor/Giphy), extract the displayable image/GIF URL (re-uploading to Imgur if it's a Discord CDN raster image <= 10 MB, or embedding the external URL directly).
  - Replies (`message.reference`): use `resolved` when cached or fetch the referenced message when uncached (`NotFound`/`Forbidden` handled safely); fix the 1,024-char truncation slice (`1024 - len(ref_link) - 1`); include a media indicator if the replied-to message had attachments, stickers, or embeds.
  - Stickers (`message.stickers`): raster stickers (`png`, `apng`, `gif`) uploaded to Imgur (with `discord.File`/link fallback); Lottie JSON vector stickers (`lottie`) listed by name in an embed field.
  - Polls (`getattr(message, "poll", None)`): display poll question, options, vote counts, and open/closed status.
  - Forwarded messages (`getattr(message, "message_snapshots", None)`): extract text, embeds, attachments, and stickers from forwarded `MessageSnapshot` objects so starred forwarded posts render their full content instead of posting blank.

### Non-Goals
- OAuth2 Imgur account/album management or deleting images from Imgur when a post is unstarred.
- Retroactively migrating already-posted historical starboard messages.
- Syncing later edits of the original message after it has been posted to the starboard.

### Anti-Goals
- Failing to post a starred message because Imgur is unconfigured, rate-limited, unreachable, or rejects a file.
- Duplicating the message text, author header, reply field, and footer across every image embed.
- Mutating cached `discord.Message.embeds` objects in place.
- Exceeding Discord's per-message limits (10 embeds, 6,000 total embed chars, 4,096 description chars, 1,024 field chars, 10 files, `guild.filesize_limit` total upload bytes).

## 3. Constraints
- Red-DiscordBot >= 3.5.0 (`discord.py` 2.x), `aiohttp` (bundled with Red/`discord.py`), and `"Pillow"` added to `requirements` in `info.json` (plus `"attach_files"` added to `permissions` in `info.json`).
- Imgur v3 upload endpoint (`POST https://api.imgur.com/3/image`, `Authorization: Client-ID <client_id>`): 10 MB upload cap, no native WebP support.
- Fix `cog_unload` in `starboard.py` (guarding the non-existent `self.init_task`) so the shared `aiohttp.ClientSession` and `cleanup_loop` close cleanly on cog unload/reload.

## 4. Approaches Considered
1. **Dedicated Post & Imgur Builder Module (`post_builder.py`), Single-Pass Send *(Chosen)*:** Dedicated module for content extraction, concurrent `aiohttp` Imgur uploads + `Pillow` WebP conversion, `discord.File` preparation, and embed grid assembly, sent in one `star_channel.send(count_msg, embeds=..., files=...)` call. Keeps `events.py` focused on reaction state, avoids announcement-channel edit rate limits and edit flicker, and is unit-testable without a live bot.
2. **Two-Phase Post (Immediate Send + Background Imgur Edit):** Rejected due to embed edit flicker, announcement-channel edit rate limits, and race conditions if unstarred mid-upload.
3. **In-Place Refactor Inside `events.py`:** Rejected because `events.py` is already ~480 lines of reaction/config management, making HTTP session handling, image conversion, and content parsing harder to isolate and test.

## 5. Decided Design
- **Module & Session Lifecycle:** `Starboard` (`starboard.py`) initializes an `aiohttp.ClientSession` in `cog_load` and closes it in `cog_unload`. A new `post_builder.py` module exposes an async builder returning `StarboardPost(embeds: List[discord.Embed], files: List[discord.File])` called by `StarboardEvents._update_stars`.
- **Imgur Configuration:** Read `client_id` via `await self.bot.get_shared_api_tokens("imgur")`. Display Imgur token status (`Configured` / `Not configured`) in `format_starboard`. Log a one-time warning if `client_id` is missing and fall back cleanly to `discord.File`.
- **Concurrency & Timeouts:** Cap concurrent Imgur uploads per starred message with `asyncio.Semaphore(4)` and a 15-second timeout per upload.
- **Media Routing:**
  - Unspoilered raster image attachments & raster stickers (`png`, `jpg`/`jpeg`, `gif`, `apng`, `webp`, `tiff`, `bmp` detected via `content_type` and `filename`, excluding `svg`): convert WebP via `Pillow`, upload to Imgur when <= 10 MB and `client_id` is configured; route failures or > 10 MB images to the `discord.File` fallback queue.
  - Videos, audio, SVGs, other files, spoilered media, and Imgur fallbacks: attach as `discord.File(..., spoiler=is_spoiler)` up to 10 files and 95% of `guild.filesize_limit` when `star_channel.permissions_for(guild.me).attach_files` is `True`; overflow items degrade to clickable links (`||[name](url)||` if spoilered) in an embed field.
- **Embed Layout & Budgets:**
  - Primary embed (`url=message.jump_url`): author header, starboard colour, description (message text + forwarded text + jump link when <= 4,096 chars, else `"Context"` field for jump link), reply field, poll field, Lottie sticker field, fallback attachment links field, timestamp, footer (`"{guild.name} | {channel.name}"`), and first Imgur image.
  - Additional Imgur images 2..4 use image-only embeds with `url=message.jump_url` (Discord's 2x2 grid); images 5..8 use `f"{message.jump_url}#2"`, etc., within Discord's 10-embed cap.
  - Copied rich embeds from the original/forwarded message are appended within the 10-embed and 6,000-character total embed budgets (reserving embed slots or spilling extra image URLs to a links field if needed so neither text embeds nor images are dropped silently).

## 6. Left to the Builder
- Internal helper/dataclass names inside `post_builder.py`, exact field labels and i18n `_()` strings, animated WebP frame disposal details, and unit test suite structure.
