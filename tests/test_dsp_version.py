"""Fingerprints made with other DSP settings can't be matched, so they must not be relabelled."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from typer.testing import CliRunner

import yeat_fp.db as db_mod
from tests.sync_helpers import released_entry
from yeat_fp.cli import app as cli_app
from yeat_fp.db import DspVersionMismatchError, FingerprintDB, import_snapshot
from yeat_fp.server import create_app


def _make(path, name="Old"):
    with FingerprintDB(path) as db:
        db.upsert_indexed_track(released_entry(name, f"pillows:{name}", 2), "pillows_get", 150.0, [(1, 1)])
    return path


def _sql(path, query):
    conn = sqlite3.connect(path)
    try:
        with conn:
            return conn.execute(query).fetchone()
    finally:
        conn.close()


def _stored(path):
    row = _sql(path, "SELECT value FROM sync_meta WHERE key = 'dsp_version'")
    return row and row[0]


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    """A database made with version 1, opened by an app that uses version 2."""
    path = _make(tmp_path / "old.db")
    monkeypatch.setattr(db_mod, "DSP_VERSION", 2)
    return path


def test_other_version_is_refused_and_not_overwritten(old_db):
    for _ in range(2):
        with pytest.raises(DspVersionMismatchError, match="incompatible DSP version.*re-indexed"):
            FingerprintDB(old_db)
        assert _stored(old_db) == "1"
    old_db.rename(old_db.with_name("renamed.db"))  # the refused file must not stay open


def test_unrecorded_version_counts_as_the_first_one(tmp_path, monkeypatch):
    path = _make(tmp_path / "t.db")
    _sql(path, "DELETE FROM sync_meta WHERE key = 'dsp_version'")
    with FingerprintDB(path) as db:
        assert db.stats()["indexed_tracks"] == 1
    assert _stored(path) is None
    monkeypatch.setattr(db_mod, "DSP_VERSION", 2)
    with pytest.raises(DspVersionMismatchError):
        FingerprintDB(path)


def test_empty_database_takes_the_current_version(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    FingerprintDB(path).close()
    assert _stored(path) == "1"
    monkeypatch.setattr(db_mod, "DSP_VERSION", 2)
    FingerprintDB(path).close()
    assert _stored(path) == "2"


def test_snapshot_with_another_version_is_not_imported(old_db, tmp_path):
    live = _make(tmp_path / "live.db", "New")
    with pytest.raises(ValueError, match="incompatible DSP version"):
        import_snapshot(old_db, live)
    with FingerprintDB(live) as db:
        assert db.stats()["indexed_tracks"] == 1
    assert not (tmp_path / "live.db.bak").exists()


def test_incompatible_database_can_be_replaced_by_a_new_snapshot(old_db, tmp_path):
    import_snapshot(_make(tmp_path / "new.db", "New"), old_db)
    assert _stored(old_db) == "2"
    assert _stored(tmp_path / "old.db.bak") == "1"


@pytest.mark.parametrize("command", [["stats"], ["stats", "--json"], ["search", "x"], ["serve"]])
def test_cli_explains_the_problem_and_stops(old_db, monkeypatch, command):
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("the server was started"))
    result = CliRunner().invoke(cli_app, [*command, "--db", str(old_db)])
    assert result.exit_code == 1
    assert "incompatible DSP version" in result.stderr
    assert result.stdout == ""


def test_server_does_not_start(old_db, caplog):
    app = create_app(db_path=old_db, enable_live_export_lookup=False)

    async def go():
        async with app.router.lifespan_context(app):
            pytest.fail("the server was started")

    with pytest.raises(DspVersionMismatchError):
        asyncio.run(go())
    assert "Server not started" in caplog.text
