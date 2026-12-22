"""A tagged file is removed once the song's OG File or Full file is indexed, and never before."""

from __future__ import annotations

import pytest

from tests.sync_helpers import link, run_sync, tracks, unreleased
from yeat_fp.db import FingerprintDB

SONGS = [unreleased(f"U{i}", link(100 + i)) for i in range(20)]
OLD, OG, OTHER = 500, 501, 502
TAGGED = unreleased("HO TEL [V1]", link(OLD), avail="Tagged")
SWAPPED = unreleased("HO TEL [V1]", link(OG), avail="OG File")
BOTH = unreleased("HO TEL [V1]", f"{link(OLD)}\n{link(OG)}", avail="OG File")
SWAPPED_FULL = [*SWAPPED[:9], "Full", *SWAPPED[10:]]
BOTH_FULL = [*BOTH[:9], "Full", *BOTH[10:]]


def _key(n):
    return f"pillows:{n:032x}"


def _keys(path):
    """Indexed source keys, leaving out the filler songs."""
    with FingerprintDB(path) as d:
        rows = d.conn.execute("SELECT source_key FROM tracks WHERE status = 'indexed'").fetchall()
    return {r[0] for r in rows} - {_key(100 + i) for i in range(20)}


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    run_sync(path, [*SONGS, TAGGED], [])
    assert _keys(path) == {_key(OLD)}
    return path


@pytest.mark.parametrize(
    "row",
    [SWAPPED, BOTH, SWAPPED_FULL, BOTH_FULL],
    ids=["link swapped", "link added", "full, link swapped", "full, link added"],
)
def test_untagged_file_replaces_tagged_in_one_sync(db, row):
    summary, downloads = run_sync(db, [unreleased("Above", link(900)), *SONGS, row], [])
    assert _key(OG) in downloads
    assert _keys(db) == {_key(OG), _key(900)}
    assert summary.pruned_stale == 1
    assert [(t["name"], t["available_length"]) for t in summary.pruned_stale_tracks] == [
        ("HO TEL [V1]", "Tagged")
    ]
    with FingerprintDB(db) as d:
        orphans = d.conn.execute(
            "SELECT COUNT(*) FROM fingerprints WHERE (track_t >> 16) NOT IN (SELECT id FROM tracks)"
        ).fetchone()[0]
    assert orphans == 0
    # The tagged file must not come back while its link is still listed.
    for _ in range(3):
        summary, downloads = run_sync(db, [unreleased("Above", link(900)), *SONGS, row], [])
        assert downloads == [] and summary.pruned_stale == 0
    assert _keys(db) == {_key(OG), _key(900)}
    kept = tracks(db)["HO TEL [V1]"]
    assert (kept["link_index"], kept["link_count"]) == (1, 1)


@pytest.mark.parametrize("row", [SWAPPED, BOTH], ids=["link swapped", "link added"])
def test_tagged_stays_until_the_og_file_downloads(db, row):
    for _ in range(3):
        assert run_sync(db, [*SONGS, row], [], dead_keys={_key(OG)})[0].pruned_stale == 0
        assert _keys(db) == {_key(OLD)}
    run_sync(db, [*SONGS, row], [], retry_failed=True)
    assert _keys(db) == {_key(OG)}


@pytest.mark.parametrize(
    "rows",
    [
        [TAGGED],
        [unreleased("HO TEL [V1]", link(OLD), avail="OG File")],  # same file, new label
        [unreleased("HO TEL [V1]", link(OLD), avail="Full")],
        [unreleased("HO TEL [V1]", f"{link(OLD)}\n{link(OG)}", avail="Snippet")],
        [unreleased("HO TEL [V1]", f"{link(OLD)}\n{link(OG)}", avail="Partial")],
        [TAGGED, unreleased("HO TEL [V2]", link(OG), avail="OG File")],  # another version
        [unreleased("HO TEL [V1]", f"{link(OLD)}\n{link(OG)}", avail="Tagged")],
    ],
    ids=[
        "unchanged", "relabelled", "relabelled full", "snippet added", "partial added",
        "other version", "second tagged link",
    ],
)
def test_tagged_is_kept_without_a_replacement(db, rows):
    for _ in range(3):
        assert run_sync(db, [*SONGS, *rows], [])[0].pruned_stale == 0
    assert _key(OLD) in _keys(db)


def test_relabelled_file_is_no_longer_treated_as_tagged(db):
    run_sync(db, [*SONGS, unreleased("HO TEL [V1]", link(OLD), avail="OG File")], [])
    for _ in range(3):
        run_sync(db, [*SONGS, BOTH], [])
    assert _keys(db) == {_key(OLD), _key(OG)}


def test_other_songs_do_not_count_as_the_replacement(db):
    # Untitled songs and other eras fall back to the usual two syncs.
    untitled = unreleased("??? [V1]", link(OTHER), avail="Tagged")
    run_sync(db, [*SONGS, TAGGED, untitled], [])
    other_era = ["2093", *SWAPPED[1:]]
    rows = [*SONGS, other_era, unreleased("??? [V1]", link(503), avail="OG File")]
    assert run_sync(db, rows, [])[0].pruned_stale == 0
    assert {_key(OLD), _key(OTHER)} <= _keys(db)
    assert run_sync(db, rows, [])[0].pruned_stale == 2


@pytest.mark.parametrize("kwargs", [{"prune_stale": False}, {"limit": 5}], ids=["no prune", "limit"])
def test_partial_syncs_remove_nothing(db, kwargs):
    run_sync(db, [SWAPPED, *SONGS], [], **kwargs)
    assert _keys(db) == {_key(OLD), _key(OG)}
    run_sync(db, [SWAPPED, *SONGS], [])
    assert _keys(db) == {_key(OG)}
