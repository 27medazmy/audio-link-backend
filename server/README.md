# Audio Link Backend

A small FastAPI service that turns a public YouTube Shorts / Instagram Reels /
TikTok / Facebook Reels link into downloadable audio (m4a, or mp3 as fallback).

**Public links only.** The service never accepts cookies, login details, or any
user credentials, and cannot access private, age-restricted, or members-only
media. See `BACKEND_DEPLOY.md` at the workspace root for the legal notes.

## Local run

From `server/`:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```

`ffmpeg` must be installed on the machine (the Docker image installs it for you).
On Windows, install via `winget install Gyan.FFmpeg` or download from ffmpeg.org.

Health check:

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","version":"1.0.0"}
```

Extract audio:

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H "Content-Type: application/json" \
  -d '{"url":"https://www.youtube.com/shorts/VIDEO_ID"}' \
  -o audio.m4a
```

Shared captions work too — the first http/https URL in the text is used:

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H "Content-Type: application/json" \
  -d '{"url":"Look at this https://vm.tiktok.com/ABC123/ ?igshid=abc #reels"}' \
  -o audio.m4a
```

## API contract

`POST /extract` body: `{"url": "<string>", "token": "<optional>"}`

Success: raw audio bytes (`audio/mp4` for m4a, `audio/mpeg` for mp3) with
`Content-Length`, `X-Title`, `X-Duration-Seconds`, `X-Audio-Format`, and
`X-Source-Host` headers. Header values are single-line ASCII-safe.

Failure: `{"error": {"code": "...", "message": "..."}}`

| Status | Code | Meaning |
| --- | --- | --- |
| 400 | `invalid_link` | No URL found, bad scheme, or malformed link |
| 400 | `unsupported_host` | Host is not in the allowlist |
| 401 | `invalid_token` | `AUDIO_LINK_TOKEN` is set and the token is missing/wrong |
| 403 | `private_or_login_required` | Private, age-gated, sign-in or cookies required |
| 422 | `extraction_failed` | yt-dlp/ffmpeg could not extract audio |
| 429 | `rate_limited` | More than 10 requests/minute from one IP |
| 502 | `backend_error` | Unexpected server failure |
| 504 | `network_timeout` | Source site timed out |

## Environment variables

| Variable | Default | Notes |
| --- | --- | --- |
| `AUDIO_LINK_TOKEN` | empty | When non-empty, `/extract` requires a matching `token`. Empty allows all callers. |
| `PORT` | `8000` | Uvicorn listens on this port (used by the Dockerfile). |
| `YTDLP_UPDATE_ON_START` | unset | Set to `1`/`true` to run `yt-dlp -U` when the container starts. |
| `RATE_LIMIT_PER_MINUTE` | `10` | Per-IP limit; `0` disables. Loopback IPs are exempt for local development. |
| `YTDLP_SOCKET_TIMEOUT` | `15` | yt-dlp socket timeout in seconds. |

Changing env vars requires a restart (or a redeploy on Render/Fly.io).

## Tests

Fully offline — yt-dlp is monkeypatched, so no network calls are made:

```bash
python -m pytest -q test_app.py
```

## Maintenance note

Social sites change their markup frequently. Keep `yt-dlp` current by rebuilding
the image (or setting `YTDLP_UPDATE_ON_START=1` on a scheduled restart).
