"""A song is only pruned after two complete syncs in a row that don't find it."""

from __future__ import annotations

import asyncio
import logging

import pytest

from tests.sync_helpers import link, released, run_sync, tracks, unreleased
from yeat_fp.db import FingerprintDB

SONGS = [unreleased(f"U{i}", link(100 + i)) for i in range(20)]
NEW = unreleased("New", link(500))


def _cancelled():
    event = asyncio.Event()
    event.set()
    return event


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    run_sync(path, SONGS, [])
    return path


def _last_sync(path):
    with FingerprintDB(path) as d:
        return d.stats()["sync_meta"]["last_sync_at"]


def test_removed_song_is_pruned_by_the_second_sync(db):
    first, _ = run_sync(db, SONGS[1:], [])
    assert first.pruned_stale == 0 and "U0" in tracks(db)
    second, _ = run_sync(db, SONGS[1:], [])
    assert [t["name"] for t in second.pruned_stale_tracks] == ["U0"]
    assert second.pruned_stale == 1 and "U0" not in tracks(db)
    with FingerprintDB(db) as d:
        assert d.get_missing_once("Unreleased") == set()


def test_song_that_comes_back_starts_over(db):
    for rows in (SONGS[1:], SONGS, SONGS[1:]):
        run_sync(db, rows, [])
    assert "U0" in tracks(db)
    run_sync(db, SONGS[1:], [])
    assert "U0" not in tracks(db)


PARTIAL = [
    {"limit": 5},
    {"categories": frozenset({"Full"})},
    {"include_ytdlp": False},
    {"prune_stale": False},
    {"cancel_event": "cancelled"},
]


@pytest.mark.parametrize("kwargs", PARTIAL, ids=lambda kw: next(iter(kw)))
def test_partial_syncs_never_count(db, kwargs):
    def partial(rows):
        kw = {"cancel_event": _cancelled()} if "cancel_event" in kwargs else kwargs
        summary, _ = run_sync(db, [*rows, NEW], [], **kw)
        assert summary.cancelled == ("cancel_event" in kwargs)
        assert summary.pruned_stale == 0

    for _ in range(3):
        partial(SONGS[1:])
    run_sync(db, SONGS[1:], [])  # the first one that counts
    for _ in range(3):
        partial(SONGS[1:])
    assert "U0" in tracks(db)
    partial(SONGS)  # sees U0 again, so its count restarts
    run_sync(db, SONGS[1:], [])
    assert "U0" in tracks(db)
    run_sync(db, SONGS[1:], [])
    assert "U0" not in tracks(db)


def test_tabs_are_counted_separately(db):
    run_sync(db, SONGS[1:], [])
    run_sync(db, SONGS[1:], [released("Alpha", link(1))], tab="released")
    assert "U0" in tracks(db)
    run_sync(db, SONGS[1:], [], tab="unreleased")
    assert "U0" not in tracks(db)


def test_nothing_is_pruned_below_the_safety_floor(db, caplog):
    for rows in (SONGS[3:], SONGS[3:], [], []):  # 17 of 20 is under 90%
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="yeat_fp.sync"):
            assert run_sync(db, rows, [])[0].pruned_stale == 0
        assert "below the 90% safety floor" in caplog.text
        assert f"missing from the tracker: it only lists {len(rows)} entries for 20" in caplog.text
    assert len(tracks(db)) == 20

    caplog.clear()
    assert run_sync(db, SONGS[2:], [])[0].pruned_stale == 0  # exactly 90%: the first that counts
    assert run_sync(db, SONGS[2:], [])[0].pruned_stale == 2
    assert caplog.text == ""


def test_truncated_sheet_between_two_syncs_changes_nothing(db):
    run_sync(db, SONGS[1:], [])
    run_sync(db, SONGS[10:], [])
    assert len(tracks(db)) == 20
    run_sync(db, SONGS[1:], [])
    assert set(tracks(db)) == {f"U{i}" for i in range(1, 20)}


def test_cancelled_sync_does_not_count_as_the_last_sync(db):
    before = _last_sync(db)
    run_sync(db, [*SONGS, NEW], [], cancel_event=_cancelled())
    assert _last_sync(db) == before
    run_sync(db, [*SONGS, NEW], [])
    assert _last_sync(db) > before
