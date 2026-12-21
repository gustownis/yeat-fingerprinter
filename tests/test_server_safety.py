"""Regression tests for server state, request-origin checks and error codes."""

from __future__ import annotations

import asyncio

import httpx
import pytest

import yeat_fp.server as server_mod
from tests.sync_helpers import released_entry
from yeat_fp.db import FingerprintDB
from yeat_fp.server import create_app


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "t.db"
    with FingerprintDB(path) as db:
        db.upsert_indexed_track(released_entry("Bravo", "pillows:b", 2), "pillows_get", 150.0, [(1, 1)])
    return path


def _call(app, *requests):
    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as client:
            return [await client.request(method, url, **kw) for method, url, kw in requests]

    return asyncio.run(go())


def test_failed_refresh_keeps_the_loaded_catalog(db_path, monkeypatch):
    online = True

    async def unreleased(**_kw):
        if not online:
            raise httpx.ConnectError("429")
        return []

    async def released(**_kw):
        if not online:
            raise httpx.ConnectError("429")
        return [released_entry(f"Song {i}", f"released:row:{i}", i) for i in range(2, 52)]

    monkeypatch.setattr(server_mod, "fetch_all_unreleased_yeat_rows", unreleased)
    monkeypatch.setattr(server_mod, "fetch_all_released_yeat_rows", released)
    app = create_app(db_path=db_path, enable_live_export_lookup=False)
    first = _call(app, ("POST", "/api/tracker/refresh", {}))[0].json()
    online = False
    second = _call(app, ("POST", "/api/tracker/refresh", {}))[0].json()
    assert (first["total_catalog"], first["source"]) == (50, "live")
    assert (second["total_catalog"], second["source"]) == (50, "stale")
