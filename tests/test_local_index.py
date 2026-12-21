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
from yeat_fp.sheet import SheetParseResult, TrackEntry, parse_all_released_yeat_rows


class TestLocalIndex(unittest.TestCase):
    def test_normalize_title(self) -> None:
        self.assertEqual(normalize_title("6. Can’t stop it.flac"), "cant stop it flac")
        self.assertEqual(normalize_title("6. Can’t stop it"), "cant stop it")
        self.assertEqual(
            normalize_title("1. Flawlëss (feat. Lil Uzi Vert)"), "flawless"
        )
        self.assertEqual(
            normalize_title("01. Purpose General"), "purpose general"
        )
        self.assertEqual(
            normalize_title("02. GoGo (ft. Summrs + Izaya)[prod. mingo]"), "gogo"
        )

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
                "yeat_fp.local_index.fetch_unreleased_tracks",
                new=mock.AsyncMock(
                    return_value=SheetParseResult([], [], [], 0, [])
                ),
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

    def test_version_bracket_match_recording_era_and_skip_leaked_exports(self) -> None:
        import asyncio
        from unittest import mock
        from tests.test_fingerprint import _make_song
        from yeat_fp.local_index import index_local_folders

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["Alivë", "Alivë", "Supër Test [V1]", "note", "2:59", "Apr 2, 2021", "Mixtape Track", "Yes", "https://open.spotify.com/track/st1"])
        w.writerow(["Alivë", "4L", "Supër Test [V2]", "note", "2:59", "Jun 11, 2021", "Other", "No", "https://soundcloud.com/st2"])
        w.writerow(["COCOON", "COCOON", "MISS MY DAWG\n(with Drake)", "Track 3 on COCOON by Drake and Yeat.", "3:07", "2026", "EP Track", "Yes", "https://open.spotify.com/track/mmd"])
        w.writerow(["4L", "4L", "Spoil Me", "Track on 4L.", "2:20", "2021", "Mixtape Track", "Yes", "https://open.spotify.com/track/sm"])
        w.writerow(["Up 2 Më [V1]", "Up 2 Më", "Morning mudd", "Track 2 on Up 2 Më.", "2:24", "Sep 10, 2021", "Album Track", "Yes", "https://open.spotify.com/track/mm"])
        rel_rows = parse_all_released_yeat_rows(buf.getvalue(), sheet_gid=RELEASED_SHEET_GID)

        m_st = match_to_released_entry("Supër Test", "Alivë", rel_rows)
        self.assertIsNotNone(m_st)
        assert m_st is not None
        self.assertEqual(m_st.sheet_row, 2)
        self.assertEqual(m_st.name, "Supër Test [V1]")

        leaked_exports = [
            TrackEntry(
                source_key="pillows:" + "1" * 32,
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
                primary_url="https://pillows.su/f/" + "1" * 32,
            ),
            TrackEntry(
                source_key="pillows:" + "2" * 32,
                sheet_row=1081,
                era="4L",
                name="Spoil Me [V2]",
                full_name_cell="Spoil Me [V2]",
                notes='OG Filename: spoil me (mp3cut.net)\nOG file for "Spoil Me."',
                track_length="2:20",
                file_date="",
                first_preview="",
                leak_date="2021",
                og_file_leak_date="2021",
                track_type="OG File",
                available_length="OG File",
                quality="CD Quality",
                primary_url="https://pillows.su/f/" + "2" * 32,
            ),
            TrackEntry(
                source_key="pillows:" + "3" * 32,
                sheet_row=1293,
                era="Up 2 Më [V3]",
                name="Morning Mud",
                full_name_cell="Morning Mud",
                notes='OG Filename: Morning Mud\nOG file for track 2 on Up 2 Më, "Morning mudd."',
                track_length="2:24",
                file_date="",
                first_preview="",
                leak_date="2025",
                og_file_leak_date="2025",
                track_type="OG File",
                available_length="OG File",
                quality="CD Quality",
                primary_url="https://pillows.su/f/" + "3" * 32,
            ),
        ]
        song = _make_song(seed=1901, duration_sec=8.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "skip_leaked.db"
            m_dir = root / "Mix"
            m_dir.mkdir()
            for fname in (
                "12. Supër Test.flac",
                "3. MISS MY DAWG.m4a",
                "1. Spoil Me.flac",
                "1-02. Morning mudd.flac",
            ):
                (m_dir / fname).write_bytes(b"audio")

            with (
                mock.patch("yeat_fp.local_index.fetch_all_released_yeat_rows", new=mock.AsyncMock(return_value=rel_rows)),
                mock.patch("yeat_fp.local_index.fetch_unreleased_tracks", new=mock.AsyncMock(return_value=SheetParseResult([], [], [], 0, leaked_exports))),
                mock.patch("yeat_fp.local_index.decode_audio_to_pcm", return_value=(song, 8.0)),
            ):
                summary = asyncio.run(
                    index_local_folders([m_dir], db_path=db_path, skip_leaked_exports=True, rebuild_index=False)
                )

            self.assertEqual(summary.skipped_leaked, 2)
            self.assertEqual(summary.newly_indexed, 2)
            with FingerprintDB(db_path) as db:
                rows = {
                    r["name"]: dict(r)
                    for r in db.conn.execute("SELECT name, recording_era, download_source FROM tracks WHERE status='indexed'").fetchall()
                }
                self.assertEqual(set(rows.keys()), {"Supër Test [V1]", "Morning mudd"})
                self.assertEqual(rows["Supër Test [V1]"]["recording_era"], "Alivë")
                self.assertEqual(rows["Morning mudd"]["recording_era"], "Up 2 Më [V1]")

    def test_cross_era_v2_artist_suffix_and_master_note_protection(self) -> None:
        import asyncio
        from unittest import mock
        from tests.test_fingerprint import _make_song
        from yeat_fp.local_index import index_local_folders

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["Alivë", "Alivë", "My Way", "old", "2:00", "2021", "Yeat Archive Throwaway", "SoundCloud", "https://pillows.su/f/" + "a" * 32])
        w.writerow(["ADL", "ADL", "My Way [V1]", "cd", "2:10", "2026", "Other", "Physical Release", "https://pillows.su/f/" + "b" * 32])
        w.writerow(["ADL", "ADL", "My Way [V2]", "streaming", "2:10", "2026", "Album Track", "Yes", "https://open.spotify.com/track/mw2"])
        w.writerow(["2093", "2093", "Psycho CEO [V1]", "orig", "3:00", "2024", "Album Track", "Yes", "https://open.spotify.com/track/pc1"])
        w.writerow(["2093", "2093", "Psycho CEO [V2]", "upd", "3:00", "2024", "Updated Mix", "Yes", "https://open.spotify.com/track/pc2"])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "Feël no wayz (Yeat mix) [V1]", "sc", "2:30", "2025", "Single", "No", "https://soundcloud.com/fnw1"])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "Feël no wayz (Yeat mix) [V2]", "dsp", "2:30", "2025", "Updated Mix", "Yes", "https://open.spotify.com/track/fnw2"])
        w.writerow(["I'm So Me", "I'm So Me", "5500PK - Jumbo Jet\n(feat. Yeat)", "feat", "1:57", "2019", "Feature", "Yes", "https://open.spotify.com/track/jj"])
        w.writerow(["Deep Blue $trips", "Deep Blue $trips", "Brink! [V2]", "ep", "2:00", "2018", "EP Track", "Yes", "https://open.spotify.com/track/br"])
        w.writerow(["Different Creature", "Different Creature", "Can't Think", "ep", "2:00", "2019", "EP Track", "Yes", "https://open.spotify.com/track/ct"])
        w.writerow(["Different Creature", "Different Creature", "Goat Emoji", "ep", "2:00", "2019", "EP Track", "Yes", "https://open.spotify.com/track/ge"])
        w.writerow(["We Us", "We Us", "GoGo", "sc ep", "2:00", "2019", "EP Track", "SoundCloud", "https://pillows.su/f/" + "c" * 32])
        w.writerow(["2 Alivë (Geëk Pack)", "AftërLyfe", "Hëavyweight [V1]", "Track 16 on AftërLyfe.", "2:28", "2023", "Album Track", "No", "https://pillows.su/f/" + "d" * 32])
        w.writerow(["2 Alivë (Geëk Pack)", "2093", "Hëavyweight [V2]", "Version of track 16 on AftërLyfe which censored the kids line.", "2:28", "2023", "Updated Mix", "Yes", "https://open.spotify.com/track/hw2"])
        rel_rows = parse_all_released_yeat_rows(buf.getvalue(), sheet_gid=RELEASED_SHEET_GID)

        self.assertEqual(match_to_released_entry("My Way", "ADL", rel_rows).name, "My Way [V2]")
        self.assertEqual(match_to_released_entry("Psycho CEO", "2093 (P2)", rel_rows).name, "Psycho CEO [V2]")
        self.assertEqual(match_to_released_entry("Feël no wayz (Yeat mix)", "Feël no wayz (Yeat mix)", rel_rows).name, "Feël no wayz (Yeat mix) [V2]")
        self.assertEqual(match_to_released_entry("Jumbo Jet (feat. Yeat)", "Life of a Sinner", rel_rows).name, "5500PK - Jumbo Jet")
        self.assertEqual(match_to_released_entry("GoGo (ft. Summrs + Izaya)[prod. mingo]", "Yeat - We Us", rel_rows).name, "GoGo")
        self.assertEqual(match_to_released_entry("Hëavyweight", "AftërLyfe", rel_rows).name, "Hëavyweight [V2]")

        leaked_exports = [
            TrackEntry(
                source_key="pillows:" + "4" * 32,
                sheet_row=180,
                era="Deep Blue $trips",
                name="Brink! [V3]",
                full_name_cell="Brink! [V3]",
                notes='OG file for track 3 on Deep Blue $trips, "Brink! [V2]."',
                track_length="2:00",
                file_date="",
                first_preview="",
                leak_date="2024",
                og_file_leak_date="2024",
                track_type="OG File",
                available_length="OG File",
                quality="Lossless",
                primary_url="https://pillows.su/f/" + "4" * 32,
            ),
            TrackEntry(
                source_key="pillows:" + "5" * 32,
                sheet_row=353,
                era="Different Creature",
                name="Cant Think [V2]",
                full_name_cell="Cant Think [V2]",
                notes='OG Filename: Cant Think\nMaster file for track 4 on Different Creature, "Can\'t Think."',
                track_length="2:00",
                file_date="",
                first_preview="",
                leak_date="2024",
                og_file_leak_date="2024",
                track_type="OG File",
                available_length="OG File",
                quality="CD Quality",
                primary_url="https://pillows.su/f/" + "5" * 32,
            ),
            TrackEntry(
                source_key="pillows:" + "6" * 32,
                sheet_row=354,
                era="Different Creature",
                name="Goat Emoji [V1]",
                full_name_cell="Goat Emoji [V1]",
                notes='OG Filename: Goat Emoji master\nOG file for "Goat Emoji."',
                track_length="2:00",
                file_date="",
                first_preview="",
                leak_date="2024",
                og_file_leak_date="2024",
                track_type="OG File",
                available_length="OG File",
                quality="CD Quality",
                primary_url="https://pillows.su/f/" + "6" * 32,
            ),
        ]
        song = _make_song(seed=1999, duration_sec=8.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "master_rules.db"
            m_dir = root / "Rips"
            m_dir.mkdir()
            for fname in ("Brink!.m4a", "Can't Think.m4a", "Goat Emoji.m4a", "GoGo.m4a"):
                (m_dir / fname).write_bytes(b"audio")
            with (
                mock.patch("yeat_fp.local_index.fetch_all_released_yeat_rows", new=mock.AsyncMock(return_value=rel_rows)),
                mock.patch("yeat_fp.local_index.fetch_unreleased_tracks", new=mock.AsyncMock(return_value=SheetParseResult([], [], [], 0, leaked_exports))),
                mock.patch("yeat_fp.local_index.decode_audio_to_pcm", return_value=(song, 8.0)),
            ):
                summary = asyncio.run(
                    index_local_folders([m_dir], db_path=db_path, skip_leaked_exports=True, rebuild_index=False)
                )
            self.assertEqual(summary.skipped_leaked, 2)
            self.assertEqual(summary.newly_indexed, 2)
            with FingerprintDB(db_path) as db:
                names = {r[0] for r in db.conn.execute("SELECT name FROM tracks WHERE status='indexed'").fetchall()}
                self.assertEqual(names, {"Goat Emoji", "GoGo"})

    def test_artist_disambiguation_and_clean_version_routing(self) -> None:
        import asyncio
        from unittest import mock
        from tests.test_fingerprint import _make_song
        from yeat_fp.local_index import index_local_folders

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["2 Alivë", "2 Alivë", "STFU", "Solo throwaway.", "2:10", "2022", "Throwaway", "SoundCloud", "https://soundcloud.com/stfu-solo"])
        w.writerow(["2 Alivë", "2 Alivë", "CA$H Cartel, Brandon ThaKidd & Yeat - STFU\n(feat. Yeat)", "Feature.", "3:20", "2021", "Feature", "Yes", "https://open.spotify.com/track/stfu-feat"])
        w.writerow(["ADL", "ADL", "Drake, Julia Wolf & Yeat - DOG HOUSE [V1]\n(feat. Yeat)", 'Clean version of "DOGHOUSE" with extra ad-libs.', "3:10", "2025", "Feature", "Yes", "https://open.spotify.com/track/dh1"])
        w.writerow(["ADL", "ADL", "Drake, Julia Wolf & Yeat - DOG HOUSE [V2]\n(feat. Yeat)", "Explicit final mix.", "3:10", "2025", "Updated Mix", "Yes", "https://open.spotify.com/track/dh2"])
        w.writerow(["Lyfë", "Lyfë", "Flawlëss", "EP track.", "2:56", "2022", "EP Track", "Yes", "https://open.spotify.com/track/flawless"])
        rel_rows = parse_all_released_yeat_rows(buf.getvalue(), sheet_gid=RELEASED_SHEET_GID)

        # Artist disambiguation
        m_feat = match_to_released_entry(
            "STFU",
            "STFU",
            rel_rows,
            artist="CA$H Cartel & Brandon ThaKidd feat. Yeat",
        )
        self.assertIsNotNone(m_feat)
        assert m_feat is not None
        self.assertEqual(m_feat.name, "CA$H Cartel, Brandon ThaKidd & Yeat - STFU")

        m_solo = match_to_released_entry("STFU", "STFU", rel_rows, artist="Yeat")
        self.assertIsNotNone(m_solo)
        assert m_solo is not None
        self.assertEqual(m_solo.name, "STFU")

        # Clean version routing
        m_dh_exp = match_to_released_entry(
            "DOG HOUSE", "DOG HOUSE", rel_rows, artist="Drake;Julia Wolf;Yeat", is_clean=False
        )
        m_dh_clean = match_to_released_entry(
            "DOG HOUSE", "DOG HOUSE", rel_rows, artist="Drake;Julia Wolf;Yeat", is_clean=True
        )
        self.assertIsNotNone(m_dh_exp)
        self.assertIsNotNone(m_dh_clean)
        assert m_dh_exp is not None and m_dh_clean is not None
        self.assertEqual(m_dh_exp.name, "Drake, Julia Wolf & Yeat - DOG HOUSE [V2]")
        self.assertEqual(m_dh_clean.name, "Drake, Julia Wolf & Yeat - DOG HOUSE [V1]")

        song = _make_song(seed=2026, duration_sec=8.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "clean_routing.db"
            exp_dir = root / "explicit"
            clean_dir = root / "non explicit"
            exp_dir.mkdir()
            clean_dir.mkdir()
            f_exp = exp_dir / "1. DOG HOUSE.m4a"
            f_clean = clean_dir / "1. DOG HOUSE.m4a"
            f_flawless_clean = clean_dir / "1. Flawlëss.m4a"
            f_exp.write_bytes(b"exp")
            f_clean.write_bytes(b"clean")
            f_flawless_clean.write_bytes(b"flawless_clean")

            with (
                mock.patch("yeat_fp.local_index.fetch_all_released_yeat_rows", new=mock.AsyncMock(return_value=rel_rows)),
                mock.patch("yeat_fp.local_index.fetch_unreleased_tracks", new=mock.AsyncMock(return_value=SheetParseResult([], [], [], 0, []))),
                mock.patch("yeat_fp.local_index.decode_audio_to_pcm", return_value=(song, 8.0)),
            ):
                summary = asyncio.run(
                    index_local_folders(
                        [root],
                        db_path=db_path,
                        recursive=True,
                        skip_leaked_exports=False,
                        rebuild_index=False,
                    )
                )

            self.assertEqual(summary.skipped_custom, 1)
            self.assertEqual(summary.newly_indexed, 2)
            by_name = {it.file_path.parent.name + "/" + it.file_path.name: it for it in summary.items}
            self.assertEqual(by_name["non explicit/1. Flawlëss.m4a"].skipped_reason, "custom_or_non_official")
            self.assertIsNone(by_name["non explicit/1. DOG HOUSE.m4a"].skipped_reason)
            assert by_name["non explicit/1. DOG HOUSE.m4a"].entry is not None
            self.assertEqual(by_name["non explicit/1. DOG HOUSE.m4a"].entry.name, "Drake, Julia Wolf & Yeat - DOG HOUSE [V1]")
            assert by_name["explicit/1. DOG HOUSE.m4a"].entry is not None
            self.assertEqual(by_name["explicit/1. DOG HOUSE.m4a"].entry.name, "Drake, Julia Wolf & Yeat - DOG HOUSE [V2]")


if __name__ == "__main__":
    unittest.main()
