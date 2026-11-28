"""Lightweight public-video audio extraction API.

FastAPI + yt-dlp + ffmpeg. No login credentials or cookies are supplied by
clients; an optional server-side Instagram cookies.txt may be configured.

Contract (see server/README.md and BACKEND_DEPLOY.md):
  GET  /health  -> {"status": "ok", "version": "1.0.0"}
  POST /extract -> audio bytes on success, JSON error envelope on failure.
"""

from __future__ import annotations

import hmac
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yt_dlp
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

logger = logging.getLogger("audio_link_backend")

APP_VERSION = "1.0.0"

# Exact hosts only. Anything else is rejected before yt-dlp is called.
ALLOWED_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "music.youtube.com",
        "instagram.com",
        "www.instagram.com",
        "tiktok.com",
        "www.tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "facebook.com",
        "www.facebook.com",
        "fb.watch",
        "m.facebook.com",
    }
)

# Query parameters that are pure tracking noise and can be dropped safely.
TRACKING_QUERY_KEYS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "igshid",
        "igsh",
        "mibextid",
        "mc_cid",
        "mc_eid",
        "_r",
        "si",
    }
)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TRAILING_JUNK_RE = re.compile(r"[.,;!?)\]}'\"]+$")
PRIVATE_RE = re.compile(
    r"\b(private (?:video|account|content|post|reel)|video is private"
    r"|account is private|login required|sign in to (?:view|continue|watch)"
    r"|log in to (?:view|continue|watch)|age[- ]?(?:gate|restricted)"
    r"|members?[- ]?only)\b",
    re.IGNORECASE,
)
# Instagram redirects anonymous requests to a login page when its rate limit is
# hit. That text must not be mistaken for a genuine private/login-gated video.
RATE_LIMIT_RE = re.compile(
    r"\b(exceeded the rate[- ]limit|rate[- ]limit for accessing posts anonymously"
    r"|too many requests|http error 429)\b",
    re.IGNORECASE,
)
TIMEOUT_RE = re.compile(
    r"\b(timed?[ -]?out|timeout|connection reset|urlopen error)\b", re.IGNORECASE
)

# Optional app token. Empty means "allow everyone" (default).
AUDIO_LINK_TOKEN = os.getenv("AUDIO_LINK_TOKEN", "").strip()

# Optional Instagram cookie data, used only when configured. Accepts either a
# raw `Cookie` request-header value or a full Netscape cookies.txt file.
# Instagram rate-limits anonymous requests; a logged-in session avoids that.
# Never commit this value — it is read from the environment at container start.
INSTAGRAM_COOKIES = os.getenv("INSTAGRAM_COOKIES", "").strip()


def _env_bool(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


# Simple per-IP limiter. 0 disables it; local/loopback clients are always exempt
# so `uvicorn --reload` and tests never get throttled.
RATE_LIMIT_PER_MINUTE = _env_int("RATE_LIMIT_PER_MINUTE", 10)
SOCKET_TIMEOUT = _env_int("YTDLP_SOCKET_TIMEOUT", 15)

_rate_lock = threading.Lock()
_rate_hits: dict[str, deque[float]] = defaultdict(deque)


class ApiError(Exception):
    """An error we intentionally map to the documented JSON envelope."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class ExtractRequest(BaseModel):
    url: str = Field(..., description="A public video URL or shared caption containing one.")
    token: str | None = Field(default=None, description="Optional app token.")


class _QuietLogger:
    """Forward yt-dlp noise to debug logs only."""

    def debug(self, msg: str) -> None:
        logger.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        logger.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        logger.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        logger.debug("yt-dlp error: %s", msg)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Optional one-shot self-update. Useful on a scheduled container restart;
    # harmless if the image is read-only or non-root (we only log a warning).
    if _env_bool("YTDLP_UPDATE_ON_START"):
        try:
            subprocess.run(
                [sys.executable, "-m", "yt_dlp", "-U"],
                timeout=60,
                check=False,
                capture_output=True,
            )
            logger.info("yt-dlp self-update check finished")
        except Exception as exc:  # pragma: no cover - environment dependent
            logger.warning("yt-dlp self-update skipped: %s", exc)
    yield


app = FastAPI(
    title="Audio Link Backend",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Error responses
# ---------------------------------------------------------------------------


@app.exception_handler(ApiError)
async def _handle_api_error(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "invalid_link",
                "message": "Request body must contain a 'url' string.",
            }
        },
    )


@app.exception_handler(Exception)
async def _handle_unexpected_error(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled backend error: %s", exc)
    return JSONResponse(
        status_code=502,
        content={
            "error": {
                "code": "backend_error",
                "message": "An unexpected server error occurred.",
            }
        },
    )


# ---------------------------------------------------------------------------
# URL parsing / validation
# ---------------------------------------------------------------------------


def _is_tracking_key(key: str) -> bool:
    key = key.lower()
    return key.startswith("utm_") or key in TRACKING_QUERY_KEYS


def _clean_url(raw: str) -> str:
    """Trim caption punctuation, drop the fragment and known tracking params."""
    url = TRAILING_JUNK_RE.sub("", raw.strip())
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ApiError(400, "invalid_link", "Only http:// and https:// links are accepted.")
    if "@" in parts.netloc:
        raise ApiError(
            400, "invalid_link", "Links with embedded credentials are not accepted."
        )

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, value in pairs if not _is_tracking_key(key)]
    # Avoid re-encoding an otherwise untouched (possibly exotic) query string.
    query = parts.query if len(kept) == len(pairs) else urlencode(kept, doseq=True)

    # Fragments are client-side only; yt-dlp never needs them.
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, query, ""))


def _normalize_url(text: str) -> str:
    """Accept a bare URL or a shared caption and return the first http(s) URL."""
    match = URL_RE.search((text or "").strip())
    if not match:
        raise ApiError(
            400,
            "invalid_link",
            "No http/https URL found. Send a public video link or a caption containing one.",
        )
    return _clean_url(match.group(0))


def _check_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host not in ALLOWED_HOSTS:
        raise ApiError(
            400,
            "unsupported_host",
            f"Host '{host or 'unknown'}' is not supported. Supported hosts: "
            + ", ".join(sorted(ALLOWED_HOSTS)),
        )
    return host


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def _check_token(token: str | None) -> None:
    if not AUDIO_LINK_TOKEN:  # feature disabled
        return
    if not token or not hmac.compare_digest(
        token.encode("utf-8"), AUDIO_LINK_TOKEN.encode("utf-8")
    ):
        raise ApiError(401, "invalid_token", "Invalid or missing app token.")


def _client_ip(request: Request) -> str:
    # Render/Fly terminate TLS at a proxy; honour the first forwarded address.
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> None:
    limit = RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return
    ip = _client_ip(request)
    if ip in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[ip]
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= limit:
            raise ApiError(
                429, "rate_limited", "Too many requests. Please try again in a minute."
            )
        hits.append(now)


# ---------------------------------------------------------------------------
# yt-dlp extraction
# ---------------------------------------------------------------------------


def _cookie_file(workdir: Path) -> str | None:
    """Write configured Instagram cookies into the per-request temp dir."""
    if not INSTAGRAM_COOKIES:
        return None

    path = workdir / "cookies.txt"
    if (
        INSTAGRAM_COOKIES.startswith("# Netscape HTTP Cookie File")
        or "\t" in INSTAGRAM_COOKIES
    ):
        text = INSTAGRAM_COOKIES
    else:
        lines = ["# Netscape HTTP Cookie File"]
        for item in INSTAGRAM_COOKIES.split(";"):
            name, separator, value = item.strip().partition("=")
            if not separator or not name:
                continue
            lines.append(
                "\t".join(
                    [
                        ".instagram.com",
                        "TRUE",
                        "/",
                        "TRUE",
                        "2147483647",
                        name.strip(),
                        value.strip(),
                    ]
                )
            )
        if len(lines) == 1:
            return None
        text = "\n".join(lines) + "\n"

    path.write_text(text, encoding="utf-8")
    return str(path)


def _ydl_options(workdir: Path, codec: str) -> dict[str, Any]:
    options: dict[str, Any] = {
        "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": str(workdir / "audio.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 1,
        "concurrent_fragment_downloads": 1,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": "192",
            }
        ],
        "logger": _QuietLogger(),
    }
    cookie_file = _cookie_file(workdir)
    if cookie_file:
        # yt-dlp only sends cookies whose domain matches the target host.
        options["cookiefile"] = cookie_file
    return options


def _clear_workdir(workdir: Path) -> None:
    for path in workdir.iterdir():
        if path.is_file():
            path.unlink(missing_ok=True)


def _find_audio(workdir: Path, preferred: str) -> tuple[Path, str] | None:
    """Return (path, actual codec). Only MP3 is accepted by the app."""
    for ext in (preferred,):
        candidate = workdir / f"audio.{ext}"
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate, ext
    return None


def _classify_error(exc: Exception) -> ApiError:
    pieces: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        pieces.append(str(current))
        current = current.__cause__ or current.__context__
    text = " ".join(pieces).lower()
    logger.warning("yt-dlp failure details: %s", text[:1000])

    if isinstance(exc, (socket.timeout, TimeoutError)) or TIMEOUT_RE.search(text):
        return ApiError(
            504, "network_timeout", "The source took too long to respond. Please try again."
        )
    if RATE_LIMIT_RE.search(text):
        return ApiError(
            429,
            "rate_limited",
            "The source is rate-limiting requests. Please try again later.",
        )
    if PRIVATE_RE.search(text):
        return ApiError(
            403,
            "private_or_login_required",
            "This video is private, age-restricted, or needs sign-in. "
            "Only public links are supported.",
        )

    detail = " ".join(str(exc).split())[:300] or "yt-dlp could not extract audio."
    return ApiError(422, "extraction_failed", f"Could not extract audio: {detail}")


def _download_audio(url: str, workdir: Path) -> tuple[Path, dict[str, Any], str]:
    """Download and convert audio to MP3 only (the app hides M4A files)."""
    last_error: Exception | None = None
    for codec in ("mp3",):
        _clear_workdir(workdir)
        try:
            with yt_dlp.YoutubeDL(_ydl_options(workdir, codec)) as ydl:
                info = ydl.extract_info(url, download=True) or {}
            found = _find_audio(workdir, codec)
            if found is None:
                raise RuntimeError(f"No {codec} audio file was produced")
            audio_path, actual_codec = found
            return audio_path, info, actual_codec
        except Exception as exc:  # yt-dlp has many exception types
            last_error = exc
            classified = _classify_error(exc)
            # These will not be fixed by switching codecs; fail fast.
            if classified.code in {
                "network_timeout",
                "private_or_login_required",
                "rate_limited",
            }:
                raise classified from exc

    raise _classify_error(last_error or RuntimeError("Extraction failed"))


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def _ascii_header(value: Any, fallback: str) -> str:
    """Make a single-line ASCII-safe HTTP header value."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    text = " ".join(text.split())
    ascii_text = text.encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_text.split())[:200].strip() or fallback


def _safe_filename(title: str, codec: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("._-")[:80] or "audio"
    return f"{stem}.{codec}"


def _duration_header(info: dict[str, Any]) -> str:
    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        return "0"
    if duration <= 0 or not math.isfinite(duration):
        return "0"
    return f"{duration:.2f}".rstrip("0").rstrip(".") or "0"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": APP_VERSION}


@app.post("/extract")
async def extract(payload: ExtractRequest, request: Request) -> FileResponse:
    _check_token(payload.token)
    _check_rate_limit(request)

    url = _normalize_url(payload.url)
    host = _check_host(url)

    # One isolated directory per request; removed after the response is sent.
    workdir = Path(tempfile.mkdtemp(prefix="audiolink-"))
    try:
        try:
            audio_path, info, codec = await run_in_threadpool(
                _download_audio, url, workdir
            )
        except ApiError:
            raise
        except Exception as exc:
            raise _classify_error(exc) from exc

        title = _ascii_header(info.get("title"), "audio")
        headers = {
            "X-Title": title,
            "X-Duration-Seconds": _duration_header(info),
            "X-Audio-Format": codec,
            "X-Source-Host": host,
        }
        media_type = "audio/mp4" if codec == "m4a" else "audio/mpeg"

        response = FileResponse(
            path=audio_path,
            media_type=media_type,
            filename=_safe_filename(title, codec),
            headers=headers,
            background=BackgroundTask(shutil.rmtree, workdir, ignore_errors=True),
        )
        # FileResponse normally sets this itself; set it explicitly for the contract.
        response.headers["Content-Length"] = str(audio_path.stat().st_size)
        return response
    except BaseException:
        # No response will be streamed on error paths, so clean up right away.
        shutil.rmtree(workdir, ignore_errors=True)
        raise
