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
                            "yeat_fp.api.YeatFingerprinter.identify_file",
                            side_effect=DecodeError("bad audio"),
                        ):
                            r422 = await client.post(
                                "/identify",
                                files={"file": ("clip.wav", b"1234", "audio/wav")},
                            )
                            self.assertEqual(r422.status_code, 422)
                            self.assertIn("bad audio", r422.json()["detail"])

                        with mock.patch(
                            "yeat_fp.api.YeatFingerprinter.identify_file",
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
                        self.assertIn('id="mic-btn"', r_idx.text)
                        self.assertIn('id="app-update-btn"', r_idx.text)
                        self.assertNotIn("github.com/gustownis/yeat-fingerprinter/releases", r_idx.text)
                        self.assertNotIn("GitHub Releases", r_idx.text)

                        for asset in ("/assets/styles.css", "/assets/app.js", "/assets/favicon.svg"):
                            ra = await client.get(asset)
                            self.assertEqual(ra.status_code, 200, asset)
                            if asset == "/assets/app.js":
                                self.assertIn("encodeWavBlob", ra.text)
                                self.assertIn("startMicListening", ra.text)
                            elif asset == "/assets/styles.css":
                                self.assertIn(".mic-card", ra.text)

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

    def test_timestamp_parsing_api_server_and_cli(self) -> None:
        import numpy as np
        from typer.testing import CliRunner
        from yeat_fp.api import YeatFingerprinter
        from yeat_fp.cli import app as cli_app
        from yeat_fp.downloader import DecodeError, parse_timestamp_sec

        self.assertEqual(parse_timestamp_sec(None), 0.0)
        self.assertEqual(parse_timestamp_sec(""), 0.0)
        self.assertEqual(parse_timestamp_sec("0"), 0.0)
        self.assertEqual(parse_timestamp_sec("45"), 45.0)
        self.assertAlmostEqual(parse_timestamp_sec("45.5"), 45.5)
        self.assertEqual(parse_timestamp_sec("1:30"), 90.0)
        self.assertAlmostEqual(parse_timestamp_sec("1:02:03.5"), 3723.5)
        for bad in ("-5", "abc", "1:75", "1:2:3:4", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_timestamp_sec(bad)

        song_a = _make_song(seed=301, duration_sec=15.0)
        song_b = _make_song(seed=302, duration_sec=15.0)
        combined = np.concatenate([song_a, song_b])
        combined_wav = _pcm_to_wav_bytes(combined)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ts_test.db"
            clip_path = Path(tmpdir) / "combined.wav"
            clip_path.write_bytes(combined_wav)

            entry_a = _dummy_entry(1, "First Snippet")
            entry_a.source_key = "pillows:11111111111111111111111111111111"
            entry_a.primary_url = "https://pillows.su/f/11111111111111111111111111111111"
            entry_a.group_key = f"song:{entry_a.source_key}"
            entry_b = _dummy_entry(2, "Second Snippet")
            entry_b.source_key = "pillows:22222222222222222222222222222222"
            entry_b.primary_url = "https://pillows.su/f/22222222222222222222222222222222"
            entry_b.group_key = f"song:{entry_b.source_key}"

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(entry_a, "pillows_get", 15.0, fingerprint_pcm(song_a))
                db.upsert_indexed_track(entry_b, "pillows_get", 15.0, fingerprint_pcm(song_b))
                db.build_fast_index()

            with YeatFingerprinter(db_path) as fp:
                r0 = fp.identify_file(clip_path, start_sec=0.0)
                self.assertTrue(r0.matched)
                self.assertEqual(r0.best.name, "First Snippet")
                self.assertEqual(r0.start_sec, 0.0)

                r16 = fp.identify_file(clip_path, start_sec=16.0)
                self.assertTrue(r16.matched)
                self.assertEqual(r16.best.name, "Second Snippet")
                self.assertEqual(r16.start_sec, 16.0)
                self.assertGreaterEqual(r16.clip_offset_sec, 16.0)

                rb = fp.identify_bytes(combined_wav, suffix=".wav", start_sec=16.0)
                self.assertTrue(rb.matched)
                self.assertEqual(rb.best.name, "Second Snippet")
                self.assertEqual(rb.start_sec, 16.0)

                with self.assertRaises(DecodeError):
                    fp.identify_file(clip_path, start_sec=999.0)

            app = create_app(db_path=db_path, enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        for ts_val in ("16", "0:16"):
                            r = await client.post(
                                "/identify",
                                data={"timestamp": ts_val},
                                files={"file": ("combined.wav", combined_wav, "audio/wav")},
                            )
                            self.assertEqual(r.status_code, 200, ts_val)
                            data = r.json()
                            self.assertTrue(data["matched"])
                            self.assertEqual(data["best"]["name"], "Second Snippet")
                            self.assertEqual(data["start_sec"], 16.0)
                            self.assertGreaterEqual(data["clip_offset_sec"], 16.0)

                        for bad_ts in ("-1", "bad"):
                            rb_err = await client.post(
                                "/identify",
                                data={"timestamp": bad_ts},
                                files={"file": ("combined.wav", combined_wav, "audio/wav")},
                            )
                            self.assertEqual(rb_err.status_code, 400, bad_ts)

            asyncio.run(_run())

            runner = CliRunner()
            cli_res = runner.invoke(
                cli_app,
                ["identify", str(clip_path), "--db", str(db_path), "--timestamp", "0:16"],
            )
            self.assertEqual(cli_res.exit_code, 0, cli_res.output)
            self.assertIn("Second Snippet", cli_res.output)

            cli_bad = runner.invoke(
                cli_app,
                ["identify", str(clip_path), "--db", str(db_path), "--timestamp", "-5"],
            )
            self.assertNotEqual(cli_bad.exit_code, 0)

    def test_streaming_upload_limit_and_cleanup(self) -> None:
        from unittest import mock
        from yeat_fp.api import IdentifyResponse

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "stream_test.db"
            seen_paths: list[Path] = []
            payload = b"0" * 4096

            def _fake_identify(path, **kwargs):
                p = Path(path)
                seen_paths.append(p)
                self.assertTrue(p.is_file())
                self.assertEqual(p.stat().st_size, len(payload))
                return IdentifyResponse(
                    matched=False,
                    best=None,
                    candidates=[],
                    query_duration_sec=1.0,
                    query_landmarks=0,
                    elapsed_ms=1.0,
                )

            app_unlimited = create_app(
                db_path=db_path, enable_live_export_lookup=False
            )
            app_capped = create_app(
                db_path=db_path,
                enable_live_export_lookup=False,
                max_upload_bytes=1024,
            )

            async def _run() -> None:
                async with app_unlimited.router.lifespan_context(app_unlimited):
                    transport = httpx.ASGITransport(app=app_unlimited)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        with mock.patch(
                            "yeat_fp.api.YeatFingerprinter.identify_file",
                            side_effect=_fake_identify,
                        ):
                            r_ok = await client.post(
                                "/identify",
                                files={"file": ("big_master.wav", payload, "audio/wav")},
                            )
                            self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(len(seen_paths), 1)
                self.assertFalse(seen_paths[0].exists())

                before_tmp = set(Path(tempfile.gettempdir()).glob("yeatfp_up_*"))
                async with app_capped.router.lifespan_context(app_capped):
                    transport = httpx.ASGITransport(app=app_capped)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        r_413 = await client.post(
                            "/identify",
                            files={"file": ("too_big.wav", payload, "audio/wav")},
                        )
                        self.assertEqual(r_413.status_code, 413)
                        self.assertIn("exceeds", r_413.json()["detail"].lower())
                after_tmp = set(Path(tempfile.gettempdir()).glob("yeatfp_up_*"))
                self.assertEqual(after_tmp - before_tmp, set())

            asyncio.run(_run())

    def test_database_import_tracker_entries_and_add_track(self) -> None:
        from unittest import mock
        from yeat_fp.sheet import TrackEntry

        song_rel = _make_song(seed=303, duration_sec=14.0)
        song_unrel = _make_song(seed=404, duration_sec=14.0)
        rel_wav = _pcm_to_wav_bytes(song_rel)
        unrel_wav = _pcm_to_wav_bytes(song_unrel)

        rel_entry = TrackEntry(
            source_key="released:row:55",
            sheet_row=55,
            era="4L",
            name="Released Test Track",
            full_name_cell="Released Test Track\n(prod. BNYX®)",
            notes="Test released row.",
            track_length="0:14",
            file_date="Jun 1, 2021",
            first_preview="",
            leak_date="Jun 1, 2021",
            og_file_leak_date="N/A",
            track_type="Mixtape Track",
            available_length="Released",
            quality="Yes",
            primary_url="",
            sheet_tab="Released",
            sheet_gid="1617341558",
        )
        unrel_entry = TrackEntry(
            source_key="unreleased:row:99",
            sheet_row=99,
            era="ADL [V2]",
            name="Missing Unreleased Song",
            full_name_cell="Missing Unreleased Song\n(prod. Synthetic)",
            notes="Unlinked tracker entry.",
            track_length="0:14",
            file_date="",
            first_preview="",
            leak_date="Dec 20, 2026",
            og_file_leak_date="N/A",
            track_type="Throwaway",
            available_length="OG File",
            quality="CD Quality",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
        )
        unavail_entry = TrackEntry(
            source_key="unreleased:row:100",
            sheet_row=100,
            era="ADL [V2]",
            name="Confirmed Unreleased Song",
            full_name_cell="Confirmed Unreleased Song",
            notes="Not out yet.",
            track_length="2:00",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="OG",
            available_length="Confirmed",
            quality="Not Available",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "live.db"
            snap_db_path = root / "snap_source.db"
            snap_zip = root / "snap.zip"

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(_dummy_entry(1, "Old Track"), "pillows_get", 10.0, [(1, 1)])
                db.build_fast_index()

            with FingerprintDB(snap_db_path) as sdb:
                sdb.upsert_indexed_track(_dummy_entry(1, "Snap Track A"), "pillows_get", 10.0, [(2, 1)])
                sdb.upsert_indexed_track(_dummy_entry(2, "Snap Track B"), "pillows_get", 10.0, [(3, 1)])
                sdb.export_snapshot(snap_zip)

            app = create_app(
                db_path=db_path, api_key="dbkey", enable_live_export_lookup=False
            )

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        # 1. HTML includes modal + Database tab
                        html = (await client.get("/")).text
                        self.assertIn('id="ack-modal"', html)
                        self.assertIn('id="tab-database"', html)
                        self.assertIn('id="view-database"', html)

                        # 2. Invalid archive rejected with 400 and leaves live DB intact
                        r_bad = await client.post(
                            "/api/database/import",
                            headers={"X-API-Key": "dbkey"},
                            files={"file": ("bad.zip", b"not a real zip", "application/zip")},
                        )
                        self.assertEqual(r_bad.status_code, 400)
                        h_before = (await client.get("/health")).json()
                        self.assertEqual(h_before["indexed_clips"], 1)

                        # 3. Valid .zip snapshot hot-swaps DB and updates /health
                        r_imp = await client.post(
                            "/api/database/import",
                            headers={"X-API-Key": "dbkey"},
                            files={"file": ("snap.zip", snap_zip.read_bytes(), "application/zip")},
                        )
                        self.assertEqual(r_imp.status_code, 200)
                        self.assertEqual(r_imp.json()["stats"]["indexed_clips"], 2)
                        h_after = (await client.get("/health")).json()
                        self.assertEqual(h_after["indexed_clips"], 2)

                        # 4. Tracker catalog search (auth + in_db flag)
                        self.assertEqual(
                            (await client.get("/api/tracker/entries?q=missing")).status_code,
                            401,
                        )
                        with (
                            mock.patch(
                                "yeat_fp.server.fetch_all_released_yeat_rows",
                                new=mock.AsyncMock(return_value=[rel_entry]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                                new=mock.AsyncMock(return_value=[unrel_entry, unavail_entry]),
                            ),
                        ):
                            rt = await client.get(
                                "/api/tracker/entries?q=missing",
                                headers={"X-API-Key": "dbkey"},
                            )
                            self.assertEqual(rt.status_code, 200)
                            res = rt.json()["results"]
                            self.assertEqual(len(res), 1)
                            self.assertEqual(res[0]["name"], "Missing Unreleased Song")
                            self.assertFalse(res[0]["in_db"])

                            # 5. Add custom audio file to Released and Unreleased tracker entries
                            ra1 = await client.post(
                                "/api/database/add-track",
                                headers={"X-API-Key": "dbkey"},
                                data={"sheet_tab": "Released", "sheet_row": "55", "replace_existing": "true"},
                                files={"file": ("rel.wav", rel_wav, "audio/wav")},
                            )
                            self.assertEqual(ra1.status_code, 200, ra1.text)
                            self.assertGreater(ra1.json()["landmarks_added"], 0)

                            ra2 = await client.post(
                                "/api/database/add-track",
                                headers={"X-API-Key": "dbkey"},
                                data={"sheet_tab": "Unreleased", "sheet_row": "99", "replace_existing": "true"},
                                files={"file": ("unrel.wav", unrel_wav, "audio/wav")},
                            )
                            self.assertEqual(ra2.status_code, 200, ra2.text)

                            # Confirm adding a file to an unavailable row is rejected with 422
                            ra_unavail = await client.post(
                                "/api/database/add-track",
                                headers={"X-API-Key": "dbkey"},
                                data={"sheet_tab": "Unreleased", "sheet_row": "100"},
                                files={"file": ("unavail.wav", unrel_wav, "audio/wav")},
                            )
                            self.assertEqual(ra_unavail.status_code, 422)

                            # Confirm adding a file to an already-in-DB row is rejected with 409
                            ra_dup = await client.post(
                                "/api/database/add-track",
                                headers={"X-API-Key": "dbkey"},
                                data={"sheet_tab": "Released", "sheet_row": "55"},
                                files={"file": ("dup.wav", rel_wav, "audio/wav")},
                            )
                            self.assertEqual(ra_dup.status_code, 409)

                            # Confirm tracker search now reports in_db=True
                            rt2 = await client.get(
                                "/api/tracker/entries?q=missing",
                                headers={"X-API-Key": "dbkey"},
                            )
                            self.assertTrue(rt2.json()["results"][0]["in_db"])

                            # Confirm both newly added files are immediately identifiable via /identify
                            ri_rel = await client.post(
                                "/identify",
                                headers={"X-API-Key": "dbkey"},
                                files={"file": ("q_rel.wav", _pcm_to_wav_bytes(song_rel[1 * SAMPLE_RATE : 9 * SAMPLE_RATE]), "audio/wav")},
                            )
                            self.assertEqual(ri_rel.status_code, 200)
                            self.assertTrue(ri_rel.json()["matched"])
                            self.assertEqual(ri_rel.json()["best"]["name"], "Released Test Track")

                            ri_unrel = await client.post(
                                "/identify",
                                headers={"X-API-Key": "dbkey"},
                                files={"file": ("q_unrel.wav", _pcm_to_wav_bytes(song_unrel[1 * SAMPLE_RATE : 9 * SAMPLE_RATE]), "audio/wav")},
                            )
                            self.assertEqual(ri_unrel.status_code, 200)
                            self.assertTrue(ri_unrel.json()["matched"])
                            self.assertEqual(ri_unrel.json()["best"]["name"], "Missing Unreleased Song")

            asyncio.run(_run())

    def test_grouped_search_in_db_status_and_fetch_track(self) -> None:
        from unittest import mock
        from yeat_fp.downloader import DownloadResult
        from yeat_fp.sheet import TrackEntry

        song_fetch = _make_song(seed=505, duration_sec=12.0)
        fetch_wav = _pcm_to_wav_bytes(song_fetch)
        pid1 = "1" * 32
        pid2 = "2" * 32
        pid_fetch = "3" * 32

        indexed_a = _dummy_entry(20, "Multi Snippet")
        indexed_a.source_key = f"pillows:{pid1}"
        indexed_a.primary_url = f"https://pillows.su/f/{pid1}"
        indexed_a.group_key = f"song:pillows:{pid1}"
        indexed_a.link_index = 1
        indexed_a.link_count = 2
        indexed_a.all_urls = [f"https://pillows.su/f/{pid1}", f"https://pillows.su/f/{pid2}"]

        indexed_b = _dummy_entry(20, "Multi Snippet")
        indexed_b.source_key = f"pillows:{pid2}"
        indexed_b.primary_url = f"https://pillows.su/f/{pid2}"
        indexed_b.group_key = f"song:pillows:{pid1}"
        indexed_b.link_index = 2
        indexed_b.link_count = 2
        indexed_b.all_urls = list(indexed_a.all_urls)

        fetchable_entry = TrackEntry(
            source_key="unreleased:row:77",
            sheet_row=77,
            era="ADL [V2]",
            name="Snippet Fetchable",
            full_name_cell="Snippet Fetchable\n(prod. Synthetic)",
            notes="Has pillows link.",
            track_length="0:12",
            file_date="",
            first_preview="",
            leak_date="Dec 20, 2026",
            og_file_leak_date="N/A",
            track_type="Unknown",
            available_length="Snippet",
            quality="High Quality",
            primary_url=f"https://pillows.su/f/{pid_fetch}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{pid_fetch}"],
        )
        unlinked_entry = TrackEntry(
            source_key="unreleased:row:78",
            sheet_row=78,
            era="ADL [V2]",
            name="Snippet Unlinked",
            full_name_cell="Snippet Unlinked",
            notes="No link.",
            track_length="",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="Unknown",
            available_length="Confirmed",
            quality="Not Available",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "grouped_search.db"
            dl_wav = root / "fetched.wav"
            dl_wav.write_bytes(fetch_wav)

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(indexed_a, "pillows_get", 12.0, [(10, 1)])
                db.upsert_indexed_track(indexed_b, "pillows_get", 8.0, [(11, 1)])
                db.build_fast_index()

            app = create_app(
                db_path=db_path, api_key="skey", enable_live_export_lookup=False
            )

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        # Check modal Discord button & tracker link buttons
                        html = (await client.get("/")).text
                        self.assertIn("https://discord.gg/twizz", html)
                        self.assertIn("modal-links", html)

                        with (
                            mock.patch(
                                "yeat_fp.server.fetch_all_released_yeat_rows",
                                new=mock.AsyncMock(return_value=[]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                                new=mock.AsyncMock(return_value=[fetchable_entry, unlinked_entry]),
                            ),
                        ):
                            # Force catalog warm-up via db_status=not_in_db
                            r_missing = await client.get(
                                "/api/search?q=snippet&db_status=not_in_db",
                                headers={"X-API-Key": "skey"},
                            )
                            self.assertEqual(r_missing.status_code, 200)
                            miss = {x["name"]: x for x in r_missing.json()["results"]}
                            self.assertEqual(set(miss.keys()), {"Snippet Fetchable"})
                            self.assertFalse(miss["Snippet Fetchable"]["in_db"])
                            self.assertEqual(miss["Snippet Fetchable"]["db_state"], "not_in_db")
                            self.assertTrue(miss["Snippet Fetchable"]["can_fetch"])

                            # Confirmed / Not Available entry lives under db_status=unavailable
                            r_unavail = await client.get(
                                "/api/search?q=snippet&db_status=unavailable",
                                headers={"X-API-Key": "skey"},
                            )
                            self.assertEqual(r_unavail.status_code, 200)
                            unav = {x["name"]: x for x in r_unavail.json()["results"]}
                            self.assertEqual(set(unav.keys()), {"Snippet Unlinked"})
                            self.assertEqual(unav["Snippet Unlinked"]["db_state"], "unavailable")
                            self.assertFalse(unav["Snippet Unlinked"]["in_db"])
                            self.assertFalse(unav["Snippet Unlinked"]["can_fetch"])

                            # All status collapses the 2 indexed clips of Multi Snippet into 1 row
                            r_all = await client.get(
                                "/api/search?q=snippet&db_status=all",
                                headers={"X-API-Key": "skey"},
                            )
                            self.assertEqual(r_all.status_code, 200)
                            by_name = {x["name"]: x for x in r_all.json()["results"]}
                            self.assertEqual(len(by_name), 3)
                            self.assertTrue(by_name["Multi Snippet"]["in_db"])
                            self.assertEqual(by_name["Multi Snippet"]["clip_count"], 2)
                            self.assertEqual(len(by_name["Multi Snippet"]["parsed"]["clips"]), 2)

                            # In DB filter only returns Multi Snippet
                            r_in = await client.get(
                                "/api/search?q=snippet&db_status=in_db",
                                headers={"X-API-Key": "skey"},
                            )
                            self.assertEqual([x["name"] for x in r_in.json()["results"]], ["Multi Snippet"])

                            # fetch-track rejects unlinked entry with 422
                            r_unlinked = await client.post(
                                "/api/database/fetch-track",
                                headers={"X-API-Key": "skey"},
                                data={"sheet_tab": "Unreleased", "sheet_row": "78"},
                            )
                            self.assertEqual(r_unlinked.status_code, 422)

                            # fetch-track downloads & indexes fetchable entry
                            async def _fake_dl(entry, client, **kwargs):
                                return DownloadResult(audio_path=dl_wav, source_used="pillows_get", is_temp=False)

                            with mock.patch("yeat_fp.server.download_track_audio", side_effect=_fake_dl):
                                r_fetch = await client.post(
                                    "/api/database/fetch-track",
                                    headers={"X-API-Key": "skey"},
                                    data={"sheet_tab": "Unreleased", "sheet_row": "77"},
                                )
                            self.assertEqual(r_fetch.status_code, 200, r_fetch.text)
                            self.assertEqual(r_fetch.json()["clips_added"], 1)
                            self.assertTrue(r_fetch.json()["track"]["in_db"])

                            r_in2 = await client.get(
                                "/api/search?q=fetchable&db_status=in_db",
                                headers={"X-API-Key": "skey"},
                            )
                            self.assertEqual([x["name"] for x in r_in2.json()["results"]], ["Snippet Fetchable"])

            asyncio.run(_run())

    def test_unavailable_states_bidirectional_links_and_discord_urls(self) -> None:
        from unittest import mock
        from yeat_fp.downloader import (
            DownloadError,
            _guess_extension,
            download_url_to_pcm,
            normalize_input_url,
        )
        from yeat_fp.sheet import SheetParseResult, TrackEntry

        on1_pid = "667fb9a15148467cc6c085a9d5c4ae1a"
        confirmed_pid = "a" * 32

        on1_rel = TrackEntry(
            source_key=f"pillows:{on1_pid}",
            sheet_row=711,
            era="LYFESTYLE",
            name="ON 1",
            full_name_cell="ON 1\n(prod. Synthetic, sharkboy, xbrvdy & Primo)",
            notes="Track 13 on LYFESTYLE.",
            track_length="3:05",
            file_date="Oct 18, 2024",
            first_preview="",
            leak_date="Oct 18, 2024",
            og_file_leak_date="N/A",
            track_type="Album Track",
            available_length="Released",
            quality="Yes",
            primary_url=f"https://pillows.su/f/{on1_pid}",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:on1test",
            all_urls=[f"https://pillows.su/f/{on1_pid}"],
        )
        on1_v4 = TrackEntry(
            source_key="unreleased:row:1915",
            sheet_row=1915,
            era="LYFESTYLE [V2]",
            name="On 1 [V4]",
            full_name_cell="On 1 [V4]\n(prod. Synthetic, sharkboy, xbrvdy & Primo)",
            notes='Final master file for "ON 1" on LYFESTYLE.',
            track_length="3:05",
            file_date="Aug 31, 2024",
            first_preview="",
            leak_date="Dec 1, 2024",
            og_file_leak_date="Dec 1, 2024",
            track_type="Master",
            available_length="Full",
            quality="Lossless",
            primary_url=f"https://pillows.su/f/{on1_pid}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{on1_pid}"],
        )
        on1_v1 = TrackEntry(
            source_key="unreleased:row:1827",
            sheet_row=1827,
            era="LYFESTYLE [V2]",
            name="On 1 [V1]",
            full_name_cell="On 1 [V1]\n(prod. Synthetic, sharkboy, xbrvdy & Primo)",
            notes="Original version.",
            track_length="3:05",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="OG",
            available_length="Confirmed",
            quality="Not Available",
            primary_url=f"https://pillows.su/f/{confirmed_pid}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{confirmed_pid}"],
        )
        bandaid_rel = TrackEntry(
            source_key="ytdlp:bandaidrel",
            sheet_row=64,
            era="Deep Blue $trips",
            name="thelocaltrash - Bandaid",
            full_name_cell="thelocaltrash - Bandaid\n(feat. 2kthagoon & Yeat)\n(prod. Ric & thelocaltrash)",
            notes="Released on streaming.",
            track_length="2:36",
            file_date="Jul 12, 2018",
            first_preview="",
            leak_date="Sep 6, 2021",
            og_file_leak_date="N/A",
            track_type="Single",
            available_length="Released",
            quality="Yes",
            primary_url="https://open.spotify.com/track/bandaid",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:bandaid",
            all_urls=["https://open.spotify.com/track/bandaid"],
        )
        bandaid_unrel = TrackEntry(
            source_key="unreleased:row:143",
            sheet_row=143,
            era="Slime In Da City",
            name="2kthagoon & Yeat - Bandaid",
            full_name_cell="2kthagoon & Yeat - Bandaid\n(prod. Ric & thelocaltrash)",
            notes='OG file for "Bandaid" by thelocaltrash.',
            track_length="2:36",
            file_date="",
            first_preview="",
            leak_date="Sep 6, 2025",
            og_file_leak_date="N/A",
            track_type="OG File",
            available_length="Confirmed",
            quality="Not Available",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[],
        )
        noise_note_entry = TrackEntry(
            source_key="unreleased:row:9",
            sheet_row=9,
            era="1500",
            name="Transitions",
            full_name_cell="Transitions",
            notes="Previewed on Instagram live part 1.",
            track_length="2:00",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="Throwaway",
            available_length="OG File",
            quality="CD Quality",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[],
        )
        rumored_entry = TrackEntry(
            source_key="unreleased:row:12",
            sheet_row=12,
            era="1500",
            name="Rumored Song",
            full_name_cell="Rumored Song",
            notes="Rumored track.",
            track_length="",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="Unknown",
            available_length="Rumored",
            quality="Not Available",
            primary_url="",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[],
        )
        lost_rel = TrackEntry(
            source_key="released:row:15",
            sheet_row=15,
            era="Deep Blue $trips",
            name="Lost Track",
            full_name_cell="Lost Track",
            notes="Deleted SoundCloud release.",
            track_length="2:00",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="Single",
            available_length="Released",
            quality="Lost",
            primary_url="https://soundcloud.com/lilyeat/lost",
            sheet_tab="Released",
            sheet_gid="1617341558",
            all_urls=["https://soundcloud.com/lilyeat/lost"],
        )

        # URL normalization & MIME extension checks
        self.assertEqual(
            normalize_input_url("<https://cdn.discordapp.com/attachments/1/2/clip.mov?ex=1&>"),
            "https://cdn.discordapp.com/attachments/1/2/clip.mov?ex=1&",
        )
        self.assertEqual(
            normalize_input_url("[clip](https://www.dropbox.com/s/abc/song.mp3?dl=0)"),
            "https://www.dropbox.com/s/abc/song.mp3?dl=1",
        )
        self.assertEqual(
            normalize_input_url("https://drive.google.com/file/d/1AbC_dEf23/view?usp=sharing"),
            "https://drive.google.com/uc?export=download&id=1AbC_dEf23",
        )
        self.assertEqual(_guess_extension("video/quicktime", "https://cdn.discordapp.com/clip"), ".mov")

        # Expired Discord CDN 404 raises DownloadError without calling yt-dlp
        with (
            mock.patch(
                "yeat_fp.downloader._stream_to_file",
                new=mock.AsyncMock(side_effect=DownloadError("HTTP 404 from https://cdn.discordapp.com/clip.mov")),
            ),
            mock.patch("yeat_fp.downloader._download_with_ytdlp") as mock_ytdlp,
        ):
            with self.assertRaises(DownloadError) as ctx:
                asyncio.run(
                    download_url_to_pcm("https://cdn.discordapp.com/attachments/1/2/clip.mov")
                )
            self.assertIn("expired", str(ctx.exception).lower())
            mock_ytdlp.assert_not_called()

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "links_test.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(on1_rel, "pillows_get", 184.0, [(1, 1)])
                db.upsert_indexed_track(bandaid_rel, "ytdlp", 156.0, [(2, 1)])
                on1_id = db.search_tracks("ON 1")[0]["id"]

            app = create_app(db_path=db_path, api_key="lk", enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        fake_exports = SheetParseResult(
                            entries=[],
                            excluded_non_yeat=[],
                            skipped_no_link=[],
                            total_matching_length=1,
                            released_exports=[on1_v4],
                        )
                        with (
                            mock.patch(
                                "yeat_fp.server.fetch_all_released_yeat_rows",
                                new=mock.AsyncMock(return_value=[on1_rel, bandaid_rel, lost_rel]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                                new=mock.AsyncMock(
                                    return_value=[on1_v4, on1_v1, bandaid_unrel, noise_note_entry, rumored_entry]
                                ),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_unreleased_tracks",
                                new=mock.AsyncMock(return_value=fake_exports),
                            ),
                        ):
                            await app.state.refresh_leaked_masters()
                            # Warm mocked catalog (enable_live_export_lookup=False keeps tests offline by default)
                            await client.get(
                                "/api/search?q=on+1&db_status=unavailable",
                                headers={"X-API-Key": "lk"},
                            )

                            # Search "on 1": no noise match from "on ... 1" in notes
                            r_on1 = await client.get(
                                "/api/search?q=on+1&db_status=all",
                                headers={"X-API-Key": "lk"},
                            )
                            self.assertEqual(r_on1.status_code, 200)
                            items = {(x["sheet_tab"], x["sheet_row"]): x for x in r_on1.json()["results"]}
                            self.assertNotIn(("Unreleased", 9), items)
                            self.assertEqual(items[("Released", 711)]["db_state"], "in_db")
                            self.assertEqual(items[("Unreleased", 1915)]["db_state"], "linked_in_db")
                            self.assertTrue(items[("Unreleased", 1915)]["in_db"])
                            self.assertFalse(items[("Unreleased", 1915)]["can_fetch"])
                            self.assertEqual(items[("Unreleased", 1915)]["linked_track_id"], on1_id)
                            self.assertEqual(
                                items[("Unreleased", 1915)]["parsed"]["linked_release"]["sheet_row"], 711
                            )
                            self.assertEqual(items[("Unreleased", 1827)]["db_state"], "unavailable")
                            self.assertFalse(items[("Unreleased", 1827)]["can_fetch"])

                            # ON 1 detail surfaces On 1 [V4] Master · Lossless & related_unreleased
                            r_det = await client.get(
                                f"/api/tracks/{on1_id}", headers={"X-API-Key": "lk"}
                            )
                            self.assertEqual(r_det.status_code, 200)
                            det = r_det.json()
                            self.assertTrue(det["parsed"]["leaked_master"]["same_audio"])
                            self.assertEqual(det["parsed"]["download_label"], "Master · Lossless")
                            rel_unrel = det["parsed"]["related_unreleased"]
                            # OG-type Unreleased row #1827 shows in Related Unreleased Versions as
                            # a display-only alt_version link (never exact_audio / Audio Source).
                            self.assertEqual([x["sheet_row"] for x in rel_unrel], [1915, 1827])
                            self.assertTrue(rel_unrel[0]["exact_audio"])
                            self.assertFalse(rel_unrel[1]["exact_audio"])
                            self.assertEqual(rel_unrel[1]["relation"], "alt_version")
                            self.assertEqual(rel_unrel[1]["db_state"], "unavailable")

                            # /api/tracker/entry returns On 1 [V4] linked to ON 1
                            r_ent = await client.get(
                                "/api/tracker/entry?tab=Unreleased&row=1915",
                                headers={"X-API-Key": "lk"},
                            )
                            self.assertEqual(r_ent.status_code, 200)
                            self.assertEqual(r_ent.json()["db_state"], "linked_in_db")
                            self.assertEqual(r_ent.json()["linked_track_id"], on1_id)
                            self.assertTrue(r_ent.json()["parsed"]["downloadable"])

                            # Collaborator cross-match links Bandaid Unreleased -> Released
                            r_band = await client.get(
                                "/api/search?q=bandaid&db_status=all",
                                headers={"X-API-Key": "lk"},
                            )
                            b_map = {(x["sheet_tab"], x["sheet_row"]): x for x in r_band.json()["results"]}
                            self.assertEqual(b_map[("Unreleased", 143)]["db_state"], "unavailable")
                            self.assertEqual(
                                b_map[("Unreleased", 143)]["parsed"]["linked_release"]["sheet_row"], 64
                            )

                            # Rumored & Released Lost are unavailable (not in not_in_db)
                            r_lost = await client.get(
                                "/api/search?q=lost&db_status=not_in_db",
                                headers={"X-API-Key": "lk"},
                            )
                            self.assertEqual(r_lost.json()["results"], [])
                            r_rum = await client.get(
                                "/api/search?q=rumored&db_status=unavailable",
                                headers={"X-API-Key": "lk"},
                            )
                            self.assertEqual([x["sheet_row"] for x in r_rum.json()["results"]], [12])

                            # Guard fetch-track: 409 on promoted On 1 [V4], 422 on unavailable rows
                            r_409 = await client.post(
                                "/api/database/fetch-track",
                                headers={"X-API-Key": "lk"},
                                data={"sheet_tab": "Unreleased", "sheet_row": "1915"},
                            )
                            self.assertEqual(r_409.status_code, 409)
                            r_422 = await client.post(
                                "/api/database/fetch-track",
                                headers={"X-API-Key": "lk"},
                                data={"sheet_tab": "Unreleased", "sheet_row": "1827"},
                            )
                            self.assertEqual(r_422.status_code, 422)

            asyncio.run(_run())

    def test_recording_era_overlay_refresh_and_auto_sync_endpoints(self) -> None:
        from unittest import mock
        from yeat_fp.metadata import resolve_era_cover
        from yeat_fp.sheet import TrackEntry
        from yeat_fp.sync import SyncSummary

        glisten_old = TrackEntry(
            source_key="ytdlp:glisten609",
            sheet_row=609,
            era="2093",
            recording_era="Wake Up Call",
            name="Glisten - Backends",
            full_name_cell="Glisten - Backends\n(feat. Yeat)",
            notes="Single by Glisten.",
            track_length="1:57",
            file_date="Apr 10, 2023",
            first_preview="",
            leak_date="Apr 10, 2023",
            og_file_leak_date="N/A",
            track_type="Feature",
            available_length="Released",
            quality="No",
            primary_url="https://soundcloud.com/senseicay/glisten-x-yeat-backends",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:glisten609",
            all_urls=["https://soundcloud.com/senseicay/glisten-x-yeat-backends"],
        )
        glisten_live = TrackEntry(
            source_key="released:glisten609",
            sheet_row=609,
            era="2093",
            recording_era="I'm So Me",
            name="Glisten - Backends",
            full_name_cell="Glisten - Backends\n(feat. Yeat)",
            notes="Single by Glisten.",
            track_length="1:57",
            file_date="Apr 10, 2023",
            first_preview="",
            leak_date="Apr 10, 2023",
            og_file_leak_date="N/A",
            track_type="Feature",
            available_length="Released",
            quality="No",
            primary_url="https://soundcloud.com/senseicay/glisten-x-yeat-backends",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:glisten609",
            all_urls=["https://soundcloud.com/senseicay/glisten-x-yeat-backends"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "rec_era_sync.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(glisten_old, "ytdlp_yt_fallback", 118.0, [(1, 1)])
                gid = db.search_tracks("Backends")[0]["id"]
                self.assertEqual(db.search_tracks("wake up call")[0]["id"], gid)

            app = create_app(db_path=db_path, api_key="skey2", enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        html = (await client.get("/")).text
                        self.assertIn("Auto-Sync from Yeat Tracker", html)
                        self.assertIn('id="refresh-tracker-btn"', html)
                        self.assertNotIn('id="add-replace-existing"', html)

                        with (
                            mock.patch(
                                "yeat_fp.server.fetch_all_released_yeat_rows",
                                new=mock.AsyncMock(return_value=[glisten_live]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                                new=mock.AsyncMock(return_value=[]),
                            ),
                        ):
                            r_ref = await client.post(
                                "/api/tracker/refresh", headers={"X-API-Key": "skey2"}
                            )
                            self.assertEqual(r_ref.status_code, 200)

                            r_det = await client.get(
                                f"/api/tracks/{gid}", headers={"X-API-Key": "skey2"}
                            )
                            self.assertEqual(r_det.status_code, 200)
                            det = r_det.json()
                            self.assertEqual(det["recording_era"], "I'm So Me")
                            self.assertTrue(det["parsed"]["has_distinct_recording_era"])
                            self.assertEqual(
                                det["parsed"]["cover_url"], resolve_era_cover("2093")
                            )

                            # Searching the newly changed live Recording Era finds the DB track immediately
                            r_s = await client.get(
                                "/api/search?q=i'm+so+me", headers={"X-API-Key": "skey2"}
                            )
                            self.assertEqual(r_s.status_code, 200)
                            names = [x["name"] for x in r_s.json()["results"]]
                            self.assertIn("Glisten - Backends", names)

                        # Auto-sync toggle + start/status/cancel endpoints
                        r_tog = await client.post(
                            "/api/database/auto-sync",
                            headers={"X-API-Key": "skey2"},
                            data={"enabled": "true"},
                        )
                        self.assertEqual(r_tog.status_code, 200)
                        self.assertTrue(r_tog.json()["auto_sync_enabled"])

                        async def _fake_sync(**kwargs):
                            cb = kwargs.get("progress_cb")
                            if cb:
                                cb({"phase": "indexing", "processed": 1, "total": 1, "newly_indexed": 1})
                            return SyncSummary(
                                total_matching_length=1,
                                excluded_non_yeat=0,
                                skipped_no_link=0,
                                already_indexed=0,
                                newly_indexed=1,
                                failed=0,
                                skipped_previous_failures=0,
                                total_landmarks_added=10,
                            )

                        with mock.patch("yeat_fp.server.sync_sheet", side_effect=_fake_sync):
                            r_start = await client.post(
                                "/api/database/sync/start",
                                headers={"X-API-Key": "skey2"},
                                data={"retry_failed": "false"},
                            )
                            self.assertEqual(r_start.status_code, 200)
                            await asyncio.sleep(0.05)
                            r_stat = await client.get(
                                "/api/database/sync/status", headers={"X-API-Key": "skey2"}
                            )
                            self.assertEqual(r_stat.status_code, 200)
                            self.assertEqual(r_stat.json()["sync"]["status"], "done")
                            self.assertEqual(r_stat.json()["sync"]["newly_indexed"], 1)

                        r_cancel = await client.post(
                            "/api/database/sync/cancel", headers={"X-API-Key": "skey2"}
                        )
                        self.assertEqual(r_cancel.status_code, 200)

            asyncio.run(_run())

    def test_leaked_master_does_not_cross_attach_to_sibling_streaming_release(self) -> None:
        from unittest import mock
        from yeat_fp.sheet import SheetParseResult, TrackEntry

        rel_dig_pid = "3" * 32
        v2_master_pid = "f" * 32

        rel_p3 = TrackEntry(
            source_key=f"pillows:{rel_dig_pid}",
            sheet_row=680,
            era="2093 (P3)",
            recording_era="Lyfëstyle [V1]",
            name="Timë Passed [V1]",
            full_name_cell="Timë Passed [V1]",
            notes='OG Filename: time passed prod synthetic_MST I\nTrack 25 on 2093 (P3).',
            track_length="2:21",
            file_date="",
            first_preview="",
            leak_date="Feb 21, 2024",
            og_file_leak_date="N/A",
            track_type="Album Track",
            available_length="Released",
            quality="Digital",
            primary_url=f"https://pillows.su/f/{rel_dig_pid}",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:tp680",
            all_urls=[f"https://pillows.su/f/{rel_dig_pid}"],
        )
        rel_leakyz = TrackEntry(
            source_key="ytdlp:tp822",
            sheet_row=822,
            era="Luh Leakyz Vol. 1",
            recording_era="Lyfëstyle [V1]",
            name="Time Passëd [V2]",
            full_name_cell="Time Passëd [V2]",
            notes='Track 2 on Luh Leakyz Vol. 1. Originally released as track 25 on 2093 (P3).',
            track_length="2:21",
            file_date="",
            first_preview="",
            leak_date="Oct 23, 2026",
            og_file_leak_date="N/A",
            track_type="Mixtape Track",
            available_length="Released",
            quality="Yes",
            primary_url="https://soundcloud.com/lilyeat/time-passed",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:tp822",
            all_urls=[
                "https://open.spotify.com/track/tp822",
                "https://soundcloud.com/lilyeat/time-passed",
            ],
        )
        unrel_master = TrackEntry(
            source_key=f"pillows:{v2_master_pid}",
            sheet_row=1724,
            era="2093",
            name="time passed [V2]",
            full_name_cell="time passed [V2]",
            notes='OG Filename: time passed prod synthetic_MST I\nFinal master for track 25 on 2093 (P3), "Timë Passed."',
            track_length="2:21",
            file_date="",
            first_preview="",
            leak_date="Apr 9, 2026",
            og_file_leak_date="Apr 9, 2026",
            track_type="Master",
            available_length="OG File",
            quality="Lossless",
            primary_url=f"https://pillows.su/f/{v2_master_pid}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            group_key="song:unrel:tp1724",
            all_urls=[f"https://pillows.su/f/{v2_master_pid}"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "sibling_lm.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(rel_p3, "pillows_get", 141.8, [(1, 1)])
                db.upsert_indexed_track(rel_leakyz, "ytdlp_yt_fallback", 141.7, [(2, 2)])
                p3_id = int(db.conn.execute("SELECT id FROM tracks WHERE sheet_row=680").fetchone()["id"])
                lz_id = int(db.conn.execute("SELECT id FROM tracks WHERE sheet_row=822").fetchone()["id"])

            app = create_app(db_path=db_path, api_key="skey3", enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        fake_sheet = SheetParseResult(
                            entries=[],
                            excluded_non_yeat=0,
                            skipped_no_link=0,
                            total_matching_length=1,
                            released_exports=[unrel_master],
                        )
                        with mock.patch(
                            "yeat_fp.server.fetch_unreleased_tracks",
                            new=mock.AsyncMock(return_value=fake_sheet),
                        ):
                            resolved = await app.state.refresh_leaked_masters()
                        self.assertNotIn(lz_id, resolved)
                        self.assertNotIn(p3_id, resolved)

                        r_lz = await client.get(f"/api/tracks/{lz_id}", headers={"X-API-Key": "skey3"})
                        self.assertEqual(r_lz.status_code, 200)
                        self.assertIsNone(r_lz.json()["parsed"]["leaked_master"])
                        self.assertFalse(r_lz.json()["parsed"]["downloadable"])

            asyncio.run(_run())

    def test_unreleased_cell_notes_exposed_on_tracks_and_tracker_entry(self) -> None:
        from unittest import mock
        from yeat_fp.sheet import SheetParseResult, TrackEntry

        pid_in = "a" * 32
        pid_out = "b" * 32
        pid_master = "c" * 32

        u_indexed = TrackEntry(
            source_key=f"pillows:{pid_in}",
            sheet_row=1256,
            era="Up 2 Më [V1]",
            name="Indexed OG",
            full_name_cell="Indexed OG",
            notes="Indexed note.",
            track_length="2:00",
            file_date="",
            first_preview="",
            leak_date="2025",
            og_file_leak_date="2025",
            track_type="Throwaway",
            available_length="OG File",
            quality="CD Quality",
            primary_url=f"https://pillows.su/f/{pid_in}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{pid_in}"],
        )
        u_unindexed = TrackEntry(
            source_key=f"pillows:{pid_out}",
            sheet_row=1190,
            era="Up 2 Më [V1]",
            name="Catalog Only OG",
            full_name_cell="Catalog Only OG",
            notes="Unindexed note.",
            track_length="2:00",
            file_date="",
            first_preview="",
            leak_date="2025",
            og_file_leak_date="2025",
            track_type="Throwaway",
            available_length="OG File",
            quality="CD Quality",
            primary_url=f"https://pillows.su/f/{pid_out}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{pid_out}"],
        )
        u_master = TrackEntry(
            source_key=f"pillows:{pid_master}",
            sheet_row=2231,
            era="COCOON",
            name="Drake & Yeat - MISS MY DOG [V3]",
            full_name_cell="Drake & Yeat - MISS MY DOG [V3]",
            notes='Master file for track 3 on COCOON, "MISS MY DAWG."',
            track_length="3:07",
            file_date="",
            first_preview="",
            leak_date="2026",
            og_file_leak_date="2026",
            track_type="Master",
            available_length="OG File",
            quality="Lossless",
            primary_url=f"https://pillows.su/f/{pid_master}",
            sheet_tab="Unreleased",
            sheet_gid="1241081326",
            all_urls=[f"https://pillows.su/f/{pid_master}"],
        )
        rel_song = TrackEntry(
            source_key=f"pillows:{pid_master}",
            sheet_row=815,
            era="COCOON",
            recording_era="COCOON",
            name="MISS MY DAWG",
            full_name_cell="MISS MY DAWG",
            notes="Track 3 on COCOON.",
            track_length="3:07",
            file_date="",
            first_preview="",
            leak_date="2026",
            og_file_leak_date="N/A",
            track_type="EP Track",
            available_length="Released",
            quality="Yes",
            primary_url=f"https://pillows.su/f/{pid_master}",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key="song:released:mmd815",
            all_urls=[f"https://pillows.su/f/{pid_master}"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cell_notes.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(u_indexed, "pillows_get", 120.0, [(1, 1)])
                db.upsert_indexed_track(rel_song, "pillows_get", 187.0, [(2, 2)])
                db.set_unreleased_cell_notes(
                    {
                        "K": {
                            1256: "Properties\nCodec: MPEG-1 Audio Layer III\nBitrate: 160 kbps\nSample Rate: 44100 Hz",
                            1190: "Properties\nCodec: MPEG-4 AAC\nBitrate: 256 kbps",
                            2231: "Properties\nCodec: PCM\nSample Rate: 48000 Hz",
                        },
                        "E": {
                            2231: "DateTimeOriginal: 2026:07:01 10:00:00",
                        },
                    }
                )
                uid = int(db.conn.execute("SELECT id FROM tracks WHERE sheet_row=1256").fetchone()["id"])
                rid = int(db.conn.execute("SELECT id FROM tracks WHERE sheet_row=815").fetchone()["id"])

            app = create_app(db_path=db_path, api_key="cnkey", enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        r_u = await client.get(f"/api/tracks/{uid}", headers={"X-API-Key": "cnkey"})
                        self.assertEqual(r_u.status_code, 200)
                        props_u = r_u.json()["parsed"]["file_properties"]
                        self.assertEqual(props_u[0], {"label": "Codec", "value": "MPEG-1 Audio Layer III"})
                        self.assertEqual(props_u[1], {"label": "Bitrate", "value": "160 kbps"})

                        with (
                            mock.patch(
                                "yeat_fp.server.fetch_all_released_yeat_rows",
                                new=mock.AsyncMock(return_value=[rel_song]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                                new=mock.AsyncMock(return_value=[u_indexed, u_unindexed, u_master]),
                            ),
                            mock.patch(
                                "yeat_fp.server.fetch_unreleased_tracks",
                                new=mock.AsyncMock(
                                    return_value=SheetParseResult([], [], [], 1, [u_master])
                                ),
                            ),
                        ):
                            r_cat = await client.get(
                                "/api/tracker/entry?tab=Unreleased&row=1190",
                                headers={"X-API-Key": "cnkey"},
                            )
                            self.assertEqual(r_cat.status_code, 200)
                            self.assertEqual(
                                r_cat.json()["parsed"]["file_properties"],
                                [
                                    {"label": "Codec", "value": "MPEG-4 AAC"},
                                    {"label": "Bitrate", "value": "256 kbps"},
                                ],
                            )

                            await app.state.refresh_leaked_masters()
                            r_rel = await client.get(f"/api/tracks/{rid}", headers={"X-API-Key": "cnkey"})
                            self.assertEqual(r_rel.status_code, 200)
                            self.assertEqual(
                                r_rel.json()["parsed"]["file_properties"],
                                [
                                    {"label": "Codec", "value": "PCM"},
                                    {"label": "Sample Rate", "value": "48000 Hz"},
                                ],
                            )
                            self.assertEqual(
                                r_rel.json()["parsed"]["file_date_properties"],
                                [{"label": "DateTimeOriginal", "value": "2026:07:01 10:00:00"}],
                            )

            asyncio.run(_run())

    def test_app_update_endpoints_and_auth(self) -> None:
        from unittest import mock
        from yeat_fp.updater import UpdateResult, UpdateStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "upd.db"
            with FingerprintDB(db_path):
                pass
            app = create_app(
                db_path=db_path, api_key="upd-key", enable_live_export_lookup=False
            )
            fake_status = UpdateStatus(
                is_git_repo=True,
                git_available=True,
                branch="main",
                upstream="origin/main",
                current_commit="aaa1111",
                remote_commit="bbb2222",
                commits_behind=2,
                behind_subjects=["feat: one", "fix: two"],
                update_available=True,
                can_auto_update=True,
            )
            fake_result = UpdateResult(
                updated=True,
                old_commit="aaa1111",
                new_commit="bbb2222",
                changed_files=["yeat_fp/server.py"],
                restart_required=True,
                message="Updated repo: aaa1111 -> bbb2222 (2 commits)",
            )

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        self.assertEqual(
                            (await client.get("/api/app/update-status")).status_code,
                            401,
                        )
                        self.assertEqual(
                            (await client.post("/api/app/update")).status_code,
                            401,
                        )
                        with (
                            mock.patch(
                                "yeat_fp.server.check_for_updates",
                                return_value=fake_status,
                            ) as m_check,
                            mock.patch(
                                "yeat_fp.server.apply_update",
                                return_value=fake_result,
                            ) as m_apply,
                        ):
                            rs = await client.get(
                                "/api/app/update-status",
                                headers={"X-API-Key": "upd-key"},
                            )
                            self.assertEqual(rs.status_code, 200)
                            sdata = rs.json()
                            self.assertTrue(sdata["update_available"])
                            self.assertEqual(sdata["commits_behind"], 2)
                            rs2 = await client.get(
                                "/api/app/update-status",
                                headers={"X-API-Key": "upd-key"},
                            )
                            self.assertEqual(rs2.status_code, 200)
                            self.assertEqual(m_check.call_count, 1)

                            ru = await client.post(
                                "/api/app/update",
                                headers={"X-API-Key": "upd-key"},
                            )
                            self.assertEqual(ru.status_code, 200)
                            self.assertTrue(ru.json()["updated"])
                            self.assertTrue(ru.json()["restart_required"])
                            self.assertEqual(m_apply.call_count, 1)

            asyncio.run(_run())

    def test_url_embed_and_preview_url_endpoints(self) -> None:
        from unittest import mock
        from yeat_fp.downloader import DownloadError
        from yeat_fp.embeds import resolve_url_embed

        class _FakeResp:
            def __init__(self, status_code: int, json_data=None, url: str = "") -> None:
                self.status_code = status_code
                self._json = json_data
                self.url = url

            def json(self):
                return self._json

        async def _check_resolver() -> None:
            # 1. YouTube watch, youtu.be with start_sec, and shorts
            yt_client = mock.MagicMock()
            yt_client.get = mock.AsyncMock(
                return_value=_FakeResp(
                    200, {"title": "Yeat - Poppin", "author_name": "Lyrical Lemonade"}
                )
            )
            r_yt = await resolve_url_embed("https://youtu.be/bHDWrnlIqfQ", start_sec=42, client=yt_client)
            self.assertTrue(r_yt["embeddable"])
            self.assertEqual(r_yt["provider"], "YouTube")
            self.assertEqual(r_yt["kind"], "iframe")
            self.assertEqual(r_yt["aspect"], "16:9")
            self.assertIn("https://www.youtube-nocookie.com/embed/bHDWrnlIqfQ?rel=0&start=42", r_yt["embed_url"])
            self.assertEqual(r_yt["title"], "Yeat - Poppin")
            self.assertEqual(r_yt["author"], "Lyrical Lemonade")

            r_yt_watch = await resolve_url_embed("https://www.youtube.com/watch?v=bHDWrnlIqfQ", client=yt_client)
            self.assertEqual(r_yt_watch["embed_url"], "https://www.youtube-nocookie.com/embed/bHDWrnlIqfQ?rel=0")

            r_yt_short = await resolve_url_embed("https://www.youtube.com/shorts/bHDWrnlIqfQ", client=yt_client)
            self.assertEqual(r_yt_short["provider"], "YouTube Shorts")
            self.assertEqual(r_yt_short["aspect"], "9:16")

            # 2. SoundCloud private /s-... link preserves secret_token and applies #8901b9 theme
            sc_html = (
                '<iframe src="https://w.soundcloud.com/player/?visual=true'
                '&url=https%3A%2F%2Fapi.soundcloud.com%2Ftracks%2F1029090379'
                '&show_artwork=true&secret_token=s-0EZH8xyMKP6"></iframe>'
            )
            sc_client = mock.MagicMock()
            sc_client.get = mock.AsyncMock(
                return_value=_FakeResp(
                    200, {"title": "Jus Wokeup At 7", "author_name": "Yeat", "html": sc_html}
                )
            )
            sc_url = "https://soundcloud.com/lilyeat/jus-wokeup-at-7-n-boot-up-freestyle-prod-pinkgrillz-x-3rdup/s-0EZH8xyMKP6"
            r_sc = await resolve_url_embed(sc_url, client=sc_client)
            self.assertTrue(r_sc["embeddable"])
            self.assertEqual(r_sc["provider"], "SoundCloud")
            self.assertEqual(r_sc["aspect"], "audio")
            self.assertIn("secret_token=s-0EZH8xyMKP6", r_sc["embed_url"])
            self.assertIn("visual=false", r_sc["embed_url"])
            self.assertIn("color=%238901b9", r_sc["embed_url"])
            self.assertIn("auto_play=false", r_sc["embed_url"])

            # 3. Short-link redirect expansion for on.soundcloud.com and vm.tiktok.com
            sc_short_client = mock.MagicMock()
            sc_short_client.head = mock.AsyncMock(
                return_value=_FakeResp(200, url="https://soundcloud.com/lilyeat/talk")
            )
            sc_short_client.get = mock.AsyncMock(return_value=_FakeResp(404))
            r_sc_short = await resolve_url_embed("https://on.soundcloud.com/abc123", client=sc_short_client)
            self.assertTrue(r_sc_short["embeddable"])
            self.assertEqual(r_sc_short["provider"], "SoundCloud")
            self.assertIn("w.soundcloud.com/player/", r_sc_short["embed_url"])

            tt_short_client = mock.MagicMock()
            tt_short_client.head = mock.AsyncMock(
                return_value=_FakeResp(200, url="https://www.tiktok.com/@yeat/video/7400000000000000001")
            )
            tt_short_client.get = mock.AsyncMock(
                return_value=_FakeResp(200, {"title": "snippet", "author_name": "yeat"})
            )
            r_tt_short = await resolve_url_embed("https://vm.tiktok.com/ZMtest/", client=tt_short_client)
            self.assertTrue(r_tt_short["embeddable"])
            self.assertEqual(r_tt_short["provider"], "TikTok")
            self.assertEqual(r_tt_short["aspect"], "9:16")
            self.assertIn("tiktok.com/player/v1/7400000000000000001", r_tt_short["embed_url"])

            # 4. Canonical TikTok, Instagram Reel, Streamable
            r_tt = await resolve_url_embed("https://www.tiktok.com/@yeat/video/7400000000000000002", client=tt_short_client)
            self.assertIn("tiktok.com/player/v1/7400000000000000002", r_tt["embed_url"])
            r_ig = await resolve_url_embed("https://www.instagram.com/reel/CxAbCdEf123/", client=yt_client)
            self.assertEqual(r_ig["embed_url"], "https://www.instagram.com/reel/CxAbCdEf123/embed/")
            r_st = await resolve_url_embed("https://streamable.com/abcd12", client=yt_client)
            self.assertEqual(r_st["embed_url"], "https://streamable.com/e/abcd12")

            # 5. Direct Discord CDN .mp4 / .mp3 and pillows.su
            r_dvid = await resolve_url_embed("https://cdn.discordapp.com/attachments/1/2/clip.mp4?ex=1", client=yt_client)
            self.assertEqual(r_dvid["kind"], "video")
            self.assertEqual(r_dvid["provider"], "Discord")
            r_daud = await resolve_url_embed("https://cdn.discordapp.com/attachments/1/2/clip.mp3", client=yt_client)
            self.assertEqual(r_daud["kind"], "audio")
            r_pil = await resolve_url_embed("https://pillows.su/f/" + "a" * 32, client=yt_client)
            self.assertEqual(r_pil["kind"], "audio")
            self.assertTrue(r_pil["needs_auth_stream"])
            self.assertTrue(r_pil["embed_url"].startswith("./api/preview-url?url="))

            # 6. Non-embeddable X/Twitter and SSRF block
            r_x = await resolve_url_embed("https://x.com/yeat/status/1234567890", client=yt_client)
            self.assertFalse(r_x["embeddable"])
            self.assertEqual(r_x["provider"], "X")
            with self.assertRaises((ValueError, DownloadError)):
                await resolve_url_embed("http://127.0.0.1/secret.mp3", client=yt_client)

        asyncio.run(_check_resolver())

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "embed_api.db"
            app = create_app(db_path=db_path, api_key="emb-key", enable_live_export_lookup=False)

            async def _run_http() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport, base_url="http://test"
                    ) as client:
                        # Auth checks
                        self.assertEqual(
                            (await client.get("/api/url-embed", params={"url": "https://x.com/yeat/status/1"})).status_code,
                            401,
                        )
                        self.assertEqual(
                            (await client.get("/api/preview-url", params={"url": "https://pillows.su/f/" + "a" * 32})).status_code,
                            401,
                        )
                        # SSRF blocked with 400
                        self.assertEqual(
                            (await client.get(
                                "/api/url-embed",
                                params={"url": "http://127.0.0.1:8080/a.mp3"},
                                headers={"X-API-Key": "emb-key"},
                            )).status_code,
                            400,
                        )
                        # /api/preview-url rejects non-pillows/non-imgur URLs with 400
                        self.assertEqual(
                            (await client.get(
                                "/api/preview-url",
                                params={"url": "https://example.com/a.mp3"},
                                headers={"X-API-Key": "emb-key"},
                            )).status_code,
                            400,
                        )
                        # /api/url-embed returns descriptor for X
                        r_ok = await client.get(
                            "/api/url-embed",
                            params={"url": "https://x.com/yeat/status/1"},
                            headers={"X-API-Key": "emb-key"},
                        )
                        self.assertEqual(r_ok.status_code, 200)
                        self.assertFalse(r_ok.json()["embeddable"])

            asyncio.run(_run_http())


if __name__ == "__main__":
    unittest.main()
