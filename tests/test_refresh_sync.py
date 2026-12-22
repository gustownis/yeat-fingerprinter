"""Refreshing the tracker also indexes links it gained since the last sync."""

from __future__ import annotations

import asyncio
from unittest import mock

import httpx
import pytest

import yeat_fp.server as server_mod
from tests.sync_helpers import link, released_entry, run_sync, tracks, unreleased
from yeat_fp.db import FingerprintDB
from yeat_fp.server import create_app
from yeat_fp.sync import SyncSummary


def _key(n):
    return f"pillows:{n:032x}"


def _summary():
    return SyncSummary(
        total_matching_length=0, excluded_non_yeat=0, skipped_no_link=0, already_indexed=0,
        newly_indexed=2, failed=0, skipped_previous_failures=0, total_landmarks_added=0,
    )


def test_links_added_to_an_indexed_song_are_indexed(tmp_path):
    path = tmp_path / "t.db"
    run_sync(path, [unreleased("Song", link(1), "Snippet")], [])
    urls = "\n".join([link(1), link(2), link(3)])
    _, downloads = run_sync(path, [unreleased("Song", urls, "Snippet")], [], count_missing=False)
    assert sorted(downloads) == [_key(2), _key(3)]
    with FingerprintDB(path) as db:
        rows = db.conn.execute(
            "SELECT source_key, link_index, link_count, group_key FROM tracks ORDER BY link_index"
        ).fetchall()
    assert [tuple(r)[:3] for r in rows] == [(_key(1), 1, 3), (_key(2), 2, 3), (_key(3), 3, 3)]
    assert len({r["group_key"] for r in rows}) == 1


def test_refresh_syncs_do_not_count_towards_removing_a_clip(tmp_path):
    path = tmp_path / "t.db"
    songs = [unreleased(f"U{i}", link(100 + i)) for i in range(20)]
    run_sync(path, songs, [])
    for _ in range(3):
        run_sync(path, songs[1:], [], count_missing=False)
    assert "U0" in tracks(path)
    run_sync(path, songs[1:], [])
    run_sync(path, songs[1:], [], count_missing=False)
    assert "U0" in tracks(path)
    run_sync(path, songs[1:], [])
    assert "U0" not in tracks(path)


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """Yields (make_app, sync mock, online flag); nothing here reaches the network."""
    online = {"up": True}

    async def rows(**_kw):
        if not online["up"]:
            raise httpx.ConnectError("429")
        return [released_entry("Bravo", "pillows:b", 2)]

    monkeypatch.setattr(server_mod, "fetch_all_unreleased_yeat_rows", rows)
    monkeypatch.setattr(server_mod, "fetch_all_released_yeat_rows", rows)
    monkeypatch.setattr(
        server_mod, "fetch_unreleased_cell_notes", mock.AsyncMock(return_value={"K": {}, "E": {}})
    )
    monkeypatch.setattr(
        server_mod, "fetch_unreleased_tracks", mock.AsyncMock(side_effect=httpx.ConnectError("x"))
    )
    sync = mock.AsyncMock(side_effect=lambda **_kw: _summary())
    monkeypatch.setattr(server_mod, "sync_sheet", sync)

    def make(empty=False):
        path = tmp_path / "t.db"
        with FingerprintDB(path) as db:
            if not empty:
                db.upsert_indexed_track(
                    released_entry("Bravo", "pillows:b", 2), "pillows_get", 150.0, [(1, 1)]
                )
        return create_app(db_path=path, enable_live_export_lookup=True)

    return make, sync, online


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    )


async def _wait_idle(client):
    for _ in range(200):
        job = (await client.get("/api/database/sync/status")).json()["sync"]
        if job["status"] != "running" and not job["queued"]:
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("sync did not finish")


def test_refresh_starts_a_sync(app_env):
    make, sync, _ = app_env

    async def go():
        async with _client(make()) as client:
            res = (await client.post("/api/tracker/refresh")).json()
            assert res["sync"]["status"] == "running" and res["sync"]["trigger"] == "refresh"
            assert (await _wait_idle(client))["newly_indexed"] == 2

    asyncio.run(go())
    assert sync.await_count == 1
    assert sync.await_args.kwargs["count_missing"] is False


def test_other_syncs_still_count_missing_clips(app_env):
    make, sync, _ = app_env

    async def go():
        async with _client(make()) as client:
            await client.post("/api/database/sync/start")
            await _wait_idle(client)

    asyncio.run(go())
    assert sync.await_args.kwargs["count_missing"] is True


@pytest.mark.parametrize("cancel", [False, True])
def test_refresh_during_a_sync_runs_one_more_after_it(app_env, cancel):
    make, sync, _ = app_env

    async def go():
        release = asyncio.Event()

        async def slow(**_kw):
            await release.wait()
            return _summary()

        sync.side_effect = slow
        async with _client(make()) as client:
            await client.post("/api/database/sync/start")
            for _ in range(2):
                res = (await client.post("/api/tracker/refresh")).json()
                assert res["sync"]["queued"] is True
            if cancel:
                res = (await client.post("/api/database/sync/cancel")).json()
                assert res["sync"]["queued"] is False
            release.set()
            await _wait_idle(client)
            await asyncio.sleep(0.4)

    asyncio.run(go())
    assert sync.await_count == (1 if cancel else 2)


@pytest.mark.parametrize("case", ["empty database", "tracker offline"])
def test_refresh_does_not_sync(app_env, case):
    make, sync, online = app_env
    online["up"] = case != "tracker offline"

    async def go():
        async with _client(make(empty=case == "empty database")) as client:
            res = await client.post("/api/tracker/refresh")
            assert res.status_code == 200 and res.json()["sync"]["status"] == "idle"

    asyncio.run(go())
    assert sync.await_count == 0
