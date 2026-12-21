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
    for _ in range(2):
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


def test_new_song_on_a_removed_songs_row_is_indexed(tmp_path):
    db = tmp_path / "t.db"
    run_sync(db, [], [released("Alpha", link(1)), released("Bravo", link(2)), released("Charlie", link(3))])
    after = [released("Alpha", link(1)), released("Delta", "https://soundcloud.com/x/delta"), released("Charlie", link(3))]

    _, downloads = run_sync(db, [], after)
    assert len(downloads) == 1
    found = tracks(db)
    assert found["Delta"]["sheet_row"] == 3
    assert found["Bravo"]["sheet_row"] == 0  # kept one more sync, in case the read was bad

    run_sync(db, [], after)
    assert "Bravo" not in tracks(db)


def test_local_rip_of_a_removed_song_is_never_pruned(tmp_path):
    db = tmp_path / "t.db"
    with FingerprintDB(db) as d:
        d.upsert_indexed_track(released_entry("Bravo", "local:b", 3), "local_rip", 150.0, [(1, 1)])
    for _ in range(3):
        run_sync(db, [], [released("Alpha", link(1)), released("Delta", link(4))])
    assert {"Alpha", "Bravo", "Delta"} <= set(tracks(db))


def test_removed_v2_row_does_not_overwrite_v1(tmp_path):
    db = tmp_path / "t.db"
    rows = [released("Hi", link(9)), released("Song [V1]", link(1))]
    run_sync(db, [], rows)
    v2 = released_entry("Song [V2]", "local:v2", 4, typ="Updated Mix")
    with FingerprintDB(db) as d:
        d.upsert_indexed_track(v2, "local_rip", 150.0, [(1, 1)])
    run_sync(db, [], rows)
    found = tracks(db)
    assert found["Song [V1]"]["download_source"] == "pillows_get"
    assert found["Song [V2]"]["download_source"] == "local_rip"


def test_no_ytdlp_keeps_songs_already_indexed_from_social_links(tmp_path):
    db = tmp_path / "t.db"
    rows = [*_fillers(), unreleased("SC", "https://soundcloud.com/x/1")]
    run_sync(db, rows, [])
    summary, _ = run_sync(db, rows, [], include_ytdlp=False)
    assert summary.pruned_stale == 0


def test_available_length_case_typo_does_not_delete_the_song(tmp_path):
    db = tmp_path / "t.db"
    run_sync(db, _fillers(), [])
    rows = _fillers()
    rows[0] = unreleased("U0", link(100), avail="full")
    summary, _ = run_sync(db, rows, [])
    assert summary.pruned_stale == 0
    assert tracks(db)["U0"]["available_length"] == "Full"


def test_html_error_page_is_not_cached_as_empty_cell_notes(monkeypatch):
    import asyncio
    import zipfile

    import httpx

    import yeat_fp.sheet as sheet_mod

    real_client = httpx.AsyncClient
    page = httpx.MockTransport(lambda req: httpx.Response(200, content=b"<html>Sorry</html>"))
    monkeypatch.setattr(sheet_mod.httpx, "AsyncClient", lambda **kw: real_client(transport=page))
    monkeypatch.setattr(sheet_mod, "_CELL_NOTES_CACHE", {})
    with pytest.raises(zipfile.BadZipFile):
        asyncio.run(sheet_mod.fetch_unreleased_cell_notes(use_cache=False, retries=0))
    assert sheet_mod._CELL_NOTES_CACHE == {}


def test_songs_sharing_a_link_do_not_overwrite_each_other(tmp_path):
    db = tmp_path / "t.db"
    shared = "https://soundcloud.com/x/sets/song-ep"
    v1, v2 = released("Song [V1]", link(1) + "\n" + shared), released("Song [V2]", shared)
    with FingerprintDB(db) as d:
        rip = released_entry("Song [V2]", "local:v2", 3, urls=[shared])
        d.upsert_indexed_track(rip, "local_rip", 150.0, [(1, 1)])
    run_sync(db, [], [v1, v2])
    run_sync(db, [], [v1])
    assert tracks(db)["Song [V1]"]["download_source"] == "pillows_get"


def test_song_listed_twice_keeps_its_row_and_is_not_downloaded_again(tmp_path):
    db = tmp_path / "t.db"
    rows = [released("Alpha", link(1)), released("Bravo", link(7)), released("Bravo", link(7))]
    with FingerprintDB(db) as d:
        d.upsert_indexed_track(released_entry("Bravo", "local:b", 3), "local_rip", 150.0, [(1, 1)])
    run_sync(db, [], rows)
    run_sync(db, [], rows)
    summary, downloads = run_sync(db, [], rows)
    assert (downloads, summary.pruned_stale) == ([], 0)
    assert tracks(db)["Bravo"]["sheet_row"] in (3, 4)
