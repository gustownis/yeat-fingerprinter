"""Unit tests for the FastAPI HTTP server."""

from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
import wave
from pathlib import Path

import httpx

from tests.test_fingerprint import _dummy_entry, _make_song
from yeat_fp.config import SAMPLE_RATE
from yeat_fp.db import FingerprintDB
from yeat_fp.fingerprint import fingerprint_pcm
from yeat_fp.server import create_app


def _pcm_to_wav_bytes(pcm) -> bytes:
    int16 = (pcm * 32767.0).clip(-32768, 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(int16.tobytes())
    return buf.getvalue()


class TestHTTPServer(unittest.TestCase):
    def test_health_stats_identify_and_auth(self) -> None:
        song_a = _make_song(seed=101, duration_sec=20.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "api_test.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(
                    _dummy_entry(1, "Song Alpha"),
                    "pillows_get",
                    20.0,
                    fingerprint_pcm(song_a),
                )
                db.build_fast_index()

            wav_bytes = _pcm_to_wav_bytes(
                song_a[int(3.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)]
            )
            app = create_app(db_path=db_path, api_key="secret123")

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        r_health = await client.get("/health")
                        self.assertEqual(r_health.status_code, 200)
                        hjson = r_health.json()
                        self.assertEqual(hjson["unique_songs"], 1)
                        self.assertTrue(hjson["fast_index_ready"])
                        self.assertEqual(hjson["fast_index_version"], 2)
                        self.assertEqual(hjson["unreleased_clips"], 1)

                        self.assertEqual((await client.get("/stats")).status_code, 401)
                        self.assertEqual(
                            (
                                await client.get(
                                    "/stats", headers={"X-API-Key": "secret123"}
                                )
                            ).status_code,
                            200,
                        )

                        r_bad = await client.post(
                            "/identify", headers={"X-API-Key": "secret123"}
                        )
                        self.assertEqual(r_bad.status_code, 400)

                        # Parallel /identify requests verify thread-safety
                        concurrent = await asyncio.gather(
                            *[
                                client.post(
                                    "/identify",
                                    headers={"X-API-Key": "secret123"},
                                    files={"file": ("clip.wav", wav_bytes, "audio/wav")},
                                )
                                for _ in range(4)
                            ]
                        )
                        for r_ok in concurrent:
                            self.assertEqual(r_ok.status_code, 200)
                            payload = r_ok.json()
                            self.assertTrue(payload["matched"])
                            self.assertEqual(payload["best"]["name"], "Song Alpha")

            asyncio.run(_run())

    def test_error_status_codes_and_concurrency(self) -> None:
        from unittest import mock
        from yeat_fp.downloader import DecodeError

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "err_test.db"
            app = create_app(
                db_path=db_path,
                max_concurrent_identifies=2,
                enable_live_export_lookup=False,
            )

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        with mock.patch(
                            "yeat_fp.api.YeatFingerprinter.identify_bytes",
                            side_effect=DecodeError("bad audio"),
                        ):
                            r422 = await client.post(
                                "/identify",
                                files={"file": ("clip.wav", b"1234", "audio/wav")},
                            )
                            self.assertEqual(r422.status_code, 422)
                            self.assertIn("bad audio", r422.json()["detail"])

                        with mock.patch(
                            "yeat_fp.api.YeatFingerprinter.identify_bytes",
                            side_effect=RuntimeError("sensitive detail"),
                        ):
                            r500 = await client.post(
                                "/identify",
                                files={"file": ("clip.wav", b"1234", "audio/wav")},
                            )
                            self.assertEqual(r500.status_code, 500)
                            self.assertNotIn("sensitive detail", r500.text)

            asyncio.run(_run())

    def test_gui_assets_search_detail_and_enriched_identify(self) -> None:
        song_a = _make_song(seed=202, duration_sec=18.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "gui_test.db"
            clip1 = _dummy_entry(10, "Grind\n(prod. Chris Lucci)\n(Balmains)")
            clip1.source_key = "pillows:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            clip1.primary_url = "https://pillows.su/f/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            clip1.group_key = "song:pillows:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            clip1.link_index = 1
            clip1.link_count = 2
            clip1.era = "530"
            clip1.file_date = "Jul 16, 2017"
            clip1.first_preview = "Jul 17, 2017"
            clip1.notes = "OG Filename: Grind_OG.wav\nDated July 16, 2017."
            clip1.all_urls = [
                clip1.primary_url,
                "https://pillows.su/f/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            ]

            clip2 = _dummy_entry(10, "Grind\n(prod. Chris Lucci)\n(Balmains)")
            clip2.source_key = "pillows:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            clip2.primary_url = "https://pillows.su/f/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            clip2.group_key = clip1.group_key
            clip2.link_index = 2
            clip2.link_count = 2
            clip2.era = "530"
            clip2.all_urls = list(clip1.all_urls)

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(clip1, "pillows_get", 18.0, fingerprint_pcm(song_a))
                db.upsert_indexed_track(clip2, "pillows_get", 18.0, fingerprint_pcm(song_a))
                db.build_fast_index()

            wav_bytes = _pcm_to_wav_bytes(
                song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)]
            )
            app = create_app(
                db_path=db_path, api_key="gui-key", enable_live_export_lookup=False
            )

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        r_idx = await client.get("/")
                        self.assertEqual(r_idx.status_code, 200)
                        self.assertIn("text/html", r_idx.headers["content-type"])
                        self.assertIn("Yeat Fingerprinter", r_idx.text)

                        for asset in ("/assets/styles.css", "/assets/app.js", "/assets/favicon.svg"):
                            ra = await client.get(asset)
                            self.assertEqual(ra.status_code, 200, asset)

                        rh = (await client.get("/health")).json()
                        self.assertTrue(rh["auth_required"])
                        self.assertIn("last_sync_at", rh)

                        self.assertEqual((await client.get("/api/search?q=grind")).status_code, 401)
                        rs = await client.get(
                            "/api/search?q=grind", headers={"X-API-Key": "gui-key"}
                        )
                        self.assertEqual(rs.status_code, 200)
                        results = rs.json()["results"]
                        self.assertGreaterEqual(len(results), 1)
                        self.assertEqual(results[0]["parsed"]["producers"], ["Chris Lucci"])
                        self.assertTrue(results[0]["parsed"]["downloadable"])

                        self.assertEqual(
                            (await client.get("/api/tracks/99999", headers={"X-API-Key": "gui-key"})).status_code,
                            404,
                        )
                        tid = results[0]["track_id"]
                        rd = await client.get(
                            f"/api/tracks/{tid}", headers={"X-API-Key": "gui-key"}
                        )
                        self.assertEqual(rd.status_code, 200)
                        djson = rd.json()
                        self.assertEqual(djson["file_date"], "Jul 16, 2017")
                        self.assertEqual(djson["parsed"]["og_filename"], "Grind_OG.wav")
                        self.assertEqual(len(djson["parsed"]["clips"]), 2)

                        ri = await client.post(
                            "/identify",
                            headers={"X-API-Key": "gui-key"},
                            files={"file": ("clip.wav", wav_bytes, "audio/wav")},
                        )
                        self.assertEqual(ri.status_code, 200)
                        best = ri.json()["best"]
                        self.assertEqual(best["file_date"], "Jul 16, 2017")
                        self.assertEqual(best["first_preview"], "Jul 17, 2017")
                        self.assertEqual(best["download_source"], "pillows_get")
                        self.assertAlmostEqual(best["duration_sec"], 18.0, places=1)
                        self.assertEqual(best["parsed"]["alt_names"], ["Balmains"])
                        self.assertEqual(len(best["parsed"]["clips"]), 2)

            asyncio.run(_run())

    def test_download_proxy_stream_and_leaked_master_fallback(self) -> None:
        from unittest import mock
        from yeat_fp.sheet import SheetParseResult, TrackEntry

        pid = "cccccccccccccccccccccccccccccccc"
        master_pid = "dddddddddddddddddddddddddddddddd"

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "proxy_test.db"
            direct_entry = _dummy_entry(1, "Direct Track")
            direct_entry.source_key = f"pillows:{pid}"
            direct_entry.primary_url = f"https://pillows.su/f/{pid}"
            direct_entry.all_urls = [direct_entry.primary_url]
            direct_entry.notes = "OG Filename: Direct_Final.wav\nTest note."

            spotify_only = TrackEntry(
                source_key="ytdlp:deadbeefdeadbeef",
                sheet_row=12,
                era="Lyfë",
                name="Talk",
                full_name_cell="Talk\n(prod. BNYX®)",
                notes="Lead single for Lyfë.",
                track_length="2:54",
                file_date="Sep 2, 2022",
                first_preview="",
                leak_date="Sep 2, 2022",
                og_file_leak_date="N/A",
                track_type="Single",
                available_length="Released",
                quality="Yes",
                primary_url="https://open.spotify.com/track/0ypjMI7vHiDP4sLB1C0Qna",
                sheet_tab="Released",
                sheet_gid="1617341558",
                group_key="song:released:talk",
                all_urls=["https://open.spotify.com/track/0ypjMI7vHiDP4sLB1C0Qna"],
            )

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(direct_entry, "pillows_get", 10.0, [(1, 1)])
                db.upsert_indexed_track(spotify_only, "ytdlp", 174.0, [(2, 2)])
                direct_id = db.search_tracks("Direct Track")[0]["id"]
                talk_id = db.search_tracks("Talk")[0]["id"]

            seen_requests: list[tuple[str, dict[str, str]]] = []
            audio_payload = b"RIFF" + (b"\x00" * 120)

            def _mock_handler(request: httpx.Request) -> httpx.Response:
                seen_requests.append((str(request.url), dict(request.headers)))
                url = str(request.url)
                if url == f"https://api.pillows.su/api/download/{pid}":
                    # Force fallback to /api/get/<pid>
                    return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>err</html>")
                if url == f"https://api.pillows.su/api/get/{pid}":
                    if "range" in request.headers:
                        return httpx.Response(
                            206,
                            headers={
                                "content-type": "audio/ogg",
                                "content-range": f"bytes 0-15/{len(audio_payload)}",
                                "content-length": "16",
                                "accept-ranges": "bytes",
                            },
                            content=audio_payload[:16],
                        )
                    return httpx.Response(
                        200,
                        headers={
                            "content-type": "audio/wav",
                            "content-length": str(len(audio_payload)),
                        },
                        content=audio_payload,
                    )
                if url == f"https://api.pillows.su/api/download/{master_pid}":
                    return httpx.Response(
                        200,
                        headers={
                            "content-type": "audio/wav",
                            "content-length": str(len(audio_payload)),
                        },
                        content=audio_payload,
                    )
                return httpx.Response(404)

            real_async_client = httpx.AsyncClient

            def _client_factory(*args, **kwargs):
                kwargs["transport"] = httpx.MockTransport(_mock_handler)
                return real_async_client(*args, **kwargs)

            app = create_app(db_path=db_path, api_key="dlkey", enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with real_async_client(
                        transport=transport, base_url="http://test"
                    ) as client:
                        # Auth required
                        self.assertEqual(
                            (await client.get(f"/api/tracks/{direct_id}/download")).status_code,
                            401,
                        )
                        # Spotify-only Released track has no yt-dlp fallback -> 404
                        self.assertEqual(
                            (
                                await client.get(
                                    f"/api/tracks/{talk_id}/download",
                                    headers={"X-API-Key": "dlkey"},
                                )
                            ).status_code,
                            404,
                        )

                        with mock.patch(
                            "yeat_fp.server.httpx.AsyncClient", side_effect=_client_factory
                        ):
                            r_dl = await client.get(
                                f"/api/tracks/{direct_id}/download",
                                headers={"X-API-Key": "dlkey"},
                            )
                            self.assertEqual(r_dl.status_code, 200)
                            self.assertEqual(r_dl.content, audio_payload)
                            self.assertIn("Direct_Final.wav", r_dl.headers["content-disposition"])
                            self.assertEqual(
                                r_dl.headers.get("content-length"), str(len(audio_payload))
                            )
                            self.assertEqual(
                                seen_requests[0][0], f"https://api.pillows.su/api/download/{pid}"
                            )
                            self.assertEqual(
                                seen_requests[0][1].get("referer"), "https://pillows.su/"
                            )
                            self.assertEqual(
                                seen_requests[1][0], f"https://api.pillows.su/api/get/{pid}"
                            )

                            # Range passthrough on /stream
                            r_st = await client.get(
                                f"/api/tracks/{direct_id}/stream",
                                headers={"X-API-Key": "dlkey", "Range": "bytes=0-15"},
                            )
                            self.assertEqual(r_st.status_code, 206)
                            self.assertEqual(r_st.content, audio_payload[:16])
                            self.assertIn("bytes 0-15/", r_st.headers.get("content-range", ""))

                        # 1:1 Unreleased leaked master enables Released download
                        master_export = TrackEntry(
                            source_key=f"pillows:{master_pid}",
                            sheet_row=99,
                            era="Lyfë",
                            name="Talk [Master]",
                            full_name_cell="Talk [Master]\n(prod. BNYX®)",
                            notes='Master file for "Talk" on Lyfë.',
                            track_length="2:54",
                            file_date="",
                            first_preview="",
                            leak_date="Jun 1, 2025",
                            og_file_leak_date="Jun 1, 2025",
                            track_type="Master",
                            available_length="OG File",
                            quality="Lossless",
                            primary_url=f"https://pillows.su/f/{master_pid}",
                            all_urls=[f"https://pillows.su/f/{master_pid}"],
                        )
                        fake_sheet = SheetParseResult(
                            entries=[],
                            excluded_non_yeat=[],
                            skipped_no_link=[],
                            total_matching_length=1,
                            released_exports=[master_export],
                        )
                        with mock.patch(
                            "yeat_fp.server.fetch_unreleased_tracks",
                            new=mock.AsyncMock(return_value=fake_sheet),
                        ):
                            resolved = await app.state.refresh_leaked_masters()
                            self.assertIn(talk_id, resolved)

                        r_talk_meta = await client.get(
                            f"/api/tracks/{talk_id}", headers={"X-API-Key": "dlkey"}
                        )
                        self.assertTrue(r_talk_meta.json()["parsed"]["downloadable"])
                        self.assertEqual(
                            r_talk_meta.json()["parsed"]["download_label"], "Leaked Master"
                        )

                        with mock.patch(
                            "yeat_fp.server.httpx.AsyncClient", side_effect=_client_factory
                        ):
                            r_talk_dl = await client.get(
                                f"/api/tracks/{talk_id}/download",
                                headers={"X-API-Key": "dlkey"},
                            )
                            self.assertEqual(r_talk_dl.status_code, 200)
                            self.assertEqual(r_talk_dl.content, audio_payload)

            asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
