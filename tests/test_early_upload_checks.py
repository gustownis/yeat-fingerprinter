"""Uploads are refused before FastAPI starts to save them to disk."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.routing import APIRoute
from starlette.datastructures import UploadFile

from tests.sync_helpers import released_entry
from yeat_fp.db import FingerprintDB
from yeat_fp.server import _requires_key, create_app

LIMIT = 1024 * 1024
BOUNDARY = {"Content-Type": "multipart/form-data; boundary=b"}
HEAD = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.mp3"\r\n\r\n'
TAIL = b"\r\n--b--\r\n"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "t.db"
    with FingerprintDB(path) as db:
        db.upsert_indexed_track(released_entry("Bravo", "pillows:b", 2), "pillows_get", 150.0, [(1, 1)])
    return path


@pytest.fixture
def saved(monkeypatch):
    """Sizes of the upload chunks that were saved."""
    sizes: list[int] = []
    real_write = UploadFile.write

    async def write(self, data):
        sizes.append(len(data))
        await real_write(self, data)

    monkeypatch.setattr(UploadFile, "write", write)
    return sizes


def _send(app, method, url, *, size=0, headers=None):
    async def body():
        for part in (HEAD, *([b"x" * 65536] * (size // 65536)), TAIL):
            yield part

    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, content=body(), headers={**BOUNDARY, **(headers or {})})

    return asyncio.run(go())


@pytest.mark.parametrize("url", ["/identify", "/api/database/import", "/api/database/add-track"])
@pytest.mark.parametrize("key", [{}, {"X-API-Key": "wrong"}])
def test_upload_without_a_valid_key_is_not_saved(db_path, saved, url, key):
    app = create_app(db_path=db_path, api_key="k", enable_live_export_lookup=False)
    res = _send(app, "POST", url, size=4 * LIMIT, headers=key)
    assert (res.status_code, res.json()["detail"]) == (401, "Invalid or missing X-API-Key")
    assert saved == []


def test_early_key_check_covers_exactly_the_routes_that_need_a_key(db_path):
    app = create_app(db_path=db_path, api_key="k", enable_live_export_lookup=False)
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    needs_key = {r.path: any(p.name == "x_api_key" for p in r.dependant.header_params) for r in routes}
    assert needs_key["/identify"] and not needs_key["/health"]
    assert {path: _requires_key(path) for path in needs_key} == needs_key


def test_open_routes_stay_open_without_a_key(db_path):
    app = create_app(db_path=db_path, api_key="k", enable_live_export_lookup=False)
    for url in ("/", "/health", "/assets/app.js"):
        assert _send(app, "GET", url).status_code == 200
    assert _send(app, "OPTIONS", "/identify").status_code != 401


def test_oversized_upload_is_refused_from_its_content_length(db_path, saved):
    app = create_app(db_path=db_path, max_upload_bytes=LIMIT, enable_live_export_lookup=False)
    res = _send(app, "POST", "/identify", size=4 * LIMIT, headers={"Content-Length": str(4 * LIMIT)})
    assert (res.status_code, res.json()["detail"]) == (413, "File exceeds 1 MB limit.")
    assert saved == []


def test_oversized_upload_without_a_content_length_is_still_refused(db_path, saved):
    app = create_app(db_path=db_path, max_upload_bytes=LIMIT, enable_live_export_lookup=False)
    res = _send(app, "POST", "/identify", size=4 * LIMIT)
    assert res.status_code == 413 and sum(saved) > LIMIT


def test_file_of_exactly_the_limit_is_not_refused_for_its_form_overhead(db_path, saved):
    app = create_app(db_path=db_path, max_upload_bytes=LIMIT, enable_live_export_lookup=False)
    total = len(HEAD) + LIMIT + len(TAIL)
    res = _send(app, "POST", "/identify", size=LIMIT, headers={"Content-Length": str(total)})
    assert (res.status_code, sum(saved)) == (422, LIMIT)  # saved in full, then found not to be audio


def test_size_limit_does_not_apply_to_database_imports(db_path):
    app = create_app(db_path=db_path, max_upload_bytes=LIMIT, enable_live_export_lookup=False)
    length = {"Content-Length": str(len(HEAD) + 4 * LIMIT + len(TAIL))}
    assert _send(app, "POST", "/api/database/import", size=4 * LIMIT, headers=length).status_code == 400
