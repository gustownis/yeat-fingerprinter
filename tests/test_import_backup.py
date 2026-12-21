"""Importing a snapshot keeps one backup and never leaves the user without their old database."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3

import httpx
import pytest

import yeat_fp.db as db_mod
from tests.sync_helpers import released_entry
from yeat_fp.db import DatabaseInUseError, FingerprintDB, import_snapshot, replace_database
from yeat_fp.server import create_app


def _add(db, *names):
    for i, name in enumerate(names):
        db.upsert_indexed_track(
            released_entry(name, f"pillows:{name}", i + 2), "pillows_get", 150.0, [(i * 100 + j, j) for j in range(50)]
        )


def _make(path, *names):
    with FingerprintDB(path) as db:
        _add(db, *names)
        db.build_fast_index()


def _names(path):
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM tracks")}
    finally:
        conn.close()


def _files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("live.db"))


def _cli(snapshot, live):
    return import_snapshot(snapshot, live)


def _server(snapshot, live):
    async def go():
        app = create_app(db_path=live, enable_live_export_lookup=False)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                files = {"file": ("s.db", snapshot.read_bytes())}
                res = await client.post("/api/database/import", files=files)
                health = (await client.get("/health")).json()
        if res.status_code != 200:
            raise RuntimeError(res.status_code, res.json()["detail"], health["unique_songs"])

    asyncio.run(go())


both = pytest.mark.parametrize("run_import", [_cli, _server])


@both
def test_import_keeps_only_the_latest_database_as_backup(tmp_path, run_import):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make(live, "First")
    _make(snap, "Second")
    run_import(snap, live)
    assert (_names(live), _names(tmp_path / "live.db.bak")) == ({"Second"}, {"First"})
    _make(tmp_path / "snap2.db", "Third")
    run_import(tmp_path / "snap2.db", live)
    assert (_names(live), _names(tmp_path / "live.db.bak")) == ({"Third"}, {"Second"})
    assert _files(tmp_path) == ["live.db", "live.db.bak"]


@both
def test_backup_includes_changes_that_were_only_in_the_wal(tmp_path, run_import):
    source, live, snap = tmp_path / "source.db", tmp_path / "live.db", tmp_path / "snap.db"
    _make(source, "Old")
    _make(snap, "New")
    with FingerprintDB(source) as db:  # copy it mid-session, as a crash would leave it
        _add(db, "Old", "Recent")
        shutil.copy(source, live)
        shutil.copy(f"{source}-wal", f"{live}-wal")
    assert (tmp_path / "live.db-wal").stat().st_size > 0
    run_import(snap, live)
    shutil.copy(tmp_path / "live.db.bak", tmp_path / "alone.db")
    assert _names(tmp_path / "alone.db") == {"Old", "Recent"}


@both
def test_old_database_returns_when_the_index_rebuild_fails(tmp_path, monkeypatch, run_import):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make(live, "First")
    _make(snap, "Second", "Third")
    monkeypatch.setattr(
        FingerprintDB, "build_fast_index", lambda self: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises((OSError, RuntimeError)):
        run_import(snap, live)
    assert _names(live) == {"First"}
    assert _files(tmp_path) == ["live.db"]
    with FingerprintDB(live) as db:
        assert db.has_fast_index()


def test_old_database_returns_when_the_swap_fails(tmp_path):
    live = tmp_path / "live.db"
    _make(live, "First")
    with pytest.raises(FileNotFoundError):
        replace_database(tmp_path / "missing.tmp", live, lambda: None)
    assert (_names(live), _files(tmp_path)) == ({"First"}, ["live.db"])


def test_failed_first_import_leaves_no_half_database(tmp_path):
    staged, live = tmp_path / "staged.tmp", tmp_path / "live.db"
    _make(staged, "New")
    with pytest.raises(OSError):
        replace_database(staged, live, lambda: (_ for _ in ()).throw(OSError("disk full")))
    assert _files(tmp_path) == []


@both
def test_database_in_use_elsewhere_is_left_alone(tmp_path, monkeypatch, run_import):
    monkeypatch.setattr(db_mod, "_SWAP_BUSY_TIMEOUT_SEC", 0.1)
    live, snap, backup = tmp_path / "live.db", tmp_path / "snap.db", tmp_path / "live.db.bak"
    _make(live, "First")
    _make(snap, "Second")
    _make(backup, "Older")
    other = sqlite3.connect(live, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(RuntimeError, match="in use") as err:
            run_import(snap, live)
        assert run_import is _cli or err.value.args[0] == 409
    finally:
        other.close()
    assert (_names(live), _names(backup)) == ({"First"}, {"Older"})


def test_damaged_database_can_still_be_replaced(tmp_path):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    live.write_bytes(b"not a database" * 100)
    _make(snap, "New")
    import_snapshot(snap, live)
    assert _names(live) == {"New"}
    assert (tmp_path / "live.db.bak").read_bytes().startswith(b"not a database")
