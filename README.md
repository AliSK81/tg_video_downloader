# Telegram post video downloader

Small CLI that downloads video(s) from **public** Telegram URLs using [yt-dlp](https://github.com/yt-dlp/yt-dlp): a single post, or **every post in a channel** when you pass a channel link (no message number).

## Setup

```bash
py -m venv .venv
.\.venv\Scripts\activate
pip install -U pip
pip install -r requirements.txt
```

## Usage

```bash
# One post
python download.py "https://t.me/channel_name/2"
python download.py "https://t.me/channel_name/2" -o D:\Videos
python download.py "https://t.me/c/1234567890/2" -o ./output

# Whole channel (discovers posts via https://t.me/s/… and downloads each video)
python download.py "https://t.me/channel_name"
python download.py "https://t.me/s/channel_name"
python download.py "https://t.me/c/1234567890"

python download.py URL -v
```

- **`-o` / `--output`**: folder for files (created if missing). Default: `output`.
- **`-v` / `--verbose`**: DEBUG logging.
- **`--telegram-api`**: skip the web embed and download only via [Telethon](https://docs.telethon.dev/) (needs env vars below).

Naming: single post → `{channel}_{post_id}.{ext}` (or `c_{id}_{post_id}.{ext}`). Channel mode → `{channel}_{post_id}_{stream_id}.{ext}` (extra id when a post has several clips). Telethon may append the real extension to the stem you pass.

## Large videos (60MB+ and similar)

Telegram’s **embed page** often does not expose a direct video URL for big files, so [yt-dlp](https://github.com/yt-dlp/yt-dlp) logs `unable to extract video URL`. This tool then **falls back to Telethon** if you configure a normal user session (same limits as the Telegram app).

1. Create an app at [my.telegram.org](https://my.telegram.org) and copy **api_id** / **api_hash**.
2. Install deps: `pip install -r requirements.txt`.
3. Set environment variables (PowerShell example):

   ```powershell
   $env:TELEGRAM_API_ID="12345678"
   $env:TELEGRAM_API_HASH="your_api_hash_here"
   ```

   Optional: `TELEGRAM_SESSION` = path **without** the `.session` suffix (default: `tg_downloader` next to `download.py`).

4. Run the same command as before. The first run will ask for your phone / code and create `tg_downloader.session`. **Do not share or commit `*.session` files.**

5. Or force API-only (no embed attempt): `python download.py "https://t.me/channel/123" --telegram-api`

You must be able to **open that post in Telegram** with the account you log in (public channel is enough for most cases; private `t.me/c/...` links need membership).

## Upload videos to S3

[`upload_s3.py`](upload_s3.py) uploads every video in a folder **in order** (default: **natural sort by filename** so `…_2.mp4` comes before `…_10.mp4`). Use **`--sort mtime`** for chronological file time.

Uploads use the **[MinIO Python SDK](https://min.io/docs/minio/linux/developers/python/API.html)** ([`minio`](https://pypi.org/project/minio/)) instead of boto3 so requests use normal **Content-Length** / multipart parts — **not** AWS’s `aws-chunked` streaming (which many S3-compatible servers reject).

Set **`AWS_ACCESS_KEY_ID`** and **`AWS_SECRET_ACCESS_KEY`** (optional **`AWS_SESSION_TOKEN`**). Region: **`AWS_DEFAULT_REGION`** or **`--region`**. Omit **`--endpoint-url`** to target AWS at `s3.{region}.amazonaws.com`.

Files **≤ 5 GiB** are uploaded as a **single `PutObject`** (no `CreateMultipartUpload`), which avoids many **504 Gateway Timeout** errors on S3 gateways (e.g. Arvan) that time out on multipart initiation. Larger files still use multipart with **`num_parallel_uploads=1`**. Use **`--retries`** / **`--retry-delay`** if the gateway is flaky.

```bash
python upload_s3.py ./output my-bucket-name --prefix telegram/my_channel/
python upload_s3.py ./output my-bucket --prefix clips/ --numbered-keys
python upload_s3.py ./output my-bucket -r --preserve-path --prefix clips/
python upload_s3.py ./output my-bucket --sort mtime --dry-run
# MinIO / R2 / other S3-compatible API
python upload_s3.py ./output my-bucket --endpoint-url https://localhost:9000 --region us-east-1
```

- **`--numbered-keys`**: object keys become `00001_filename.mp4`, … so alphabetical listing matches upload order.
- **`--recursive`**: include subfolders.
- **`--preserve-path`**: object key = path under the folder (use with `-r` so same filename in different subfolders does not overwrite).

## Limits

- Without Telethon credentials, only posts that still work in the **web embed** can be downloaded.
- Channel listing uses the same public preview as [t.me/s/channel](https://t.me/s/telegram) (HTML + `?before=` paging). Text-only posts are skipped when there is no media.
- If yt-dlp breaks after an update, run: `pip install -U yt-dlp`.
