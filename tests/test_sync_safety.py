"""Sync must not delete or hide songs the tracker still lists."""

from __future__ import annotations

import pytest

from tests.sync_helpers import link, released, released_entry, run_sync, tracks, unreleased
from yeat_fp.db import FingerprintDB
from yeat_fp.sheet import parse_all_released_yeat_rows

OG_NOTE = 'OG file for track 3 on ADL, "Bravo."'
SPOTIFY = "https://open.spotify.com/track/1"


def _fillers(n=5):
    return [unreleased(f"U{i}", link(100 + i)) for i in range(n)]


@pytest.mark.parametrize("tab,avail", [("unreleased", "OG File"), ("all", "Partial")])
def test_export_is_kept_until_released_song_has_audio(tmp_path, tab, avail):
    db = tmp_path / "t.db"
    run_sync(db, [*_fillers(), unreleased("Bravo", link(2), avail)], [], tab=tab)
    retyped = unreleased("Bravo", link(2), avail, typ="OG File", notes=OG_NOTE)
    summary, _ = run_sync(db, [*_fillers(), retyped], [released("Bravo", SPOTIFY)], tab=tab)
    assert summary.pruned_stale == 0
    assert "Bravo" in tracks(db)


def test_partial_export_is_pruned_once_released_song_has_audio(tmp_path):
    db = tmp_path / "t.db"
    run_sync(db, [*_fillers(), unreleased("Bravo", link(2), "Partial")], [])
    retyped = unreleased("Bravo", link(2), "Partial", typ="OG File", notes=OG_NOTE)
    run_sync(db, [*_fillers(), retyped], [released("Bravo", link(3))])
    assert tracks(db)["Bravo"]["sheet_tab"] == "Released"
    with FingerprintDB(db) as d:
        assert d.conn.execute("SELECT COUNT(*) FROM tracks WHERE name = 'Bravo'").fetchone()[0] == 1


def test_promote_keeps_partial_export_without_released_audio(tmp_path):
    from tests.sync_helpers import RELEASED_HEADER, _csv

    db = tmp_path / "t.db"
    run_sync(db, [unreleased("Bravo", link(2), "Partial")], [])
    with FingerprintDB(db) as d:
        d.conn.execute("UPDATE tracks SET track_type = 'OG File', notes = ?", (OG_NOTE,))
        d.conn.commit()
        rows = parse_all_released_yeat_rows(_csv(RELEASED_HEADER, [released("Bravo", SPOTIFY)]))
        assert d.promote_released_og_files(rows)["pruned_duplicates"] == 0
    assert "Bravo" in tracks(db)
