"""Identify and Timeline only scan the first part of long audio, and must say so."""

from __future__ import annotations

import asyncio
import subprocess
import wave
from pathlib import Path

import httpx
import pytest

import yeat_fp.downloader as dl
from yeat_fp.api import YeatFingerprinter
from yeat_fp.server import create_app


def _wav(path, seconds):
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(bytes(int(seconds * 8000) * 2))
    return path


@pytest.fixture
def fp(tmp_path):
    with YeatFingerprinter(tmp_path / "t.db") as fingerprinter:
        yield fingerprinter


@pytest.mark.parametrize("how", ["identify_file", "identify_timeline_file", "identify_bytes", "identify_timeline_bytes"])
@pytest.mark.parametrize(
    "seconds,start,truncated,full",
    [(5, 0, True, 5.0), (5, 1, True, 5.0), (5, 3.5, False, None), (2, 0, False, None), (1, 0, False, None)],
)
def test_truncated_audio_reports_its_full_length(fp, tmp_path, how, seconds, start, truncated, full):
    path = _wav(tmp_path / "a.wav", seconds)
    source, extra = (path.read_bytes(), {"suffix": ".wav"}) if how.endswith("bytes") else (path, {})
    out = getattr(fp, how)(source, max_seconds=2.0, start_sec=start, **extra).to_dict()
    assert (out["truncated"], out["source_duration_sec"]) == (truncated, full)


def test_unknown_full_length_is_still_reported_as_truncated(fp, tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "_probe_duration_sec", lambda _path: None)
    out = fp.identify_file(_wav(tmp_path / "a.wav", 5), max_seconds=2.0).to_dict()
    assert (out["truncated"], out["source_duration_sec"]) == (True, None)


@pytest.mark.parametrize(
    "form,seconds,scanned", [({}, 225, ("query_duration_sec", 90.0)), ({"timeline": "true"}, 630, ("duration_sec", 600.0))]
)
def test_server_reports_its_scan_limits(tmp_path, form, seconds, scanned):
    clip = _wav(tmp_path / "a.wav", seconds)
    app = create_app(db_path=tmp_path / "t.db", enable_live_export_lookup=False)

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post("/identify", data=form, files={"file": ("a.wav", clip.read_bytes())})
            return res.json()

    out = asyncio.run(go())
    assert (out["truncated"], out["source_duration_sec"], out[scanned[0]]) == (True, seconds, scanned[1])


@pytest.mark.parametrize("start,full", [(0.0, 20.0), (10.0, None)])
def test_partial_ytdlp_download_is_not_taken_for_the_full_length(tmp_path, monkeypatch, start, full):
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if cmd[0] != "yt-dlp":
            return real_run(cmd, **kwargs)
        only_a_part = "--download-sections" in cmd
        _wav(Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "wav")), 7 if only_a_part else 20)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(dl.shutil, "which", lambda name: name)
    monkeypatch.setattr(dl, "validate_public_http_url", lambda _url: None)
    monkeypatch.setattr(dl.subprocess, "run", run)
    info = dl.SourceInfo()
    dl._download_with_ytdlp("https://youtu.be/x", 2.0, start_sec=start, source_info=info)
    assert (info.truncated, info.duration_sec) == (True, full)
