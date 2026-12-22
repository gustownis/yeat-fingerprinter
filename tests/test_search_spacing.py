"""Search finds titles whose spacing differs from the query ("hotel" -> "HO TEL")."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from tests.test_fingerprint import _dummy_entry
from yeat_fp.db import FingerprintDB
from yeat_fp.server import create_app
from yeat_fp.text_utils import matches_ignoring_spaces


class TestSearchSpacing(unittest.TestCase):
    def test_matches_whole_words_only(self) -> None:
        self.assertTrue(matches_ignoring_spaces("hotel", "ho tel v2 feat"))
        self.assertTrue(matches_ignoring_spaces("up off", "upoff v1"))
        self.assertFalse(matches_ignoring_spaces("them", "condo on the moon"))
        self.assertFalse(matches_ignoring_spaces("hotel", "ho telly"))
        self.assertFalse(matches_ignoring_spaces("ab", "a b"))
        self.assertFalse(matches_ignoring_spaces("", "ho tel"))

    def test_hotel_finds_indexed_and_unavailable_versions(self) -> None:
        v1 = _dummy_entry(1, "HO TEL [V1]")
        v1.sheet_tab, v1.sheet_row = "Unreleased", 2038
        v2 = _dummy_entry(2, "HO TEL [V2]")
        v2.sheet_tab, v2.sheet_row = "Unreleased", 2039
        v2.available_length, v2.quality = "Confirmed", "Not Available"
        v2.primary_url, v2.all_urls = "", []
        notes_only = _dummy_entry(3, "Rich Minion")
        notes_only.sheet_tab, notes_only.sheet_row = "Unreleased", 545
        notes_only.notes = "Filmed in a hotel."

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "spacing.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(v1, "pillows_get", 100.0, [(1, 1)])
                db.upsert_indexed_track(notes_only, "pillows_get", 100.0, [(2, 1)])
                db.build_fast_index()
            app = create_app(db_path=db_path, enable_live_export_lookup=False)

            async def _names(client: httpx.AsyncClient, status: str) -> list[str]:
                res = await client.get(
                    "/api/search", params={"q": "hotel", "db_status": status}
                )
                self.assertEqual(res.status_code, 200)
                return [r["name"] for r in res.json()["results"]]

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        self.assertEqual(await _names(client, "unavailable"), ["HO TEL [V2]"])
                        # Title matches rank above songs that only mention it in the notes.
                        self.assertEqual(
                            await _names(client, "all"),
                            ["HO TEL [V1]", "HO TEL [V2]", "Rich Minion"],
                        )

            with (
                mock.patch(
                    "yeat_fp.server.fetch_all_released_yeat_rows",
                    new=mock.AsyncMock(return_value=[]),
                ),
                mock.patch(
                    "yeat_fp.server.fetch_all_unreleased_yeat_rows",
                    new=mock.AsyncMock(return_value=[v1, v2, notes_only]),
                ),
            ):
                asyncio.run(_run())

    def test_long_result_lists_are_not_cut_at_30(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "many.db"
            with FingerprintDB(db_path) as db:
                for i in range(1, 46):
                    entry = _dummy_entry(i, f"Song {i}")
                    entry.sheet_tab, entry.sheet_row = "Unreleased", i + 10
                    entry.full_name_cell = f"Song {i}\n(prod. Someone)\n(Money Talk)"
                    db.upsert_indexed_track(entry, "pillows_get", 100.0, [(i, 1)])
                db.build_fast_index()
            app = create_app(db_path=db_path, enable_live_export_lookup=False)

            async def _run() -> None:
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        # "moneytalk" only appears in the alternate names, with a space.
                        data = (await client.get("/api/search", params={"q": "moneytalk"})).json()
                        self.assertEqual((len(data["results"]), data["total"]), (45, 45))
                        cut = (
                            await client.get("/api/search", params={"q": "money", "limit": 10})
                        ).json()
                        self.assertEqual((len(cut["results"]), cut["total"]), (10, 45))

            asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
