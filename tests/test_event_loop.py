"""Heavy matching must not run on the event loop, or the server and bot freeze."""

from __future__ import annotations

import asyncio
import threading

import numpy as np

import yeat_fp.api as api_mod


def test_url_matching_runs_off_the_event_loop(tmp_path, monkeypatch):
    async def fake_download(*_a, **_k):
        return np.zeros(11025, dtype=np.float32), 1.0

    monkeypatch.setattr(api_mod, "download_url_to_pcm", fake_download)
    seen = []
    fp = api_mod.YeatFingerprinter(tmp_path / "t.db")
    for name in ("_identify_pcm", "identify_timeline_pcm"):
        real = getattr(fp, name)

        def spy(*a, _real=real, **k):
            seen.append(threading.current_thread() is threading.main_thread())
            return _real(*a, **k)

        monkeypatch.setattr(fp, name, spy, raising=False)

    async def go():
        await fp.identify_url("https://example.com/a.mp3")
        await fp.identify_timeline_url("https://example.com/a.mp3")

    try:
        asyncio.run(go())
    finally:
        fp.close()
    assert seen == [False, False]
