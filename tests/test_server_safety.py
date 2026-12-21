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


def test_other_websites_cannot_post_to_the_local_server(db_path):
    app = create_app(db_path=db_path, enable_live_export_lookup=False)
    form = {"data": {"enabled": "false"}}
    url = "/api/database/auto-sync"
    blocked, own_page, script = _call(
        app,
        ("POST", url, {**form, "headers": {"Sec-Fetch-Site": "cross-site"}}),
        ("POST", url, {**form, "headers": {"Sec-Fetch-Site": "same-origin"}}),
        ("POST", url, form),
    )
    assert blocked.status_code == 403
    assert own_page.status_code == script.status_code == 200


def test_bad_input_is_a_client_error_not_a_500(db_path):
    app = create_app(db_path=db_path, api_key="k", enable_live_export_lookup=False)
    key = {"X-API-Key": "k"}
    bad_url, odd_digit, odd_key = _call(
        app,
        ("POST", "/identify", {"data": {"url": "http://[x"}, "headers": key}),
        ("GET", "/api/search", {"params": {"q": "\u00b2"}, "headers": key}),
        ("GET", "/stats", {"headers": {b"X-API-Key": "\u00eb".encode("latin-1")}}),
    )
    assert bad_url.status_code == 400
    assert odd_digit.status_code == 200
    assert odd_key.status_code == 401


def test_import_reply_still_says_a_key_is_required(db_path, tmp_path):
    app = create_app(db_path=tmp_path / "live.db", api_key="k", enable_live_export_lookup=False)
    files = {"file": ("t.db", db_path.read_bytes())}
    (res,) = _call(app, ("POST", "/api/database/import", {"files": files, "headers": {"X-API-Key": "k"}}))
    assert res.status_code == 200
    assert res.json()["stats"]["auth_required"] is True
