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
            app = create_app(db_path=db_path, max_concurrent_identifies=2)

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


if __name__ == "__main__":
    unittest.main()
