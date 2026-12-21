"""Over plain HTTP on a LAN, browsers send Origin but not Sec-Fetch-Site."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from yeat_fp.server import create_app

LAN = "192.168.1.5:8787"


def _post(app, **headers):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sent = {k.replace("_", "-"): v for k, v in headers.items()}
            res = await client.post("/api/database/auto-sync", data={"enabled": "false"}, headers=sent)
            return res.status_code

    return asyncio.run(go())


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    monkeypatch.delenv("YEAT_FP_ALLOWED_ORIGINS", raising=False)
    return lambda **kw: create_app(db_path=tmp_path / "t.db", enable_live_export_lookup=False, **kw)


@pytest.mark.parametrize(
    "host,origin,status",
    [
        (LAN, "http://192.168.1.5:8787", 200),
        ("yeat.lan", "http://yeat.lan", 200),
        ("Yeat.LAN:80", "http://yeat.lan", 200),
        ("yeat.lan", "https://yeat.lan", 200),  # HTTPS proxy that keeps Host
        ("[fd00::5]:8787", "http://[fd00::5]:8787", 200),
        (LAN, "http://evil.example", 403),
        (LAN, "http://192.168.1.5", 403),
        (LAN, "http://192.168.1.5:9000", 403),
        (LAN, "http://192.168.1.5:8787.evil.example", 403),
        (LAN, "null", 403),
        (LAN, "http://[bad", 403),
        (LAN, "", 403),
    ],
)
def test_origin_must_match_the_host(make_app, host, origin, status):
    assert _post(make_app(), Host=host, Origin=origin) == status


def test_scripts_without_an_origin_still_work(make_app):
    assert _post(make_app(), Host=LAN) == 200


def test_sec_fetch_site_decides_when_the_browser_sends_it(make_app):
    app = make_app(allowed_origins=["http://evil.example"])
    assert _post(app, Host="internal:80", Origin="https://yeat.example", Sec_Fetch_Site="same-origin") == 200
    assert _post(app, Host=LAN, Origin="http://evil.example", Sec_Fetch_Site="cross-site") == 403


def test_proxy_that_changes_the_host_needs_an_allowed_origin(make_app, monkeypatch):
    proxied = {"Host": "127.0.0.1:8787", "Origin": "http://yeat.lan"}
    assert _post(make_app(), **proxied) == 403
    assert _post(make_app(allowed_origins=["http://yeat.lan/"]), **proxied) == 200
    monkeypatch.setenv("YEAT_FP_ALLOWED_ORIGINS", "https://other.example, http://YEAT.lan:80")
    assert _post(make_app(), **proxied) == 200
    assert _post(make_app(allowed_origins=[]), **proxied) == 403


def test_unusable_allowed_origins_are_ignored_with_a_warning(make_app, caplog):
    app = make_app(allowed_origins=["yeat.lan", "*"])
    assert "yeat.lan" in caplog.text and "'*'" in caplog.text
    assert _post(app, Host=LAN, Origin="http://yeat.lan") == 403
