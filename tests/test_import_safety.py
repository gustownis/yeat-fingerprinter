"""A bad snapshot must be rejected before it replaces a working database."""

from __future__ import annotations

import sqlite3

import pytest

from tests.sync_helpers import released_entry
from yeat_fp.db import FingerprintDB, import_snapshot


def _fill(path, n=40):
    with FingerprintDB(path) as db:
        for i in range(n):
            lms = [(i * 1000 + j, j) for j in range(800)]
            db.upsert_indexed_track(released_entry(f"T{i}", f"pillows:{i}", i + 2), "pillows_get", 150.0, lms)


def _empty(path):
    FingerprintDB(path).close()


def _wrong_columns(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tracks (a)")
    conn.execute("CREATE TABLE fingerprints (b)")
    conn.commit()
    conn.close()


def _damaged(path):
    _fill(path)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    raw = bytearray(path.read_bytes())
    mid = len(raw) // 2 // 4096 * 4096
    raw[mid : mid + 20 * 4096] = bytes(20 * 4096)
    path.write_bytes(raw)


@pytest.mark.parametrize("make_bad", [_empty, _wrong_columns, _damaged])
def test_bad_snapshot_leaves_live_database_untouched(tmp_path, make_bad):
    live, bad = tmp_path / "live.db", tmp_path / "bad.db"
    _fill(live)
    make_bad(bad)
    with pytest.raises(ValueError):
        import_snapshot(bad, live)
    with FingerprintDB(live) as db:
        assert db.stats()["indexed_tracks"] == 40


def test_good_snapshot_still_imports(tmp_path):
    live, good = tmp_path / "live.db", tmp_path / "good.db"
    _fill(live, 2)
    _fill(good, 5)
    assert import_snapshot(good, live)["indexed_tracks"] == 5
