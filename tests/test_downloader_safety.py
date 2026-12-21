"""Blocked redirects stay blocked, and interrupted downloads leave no temp files."""

from __future__ import annotations

import asyncio
import subprocess

import httpx
import pytest

import yeat_fp.downloader as dl


def test_blocked_redirect_is_not_retried_with_ytdlp(monkeypatch):
    calls = []

    async def blocked(*_a, **_k):
        raise dl.BlockedURLError("Blocked non-public URL host: localhost")

    monkeypatch.setattr(dl, "validate_public_http_url", lambda url: None)
    monkeypatch.setattr(dl, "_stream_to_file", blocked)
    monkeypatch.setattr(dl.shutil, "which", lambda name: name)
    monkeypatch.setattr(dl, "_download_with_ytdlp", lambda *a, **k: calls.append(a))
    with pytest.raises(dl.BlockedURLError):
        asyncio.run(dl.download_url_to_pcm("https://example.com/a.mp3"))
    assert calls == []


def test_private_hosts_raise_blocked_url_error():
    for url in ("http://localhost/x", "http://127.0.0.1/x", "http://192.168.0.1/x"):
        with pytest.raises(dl.BlockedURLError):
            dl.validate_public_http_url(url)


def test_cancelled_download_removes_its_partial_file(tmp_path, monkeypatch):
    monkeypatch.setattr(dl.tempfile, "tempdir", str(tmp_path))

    async def go():
        started = asyncio.Event()

        async def body():
            yield b"ID3" + b"\0" * 70000
            started.set()
            await asyncio.sleep(30)

        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=body())
        )
        async with httpx.AsyncClient(transport=transport) as client:
            task = asyncio.create_task(dl._stream_to_file(client, "https://x.test/a.mp3", None))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(go())
    assert list(tmp_path.iterdir()) == []


def test_ytdlp_timeout_removes_its_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(dl.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(dl.shutil, "which", lambda name: name)

    def timeout(cmd, **_k):
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(dl.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        dl._download_ytdlp_to_file("https://soundcloud.com/x/y", None)
    assert list(tmp_path.iterdir()) == []
