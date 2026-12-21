"""Regression test for `upgrade-previews`, which had no coverage."""

import asyncio

from yeat_fp.sync import upgrade_released_previews


def test_upgrade_released_previews_opens_its_own_db(tmp_path):
    summary = asyncio.run(
        upgrade_released_previews(
            db_path=tmp_path / "t.db", dry_run=True, show_progress=False
        )
    )
    assert summary.candidates == 0


def test_upgrade_replaces_preview_fingerprints(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import yeat_fp.sync as sync_mod
    from yeat_fp.db import FingerprintDB
    from tests.sync_helpers import released_entry

    db_path = tmp_path / "t.db"
    with FingerprintDB(db_path) as db:
        db.upsert_indexed_track(released_entry("Bravo", "ytdlp:a", 2), "ytdlp", 30.0, [(1, 1)])

    dl = SimpleNamespace(audio_path=tmp_path / "x.wav", cleanup=lambda: None)
    monkeypatch.setattr(
        sync_mod,
        "download_youtube_official_fallback",
        lambda *a, **k: (dl, {"url": "https://youtu.be/x", "title": "Bravo", "duration": 150}),
    )
    monkeypatch.setattr(sync_mod, "decode_audio_to_pcm", lambda *a, **k: (None, 150.0))
    monkeypatch.setattr(sync_mod, "fingerprint_pcm", lambda pcm: [(7, 1), (8, 2), (9, 3)])

    summary = asyncio.run(upgrade_released_previews(db_path=db_path, show_progress=False))

    assert summary.upgraded_previews == 1
    with FingerprintDB(db_path) as db:
        hashes = {r[0] for r in db.conn.execute("SELECT hash FROM fingerprints")}
        assert hashes == {7, 8, 9}
