"""Unit tests for local official rip filtering and Released sheet matching."""

from __future__ import annotations

import csv
import io
import tempfile
import unittest
from pathlib import Path

from yeat_fp.config import RELEASED_SHEET_GID
from yeat_fp.db import FingerprintDB
from yeat_fp.local_index import (
    is_custom_or_duplicate,
    match_to_released_entry,
    normalize_title,
)
from yeat_fp.sheet import parse_all_released_yeat_rows


class TestLocalIndex(unittest.TestCase):
    def test_normalize_title(self) -> None:
        self.assertEqual(normalize_title("6. Can’t stop it.flac"), "cant stop it flac")
        self.assertEqual(normalize_title("6. Can’t stop it"), "cant stop it")
        self.assertEqual(
            normalize_title("1. Flawlëss (feat. Lil Uzi Vert)"), "flawless"
        )
        self.assertEqual(normalize_title("01. Purpose General"), "purpose general")

    def test_is_custom_or_duplicate(self) -> None:
        siblings = {"4. Tonka 2", "1. Flawlëss", "cocoon gus mstr"}
        self.assertIsNotNone(
            is_custom_or_duplicate(Path("D:/music/cocoon gus mstr.m4a"), siblings, ".m4a")
        )
        self.assertIsNotNone(
            is_custom_or_duplicate(Path("D:/music/12. 2Nite declipped.flac"), siblings, ".flac")
        )
        self.assertIsNotNone(
            is_custom_or_duplicate(Path("D:/music/shhhhh unlooped.wav"), siblings, ".flac")
        )
        self.assertIsNotNone(
            is_custom_or_duplicate(Path("D:/music/4. Tonka 21.flac"), siblings, ".flac")
        )
        self.assertIsNone(
            is_custom_or_duplicate(Path("D:/music/1. Flawlëss.flac"), siblings, ".flac")
        )
        self.assertIsNone(
            is_custom_or_duplicate(Path("D:/music/6. Can’t stop it.flac"), siblings, ".flac")
        )

    def test_match_lyfe_to_released_rows_and_dedup(self) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Rec. Era",
                "Rel. Era",
                "Name",
                "Notes",
                "Track Length",
                "Date",
                "Type",
                "Streaming",
                "Link(s)",
            ]
        )
        writer.writerow(["Lyfë", "Lyfë", "Flawlëss", "note", "2:56", "Sep 9, 2022", "EP Track", "Yes", "https://open.spotify.com/track/1"])
        writer.writerow(["Lyfë", "Lyfë", "Can't stop it", "note", "3:03", "Sep 9, 2022", "EP Track", "Yes", "https://open.spotify.com/track/2"])
        writer.writerow(["Lyfë", "Lyfë", "Comë on", "note", "3:22", "Sep 9, 2022", "EP Track", "Yes", "https://open.spotify.com/track/3"])

        rows = parse_all_released_yeat_rows(buf.getvalue(), sheet_gid=RELEASED_SHEET_GID)
        self.assertEqual(len(rows), 3)

        m1 = match_to_released_entry("Flawlëss", "Lyfë", rows)
        self.assertIsNotNone(m1)
        assert m1 is not None
        self.assertEqual(m1.sheet_row, 2)

        m2 = match_to_released_entry("Can’t stop it", "Lyfë", rows)
        self.assertIsNotNone(m2)
        assert m2 is not None
        self.assertEqual(m2.sheet_row, 3)

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "dedup.db") as db:
                db.upsert_indexed_track(m1, "local_rip", 176.0, [(1, 1)])
                self.assertEqual(db.get_indexed_sheet_rows("Released"), {2})

    def test_parallel_local_index_and_dedupe_cleanup(self) -> None:
        import asyncio
        from unittest import mock
        from tests.test_fingerprint import _make_song
        from yeat_fp.local_index import index_local_folders

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        writer.writerow(["Lyfë", "Lyfë", "Flawlëss", "note", "2:56", "Sep 9, 2022", "EP Track", "Yes", "https://soundcloud.com/lilyeat/flawless"])
        writer.writerow(["Lyfë", "Lyfë", "Talk", "note", "2:54", "Sep 9, 2022", "EP Track", "Yes", "https://soundcloud.com/lilyeat/talk"])
        rows = parse_all_released_yeat_rows(buf.getvalue(), sheet_gid=RELEASED_SHEET_GID)
        song1 = _make_song(seed=1801, duration_sec=10.0)
        song2 = _make_song(seed=1802, duration_sec=10.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "local_par.db"
            music_dir = root / "Lyfë"
            music_dir.mkdir()
            f1 = music_dir / "1. Flawlëss.flac"
            f2 = music_dir / "2. Talk.flac"
            f1.write_bytes(b"flac1")
            f2.write_bytes(b"flac2")

            # Seed an inferior ytdlp Released row that should be automatically deduped
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(rows[0], "ytdlp", 29.0, [(1, 1)])

            def _fake_decode(path: Path, max_seconds=None, timeout=None):
                return (song1, 10.0) if "Flawl" in path.name else (song2, 10.0)

            with mock.patch(
                "yeat_fp.local_index.fetch_all_released_yeat_rows",
                new=mock.AsyncMock(return_value=rows),
            ), mock.patch(
                "yeat_fp.local_index.decode_audio_to_pcm", side_effect=_fake_decode
            ):
                summary = asyncio.run(
                    index_local_folders([music_dir], db_path=db_path)
                )

            self.assertEqual(summary.newly_indexed, 2)
            self.assertEqual(summary.matched_to_sheet, 2)
            with FingerprintDB(db_path) as db:
                self.assertEqual(db.stats()["indexed_tracks"], 2)
                srcs = [
                    r[0]
                    for r in db.conn.execute("SELECT download_source FROM tracks WHERE status='indexed'").fetchall()
                ]
                self.assertEqual(srcs, ["local_rip", "local_rip"])


if __name__ == "__main__":
    unittest.main()
