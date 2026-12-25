"""A local rip goes once its song's lossless final master is indexed, and never before."""

from __future__ import annotations

import pytest

from tests.sync_helpers import link, released, released_entry, run_sync, unreleased
from yeat_fp.db import FingerprintDB

YT = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
RELEASED = [released("Bravo", YT), *(released(f"R{i}", link(300 + i)) for i in range(20))]
FINAL_NOTE = 'OG Filename: bravo FINAL MST I\nSecond and final master for track 5 on ADL, "Bravo."'
FIRST_NOTE = 'First master for track 5 on ADL, "Bravo." Replaced by the final master.'
MASTER, FIRST = 500, 501


def _key(n):
    return f"pillows:{n:032x}"


def _master(n=MASTER, notes=FINAL_NOTE, avail="OG File", typ="Master", quality="Lossless"):
    row = unreleased("bravo [V2]", link(n), avail=avail, typ=typ, notes=notes)
    return [*row[:10], quality, row[11]]


def _bravo(path):
    with FingerprintDB(path) as d:
        rows = d.conn.execute(
            "SELECT source_key FROM tracks WHERE status = 'indexed' AND lower(name) LIKE 'bravo%'"
        ).fetchall()
    return {r[0] for r in rows}


def _add_rip(path, duration=150.0):
    with FingerprintDB(path) as d:
        rip = released_entry("Bravo", "local:b", 2, urls=[YT])
        d.upsert_indexed_track(rip, "local_rip", duration, [(1, 1)])


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    _add_rip(path)
    run_sync(path, [], RELEASED)
    assert _bravo(path) == {"local:b"}
    return path


@pytest.mark.parametrize("tab", ["all", "released"])
def test_final_master_replaces_the_rip_in_one_refresh(db, tab):
    summary, downloads = run_sync(db, [_master()], RELEASED, count_missing=False, tab=tab)
    assert downloads == [_key(MASTER)]
    assert _bravo(db) == {_key(MASTER)}
    assert summary.pruned_stale == 1
    assert [t["source_key"] for t in summary.pruned_stale_tracks] == ["local:b"]
    with FingerprintDB(db) as d:
        orphans = d.conn.execute(
            "SELECT COUNT(*) FROM fingerprints WHERE (track_t >> 16) NOT IN (SELECT id FROM tracks)"
        ).fetchone()[0]
    assert orphans == 0
    for _ in range(3):
        summary, downloads = run_sync(db, [_master()], RELEASED, tab=tab)
        assert (downloads, summary.pruned_stale) == ([], 0)
    assert _bravo(db) == {_key(MASTER)}


@pytest.mark.parametrize(
    "row",
    [
        _master(notes=FIRST_NOTE),
        _master(notes='Master file for track 5 on ADL, "Bravo."'),
        _master(quality="CD Quality"),
        _master(avail="Snippet"),
        _master(typ="OG File", notes='OG file for track 5 on ADL, "Bravo."'),
    ],
    ids=["first master", "not called final", "not lossless", "snippet", "og file"],
)
def test_other_exports_keep_the_rip(db, row):
    for _ in range(3):
        assert _key(MASTER) not in run_sync(db, [row], RELEASED)[1]
        assert _bravo(db) == {"local:b"}


def test_rip_stays_until_the_master_downloads(db):
    for _ in range(3):
        assert run_sync(db, [_master()], RELEASED, dead_keys={_key(MASTER)})[0].pruned_stale == 0
        assert _bravo(db) == {"local:b"}
    run_sync(db, [_master()], RELEASED, retry_failed=True)
    assert _bravo(db) == {_key(MASTER)}


def test_master_of_another_length_keeps_the_rip(tmp_path):
    path = tmp_path / "t.db"
    _add_rip(path, duration=200.0)
    summary, downloads = run_sync(path, [_master()], RELEASED)
    assert _key(MASTER) in downloads and summary.failed == 1
    assert _bravo(path) == {"local:b"}
    assert run_sync(path, [_master()], RELEASED)[1] == []  # not downloaded on every sync


def test_final_master_wins_over_the_first_one(db):
    rows = [_master(FIRST, FIRST_NOTE), _master()]
    assert run_sync(db, rows, RELEASED)[1] == [_key(MASTER)]
    assert _bravo(db) == {_key(MASTER)}


def test_first_master_leaking_later_does_not_replace_the_final_one(db):
    run_sync(db, [_master()], RELEASED)
    for _ in range(3):
        assert run_sync(db, [_master(FIRST, FIRST_NOTE), _master()], RELEASED)[1] == []
    assert _bravo(db) == {_key(MASTER)}
