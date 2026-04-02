#!/usr/bin/env python3
"""Upload local videos to S3 (or S3-compatible storage) in a stable order."""

from __future__ import annotations

import argparse
import logging
import mimetypes
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from minio import Minio
from minio.error import InvalidResponseError, S3Error

# Match minio.helpers — used so put_object ends with part_count==1 (one _put_object, no
# CreateMultipartUpload). Multipart initiation often hits gateway timeouts on some CDNs.
_MIN_PART = 5 * 1024 * 1024
_MAX_SINGLE_PUT = 5 * 1024 * 1024 * 1024

VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi", ".mpeg", ".mpg"})


def natural_key(name: str) -> tuple:
    """Sort so that 2 < 10 (split on digit runs)."""
    return tuple(int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name))


def list_videos(folder: Path, recursive: bool, log: logging.Logger) -> list[Path]:
    if recursive:
        paths = [p for p in folder.rglob("*") if p.is_file()]
    else:
        paths = [p for p in folder.iterdir() if p.is_file()]
    vids = [p for p in paths if p.suffix.lower() in VIDEO_SUFFIXES]
    if not vids:
        log.warning("No video files found under %s", folder)
    return vids


def sort_videos(paths: list[Path], mode: str, base: Path | None) -> list[Path]:
    if mode == "mtime":
        return sorted(paths, key=lambda p: (p.stat().st_mtime, str(p).lower()))
    if base is not None:
        return sorted(
            paths,
            key=lambda p: natural_key(str(p.relative_to(base)).replace("\\", "/")),
        )
    return sorted(paths, key=lambda p: natural_key(p.name))


def normalize_prefix(prefix: str) -> str:
    p = prefix.strip("/")
    return f"{p}/" if p else ""


def guess_content_type(path: Path) -> str:
    ct, _ = mimetypes.guess_type(str(path))
    return ct or "application/octet-stream"


def fput_kwargs_for_file(path: Path) -> dict:
    """Prefer one PutObject; use default multipart only when object exceeds S3 single-PUT limit."""
    size = path.stat().st_size
    if size > _MAX_SINGLE_PUT:
        return {"part_size": 0, "num_parallel_uploads": 1}
    if size == 0:
        return {"part_size": 0, "num_parallel_uploads": 1}
    return {"part_size": max(size, _MIN_PART), "num_parallel_uploads": 1}


def _is_transient_upload_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    if any(x in text for x in ("504", "503", "502", "timeout", "temporarily unavailable", "connection reset")):
        return True
    if isinstance(exc, S3Error):
        code = (getattr(exc, "code", None) or "").lower()
        if code in ("slowdown", "timeout", "serviceunavailable", "internalerror"):
            return True
    return False


def fput_with_retries(
    client: Minio,
    bucket: str,
    object_key: str,
    file_path: str,
    *,
    content_type: str,
    fput_kwargs: dict,
    retries: int,
    base_delay: float,
    log: logging.Logger,
) -> None:
    last: BaseException | None = None
    for attempt in range(1, retries + 1):
        try:
            client.fput_object(
                bucket,
                object_key,
                file_path,
                content_type=content_type,
                **fput_kwargs,
            )
            return
        except (S3Error, InvalidResponseError) as e:
            last = e
            if attempt >= retries or not _is_transient_upload_error(e):
                raise
            delay = min(120.0, base_delay * (2 ** (attempt - 1)))
            log.warning(
                "Upload attempt %s/%s failed (%s); retry in %.0fs",
                attempt,
                retries,
                e,
                delay,
            )
            time.sleep(delay)
    if last:
        raise last


def make_minio_client(endpoint_url: str | None, region: str | None) -> Minio:
    """
    Uses the MinIO Python SDK (not boto3) so uploads are plain Content-Length / multipart
    parts — no aws-chunked streaming, which many S3-compatible APIs reject.
    """
    access_key = os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not access_key or not secret_key:
        raise ValueError("Set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY")
    session_token = os.environ.get("AWS_SESSION_TOKEN") or None
    region = region or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"

    if endpoint_url:
        u = urlparse(endpoint_url)
        if not u.hostname:
            raise ValueError("Invalid --endpoint-url")
        host = u.hostname
        ep = f"{host}:{u.port}" if u.port else host
        secure = u.scheme == "https"
    else:
        ep = f"s3.{region}.amazonaws.com"
        secure = True

    return Minio(
        ep,
        access_key=access_key,
        secret_key=secret_key,
        session_token=session_token,
        secure=secure,
        region=region,
    )


def main() -> int:
    p = argparse.ArgumentParser(description="Upload videos from a folder to S3 in sorted order.")
    p.add_argument("folder", type=Path, help="Directory containing video files")
    p.add_argument("bucket", help="S3 bucket name")
    p.add_argument(
        "--prefix",
        default="",
        help="Key prefix inside the bucket (e.g. telegram/channel1/)",
    )
    p.add_argument(
        "--sort",
        choices=("name", "mtime"),
        default="name",
        help="Order: natural sort by filename (default) or file modification time",
    )
    p.add_argument(
        "--numbered-keys",
        action="store_true",
        help="Prefix S3 keys with 00001_, 00002_, … so listings stay in sequence",
    )
    p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Include videos in subfolders",
    )
    p.add_argument(
        "--preserve-path",
        action="store_true",
        help="Use path relative to folder as the object key (avoids name clashes with -r)",
    )
    p.add_argument(
        "--endpoint-url",
        default=None,
        help="Custom endpoint (MinIO, R2, etc.); omit for AWS S3",
    )
    p.add_argument(
        "--region",
        default=None,
        help="Region (signing); default from AWS_DEFAULT_REGION or us-east-1",
    )
    p.add_argument("--dry-run", action="store_true", help="Print keys only, do not upload")
    p.add_argument(
        "--retries",
        type=int,
        default=5,
        help="Retries for transient 5xx / gateway errors (default: 5)",
    )
    p.add_argument(
        "--retry-delay",
        type=float,
        default=4.0,
        help="Base delay in seconds before first retry; doubles each attempt (default: 4)",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG logging")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("s3-upload")

    folder = args.folder.resolve()
    if not folder.is_dir():
        log.error("Not a directory: %s", folder)
        return 1

    videos = list_videos(folder, args.recursive, log)
    videos = sort_videos(videos, args.sort, folder if args.recursive else None)
    if not videos:
        return 1

    prefix = normalize_prefix(args.prefix)
    log.info("Uploading %s file(s) to s3://%s/%s", len(videos), args.bucket, prefix or "(root)")

    if args.dry_run:
        for i, path in enumerate(videos, start=1):
            rel_key = path.relative_to(folder).as_posix() if args.preserve_path else path.name
            if args.numbered_keys:
                rel_key = f"{i:05d}_{rel_key}"
            log.info("[dry-run] %s", f"{prefix}{rel_key}")
        return 0

    try:
        client = make_minio_client(args.endpoint_url, args.region)
    except ValueError as e:
        log.error("%s", e)
        return 1

    width = max(5, len(str(len(videos))))
    for i, path in enumerate(videos, start=1):
        rel_key = path.relative_to(folder).as_posix() if args.preserve_path else path.name
        if args.numbered_keys:
            rel_key = f"{i:0{width}d}_{rel_key}"
        key = f"{prefix}{rel_key}"
        ct = guess_content_type(path)
        log.info("[%*d/%d] %s → s3://%s/%s", width, i, len(videos), rel_key, args.bucket, key)
        fk = fput_kwargs_for_file(path)
        sz = path.stat().st_size
        if 0 < sz <= _MAX_SINGLE_PUT:
            log.debug("Single PUT (part_size=%s)", fk.get("part_size"))
        try:
            fput_with_retries(
                client,
                args.bucket,
                key,
                str(path.resolve()),
                content_type=ct,
                fput_kwargs=fk,
                retries=max(1, args.retries),
                base_delay=args.retry_delay,
                log=log,
            )
        except (S3Error, InvalidResponseError) as e:
            log.error("Failed %s: %s", key, e)
            return 1

    log.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
