"""Snippets go once the whole song is indexed and the tracker no longer lists them."""

from __future__ import annotations

import pytest

from tests.sync_helpers import link, run_sync, unreleased
from yeat_fp.db import FingerprintDB

SONGS = [unreleased(f"U{i}", link(100 + i)) for i in range(20)]
CLIPS = (500, 501, 502)
WHOLE = 600


def _key(n):
    return f"pillows:{n:032x}"


def _keys(path):
    """Indexed source keys, leaving out the filler songs."""
    with FingerprintDB(path) as d:
        rows = d.conn.execute("SELECT source_key FROM tracks WHERE status = 'indexed'").fetchall()
    return {r[0] for r in rows} - {_key(100 + i) for i in range(20)}


def _row(name, *links, avail):
    return unreleased(name, "\n".join(link(n) for n in links), avail=avail)


ALL_CLIPS = {_key(n) for n in CLIPS}


@pytest.fixture(params=["Snippet", "Partial"])
def db(tmp_path, request):
    path = tmp_path / "t.db"
    run_sync(path, [*SONGS, _row("HO TEL [V2]", *CLIPS, avail=request.param)], [])
    assert _keys(path) == ALL_CLIPS
    return path


@pytest.mark.parametrize("avail", ["Full", "OG File"])
def test_whole_song_replaces_its_clips_in_one_refresh(db, avail):
    whole = _row("HO TEL [V2]", WHOLE, avail=avail)
    summary, _ = run_sync(db, [unreleased("Above", link(900)), *SONGS, whole], [], count_missing=False)
    assert _keys(db) == {_key(WHOLE), _key(900)}
    assert summary.pruned_stale == 3


def test_clips_stay_until_the_whole_song_downloads(db):
    rows = [*SONGS, _row("HO TEL [V2]", WHOLE, avail="Full")]
    for _ in range(3):
        assert run_sync(db, rows, [], dead_keys={_key(WHOLE)})[0].pruned_stale == 0
        assert _keys(db) == ALL_CLIPS
    run_sync(db, rows, [], retry_failed=True)
    assert _keys(db) == {_key(WHOLE)}


@pytest.mark.parametrize(
    "rows",
    [
        [_row("HO TEL [V2]", *CLIPS, WHOLE, avail="Full")],
        [_row("HO TEL [V2]", *CLIPS, avail="Snippet"), _row("HO TEL [V1]", WHOLE, avail="Full")],
    ],
    ids=["still listed", "other version"],
)
def test_listed_clips_are_kept(db, rows):
    for _ in range(3):
        assert run_sync(db, [*SONGS, *rows], [])[0].pruned_stale == 0
    assert _keys(db) == ALL_CLIPS | {_key(WHOLE)}


@pytest.mark.parametrize(
    "row",
    [
        _row("HO TEL [V2]", WHOLE, avail="Snippet"),
        _row("HO TEL [V2]", WHOLE, avail="Tagged"),
        _row("HO TEL [V1]", WHOLE, avail="Full"),
        ["2093", *_row("HO TEL [V2]", WHOLE, avail="Full")[1:]],
    ],
    ids=["new snippet", "tagged", "other version", "other era"],
)
def test_without_the_whole_song_dropped_clips_wait_for_two_syncs(db, row):
    run_sync(db, [*SONGS, row], [], count_missing=False)
    run_sync(db, [*SONGS, row], [])
    assert _keys(db) == ALL_CLIPS | {_key(WHOLE)}
    assert run_sync(db, [*SONGS, row], [])[0].pruned_stale == 3
    assert _keys(db) == {_key(WHOLE)}
