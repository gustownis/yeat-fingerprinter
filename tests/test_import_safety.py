"""A bad snapshot must be rejected before it replaces a working database."""

from __future__ import annotations

import lzma
import sqlite3
import zipfile

import pytest

import yeat_fp.db as db_mod
from tests.sync_helpers import released_entry
from yeat_fp.db import FingerprintDB, extract_snapshot_to_path, import_snapshot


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


def _pack(db_file, out, kind):
    if kind == "xz":
        out.write_bytes(lzma.compress(db_file.read_bytes()))
    elif kind == "zip":
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_file, "fingerprints.db")
    else:
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("fingerprints.db.xz", lzma.compress(db_file.read_bytes()))


@pytest.mark.parametrize("kind", ["xz", "zip", "xz-in-zip"])
def test_unpacked_snapshot_size_is_capped(tmp_path, monkeypatch, kind):
    source, staged = tmp_path / "good.db", tmp_path / "staged.tmp"
    _fill(source, 5)
    packed = tmp_path / ("snap.db.xz" if kind == "xz" else "snap.zip")
    _pack(source, packed, kind)
    size = source.stat().st_size

    monkeypatch.setattr(db_mod, "MAX_SNAPSHOT_UNPACKED_BYTES", size - 1)
    with pytest.raises(ValueError, match="unpacks to more than"):
        extract_snapshot_to_path(packed, staged)
    assert not staged.exists()

    monkeypatch.setattr(db_mod, "MAX_SNAPSHOT_UNPACKED_BYTES", size)
    extract_snapshot_to_path(packed, staged)
    assert staged.stat().st_size == size
