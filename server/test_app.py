"""Offline tests: yt-dlp is monkeypatched, so nothing hits the network."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as backend

client = TestClient(backend.app)

PUBLIC_URL = "https://www.youtube.com/shorts/abc123"


@pytest.fixture
def captured_urls(monkeypatch):
    """Replace the real downloader with a tiny local fake audio file."""
    seen: list[str] = []

    def fake_download(url: str, workdir: Path):
        seen.append(url)
        target = Path(workdir) / "audio.m4a"
        target.write_bytes(b"FAKEAUDIO")
        return target, {"title": "Café 🎵 Test", "duration": 12.5}, "m4a"

    monkeypatch.setattr(backend, "_download_audio", fake_download)
    return seen


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "1.0.0"}


def test_invalid_link():
    response = client.post("/extract", json={"url": "not a link"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_link"


def test_missing_body_field_is_invalid_link():
    response = client.post("/extract", json={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_link"


def test_unsupported_host():
    response = client.post("/extract", json={"url": "https://example.com/video/1"})
    assert response.status_code == 400
    body = response.json()["error"]
    assert body["code"] == "unsupported_host"
    assert "example.com" in body["message"]


def test_token_rejection(monkeypatch, captured_urls):
    monkeypatch.setattr(backend, "AUDIO_LINK_TOKEN", "s3cr3t")

    rejected = client.post("/extract", json={"url": PUBLIC_URL, "token": "wrong"})
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "invalid_token"
    assert captured_urls == []

    accepted = client.post("/extract", json={"url": PUBLIC_URL, "token": "s3cr3t"})
    assert accepted.status_code == 200


def test_token_not_required_when_unset(monkeypatch, captured_urls):
    monkeypatch.setattr(backend, "AUDIO_LINK_TOKEN", "")
    response = client.post("/extract", json={"url": PUBLIC_URL})
    assert response.status_code == 200


def test_shared_text_is_normalized(captured_urls):
    caption = "Watch this  https://www.youtube.com/shorts/abc123?igshid=track&t=9  #shorts"
    response = client.post("/extract", json={"url": caption})
    assert response.status_code == 200
    assert captured_urls == ["https://www.youtube.com/shorts/abc123?t=9"]


def test_success_headers_and_content_length(captured_urls):
    response = client.post("/extract", json={"url": PUBLIC_URL})
    assert response.status_code == 200
    assert response.content == b"FAKEAUDIO"
    assert response.headers["content-type"].startswith("audio/mp4")
    assert response.headers["content-length"] == str(len(b"FAKEAUDIO"))
    assert response.headers["x-title"] == "Caf Test"  # non-ASCII stripped
    assert response.headers["x-duration-seconds"] == "12.5"
    assert response.headers["x-audio-format"] == "m4a"
    assert response.headers["x-source-host"] == "www.youtube.com"


def test_timeout_maps_to_504(monkeypatch):
    def boom(_url, _workdir):
        raise TimeoutError("timed out")

    monkeypatch.setattr(backend, "_download_audio", boom)
    response = client.post("/extract", json={"url": PUBLIC_URL})
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "network_timeout"


def test_login_required_maps_to_403(monkeypatch):
    def boom(_url, _workdir):
        raise RuntimeError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(backend, "_download_audio", boom)
    response = client.post("/extract", json={"url": PUBLIC_URL})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "private_or_login_required"


def test_generic_failure_maps_to_422(monkeypatch):
    def boom(_url, _workdir):
        raise RuntimeError("unexpected extractor hiccup")

    monkeypatch.setattr(backend, "_download_audio", boom)
    response = client.post("/extract", json={"url": PUBLIC_URL})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "extraction_failed"


def test_cookie_header_is_written_for_yt_dlp(tmp_path, monkeypatch):
    monkeypatch.setattr(
        backend, "INSTAGRAM_COOKIES", "sessionid=abc123; csrftoken=xyz; broken"
    )
    cookie_file = backend._cookie_file(tmp_path)
    assert cookie_file is not None
    text = Path(cookie_file).read_text(encoding="utf-8")
    assert text.startswith("# Netscape HTTP Cookie File\n")
    assert ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tabc123" in text
    assert ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tcsrftoken\txyz" in text
    assert "broken" not in text


def test_no_cookie_file_when_unset(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "INSTAGRAM_COOKIES", "")
    assert backend._cookie_file(tmp_path) is None
