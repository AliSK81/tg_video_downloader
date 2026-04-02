#!/usr/bin/env python3
"""Download video(s) from public Telegram channel posts (t.me)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yt_dlp
from yt_dlp.utils import DownloadError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
MAX_CHANNEL_PAGES = 2000


def _fetch(url: str) -> str:
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=90) as r:
        return r.read().decode("utf-8", errors="replace")


def list_channel_post_ids(embed_path: str, log: logging.Logger) -> list[int]:
    """Collect message IDs from https://t.me/s/{embed_path} (paginated)."""
    base = f"https://t.me/s/{embed_path}"
    post_re = re.compile(rf"https?://t\.me/{re.escape(embed_path)}/(\d+)\b", re.I)
    before_re = re.compile(rf"https?://t\.me/s/{re.escape(embed_path)}\?before=(\d+)", re.I)
    ids: set[int] = set()
    seen_pages: set[str] = set()
    before: str | None = None

    for _ in range(MAX_CHANNEL_PAGES):
        key = before or "__first__"
        if key in seen_pages:
            break
        seen_pages.add(key)
        page_url = base if before is None else f"{base}?before={before}"
        log.debug("Channel page: %s", page_url)
        try:
            html = _fetch(page_url)
        except (HTTPError, URLError) as e:
            log.error("Failed to load channel listing: %s", e)
            raise
        batch = {int(x) for x in post_re.findall(html)}
        if not batch:
            log.warning("No post links found on %s", page_url)
        ids |= batch
        befores = [int(x) for x in before_re.findall(html)]
        if not befores:
            break
        before = str(min(befores))

    out = sorted(ids, reverse=True)
    log.info("Found %s unique post(s) in channel", len(out))
    return out


def classify_url(url: str) -> tuple[str, dict]:
    """
    ("single", {"post_url", "stem"}) or
    ("channel", {"embed_path", "stem_prefix"})
    embed_path is e.g. 'mychannel' or 'c/1234567890' for t.me URLs.
    """
    raw = url.strip()
    path = urlparse(raw).path.strip("/")
    if not path:
        raise ValueError("Empty t.me path")
    parts = path.split("/")

    if len(parts) >= 3 and parts[0].lower() == "c" and parts[1].isdigit() and parts[2].isdigit():
        cid, pid = parts[1], parts[2]
        return "single", {"post_url": raw, "stem": f"c_{cid}_{pid}"}

    if len(parts) == 2 and parts[0].lower() == "c" and parts[1].isdigit():
        return "channel", {"embed_path": f"c/{parts[1]}", "stem_prefix": f"c_{parts[1]}"}

    if len(parts) == 2 and parts[1].isdigit():
        user = parts[0]
        return "single", {"post_url": raw, "stem": f"{user}_{parts[1]}"}

    if len(parts) == 2 and parts[0].lower() == "s" and not parts[1].isdigit():
        u = parts[1]
        return "channel", {"embed_path": u, "stem_prefix": u}

    if len(parts) == 1 and parts[0].lower() not in ("joinchat", "addstickers", "iv"):
        u = parts[0]
        if u.lower() == "s":
            raise ValueError("Invalid channel URL")
        return "channel", {"embed_path": u, "stem_prefix": u}

    raise ValueError(
        "Expected https://t.me/channel, https://t.me/s/channel, "
        "https://t.me/channel/123, or https://t.me/c/123/456"
    )


def telethon_credentials_ok() -> bool:
    return bool(os.environ.get("TELEGRAM_API_ID") and os.environ.get("TELEGRAM_API_HASH"))


def _parse_post_path(post_url: str) -> tuple[object, int]:
    """Return (entity username str | PeerChannel, message_id)."""
    from telethon.tl.types import PeerChannel

    path = urlparse(post_url.strip()).path.strip("/").split("/")
    if len(path) >= 3 and path[0].lower() == "c" and path[1].isdigit() and path[2].isdigit():
        return PeerChannel(int(path[1])), int(path[2])
    if len(path) == 2 and path[1].isdigit():
        return path[0], int(path[1])
    raise ValueError(f"Not a single-post URL for Telethon: {post_url}")


async def _telethon_download_post(
    post_url: str, output_dir: Path, stem: str, log: logging.Logger
) -> list[str]:
    try:
        from telethon import TelegramClient
        from telethon.errors import RPCError
    except ImportError:
        log.error("Install telethon: pip install telethon")
        return []

    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]
    default_session = Path(__file__).resolve().parent / "tg_downloader"
    session = os.environ.get("TELEGRAM_SESSION", str(default_session))

    entity, msg_id = _parse_post_path(post_url)
    client = TelegramClient(session, api_id, api_hash)
    saved: list[str] = []
    last_log = [0]

    def progress(received: int, total: int) -> None:
        if not total:
            return
        step = max(total // 20, 5 * 1024 * 1024)
        if received - last_log[0] >= step or received >= total:
            last_log[0] = received
            log.info(
                "Telethon: %s / %s MB",
                round(received / (1024 * 1024), 1),
                round(total / (1024 * 1024), 1),
            )

    async with client:
        await client.start()
        if not await client.is_user_authorized():
            log.error("Telethon session not authorized. Run once interactively to log in.")
            return []

        try:
            msgs = await client.get_messages(entity, ids=(msg_id,))
        except RPCError as e:
            log.error("Telethon: %s", e)
            return []

        msg = msgs[0] if msgs else None
        if msg is None:
            log.error("Telethon: no message %s (check access / id)", msg_id)
            return []

        async def media_chain(m):
            if m.media:
                return [m]
            if not m.grouped_id:
                return []
            group: list = []
            async for m2 in client.iter_messages(
                entity, min_id=max(1, m.id - 30), max_id=m.id + 30
            ):
                if m2.grouped_id == m.grouped_id and m2.media:
                    group.append(m2)
            return sorted(group, key=lambda x: x.id)

        chain = await media_chain(msg)
        if not chain:
            log.warning("Telethon: message has no downloadable media")
            return []

        for i, m in enumerate(chain):
            base = stem if len(chain) == 1 else f"{stem}_{i + 1}"
            dest = output_dir / base
            try:
                path = await client.download_media(
                    m, file=str(dest), progress_callback=progress
                )
            except RPCError as e:
                log.error("Telethon download: %s", e)
                continue
            if path:
                saved.append(str(path))
                log.info("Saved: %s", path)

    return saved


def telethon_download_post(post_url: str, output_dir: Path, stem: str, log: logging.Logger) -> list[str]:
    if not telethon_credentials_ok():
        return []
    try:
        return asyncio.run(_telethon_download_post(post_url, output_dir, stem, log))
    except OSError as e:
        log.error("Telethon: %s", e)
        return []


def ytdlp_download(
    url: str,
    outtmpl: str,
    log: logging.Logger,
    noplaylist: bool,
    ignoreerrors: bool = False,
) -> list[str]:
    final_path: list[str] = []

    def on_progress(d: dict) -> None:
        st = d.get("status")
        if st == "finished":
            fn = d.get("filename")
            if fn:
                final_path.append(fn)
            return
        if st != "downloading":
            return
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        if total:
            log.debug("progress: %.1f%% (%s / %s bytes)", 100 * done / total, done, total)

    ydl_opts: dict = {
        "outtmpl": outtmpl,
        "format": "best",
        "noplaylist": noplaylist,
        "quiet": True,
        "no_warnings": False,
        "logger": log,
        "ignoreerrors": ignoreerrors,
        "progress_hooks": [on_progress],
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(url, download=True)
    except DownloadError:
        return []
    return final_path


def main() -> int:
    p = argparse.ArgumentParser(
        description="Download Telegram video(s): one post or every post in a public channel."
    )
    p.add_argument("url", help="t.me channel or post URL")
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("output"),
        help="Output folder (default: ./output)",
    )
    p.add_argument(
        "--telegram-api",
        action="store_true",
        help="Use Telethon only (needs TELEGRAM_API_ID, TELEGRAM_API_HASH; skips web embed).",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG logs")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("tg-vdl")

    try:
        mode, meta = classify_url(args.url)
    except ValueError as e:
        log.error("%s", e)
        return 1

    args.output.mkdir(parents=True, exist_ok=True)
    log.info("Output: %s", args.output.resolve())

    if mode == "single":
        post_url = meta["post_url"]
        stem = meta["stem"]
        outtmpl = str(args.output / f"{stem}.%(ext)s")
        log.info("URL: %s", post_url)

        if args.telegram_api:
            if not telethon_credentials_ok():
                log.error("Set TELEGRAM_API_ID and TELEGRAM_API_HASH (see README).")
                return 1
            paths = telethon_download_post(post_url, args.output, stem, log)
            if not paths:
                return 1
            return 0

        paths = ytdlp_download(post_url, outtmpl, log, noplaylist=True)
        if not paths:
            if telethon_credentials_ok():
                log.warning(
                    "Web embed had no video URL (common for large files). "
                    "Retrying via Telegram API (Telethon)…"
                )
                paths = telethon_download_post(post_url, args.output, stem, log)
            else:
                log.error(
                    "Download failed. Large videos often need the real Telegram API. "
                    "Set TELEGRAM_API_ID, TELEGRAM_API_HASH, run once to log in, then retry "
                    "(see README)."
                )
        if not paths:
            return 1
        log.info("Done: %s", paths[-1])
        return 0

    # channel — all videos
    embed_path = meta["embed_path"]
    stem_prefix = meta["stem_prefix"]
    log.info("Channel mode: %s", args.url)
    try:
        post_ids = list_channel_post_ids(embed_path, log)
    except (HTTPError, URLError):
        return 1
    if not post_ids:
        log.error("No posts found; check the channel is public.")
        return 1

    ok, skipped = 0, 0
    for pid in post_ids:
        post_url = f"https://t.me/{embed_path}/{pid}"
        stem = f"{stem_prefix}_{pid}"
        outtmpl = str(args.output / f"{stem}_%(id)s.%(ext)s")
        log.info("Post %s", post_url)

        if args.telegram_api:
            if not telethon_credentials_ok():
                log.error("Set TELEGRAM_API_ID and TELEGRAM_API_HASH (see README).")
                return 1
            paths = telethon_download_post(post_url, args.output, stem, log)
        else:
            paths = ytdlp_download(post_url, outtmpl, log, noplaylist=False, ignoreerrors=True)
            if not paths and telethon_credentials_ok():
                log.info("Embed failed for %s; trying Telethon…", post_url)
                paths = telethon_download_post(post_url, args.output, stem, log)

        if paths:
            ok += 1
            for fp in paths:
                log.info("Saved: %s", fp)
        else:
            skipped += 1
            log.info("Skip (no video / no access): %s", post_url)

    log.info("Finished: %s post(s) with video, %s skipped", ok, skipped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
