"""Unit tests for Google Sheet CSV parsing, grouping, and Yeat-vocals filtering."""

from __future__ import annotations

import csv
import io
import unittest

from yeat_fp.downloader import (
    parse_track_length_sec,
    select_best_youtube_candidate,
    split_artist_and_title,
)
from yeat_fp.sheet import (
    format_display_name,
    has_yeat_vocals,
    is_released_file_export,
    match_export_to_released,
    parse_all_released_yeat_rows,
    parse_released_csv,
    parse_unreleased_csv,
    released_song_key,
)


def _make_csv(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Era",
            "Name",
            "Notes",
            "Track Length",
            "File Date",
            "First Preview",
            "Leak Date",
            "OG File Leak Date",
            "Type",
            "Available Length",
            "Quality",
            "Link(s)",
        ]
    )
    writer.writerows(rows)
    return buf.getvalue()


class TestSheetFilter(unittest.TestCase):
    def test_format_display_name_for_untitled_rows(self) -> None:
        self.assertEqual(
            format_display_name("???\n(prod. Maxx Bett)\n(Eyes Closed)"),
            "??? (Eyes Closed)",
        )
        self.assertEqual(
            format_display_name("??? [V1]\n(prod. jetsonmade)\n(percocet)"),
            "??? [V1] (percocet)",
        )
        self.assertEqual(
            format_display_name("???\n(with YNGROY)"),
            "??? (with YNGROY)",
        )
        # Real titles containing '???' should stay clean
        self.assertEqual(
            format_display_name("Huh???\n(prod. 1isaacbeats)"),
            "Huh???",
        )

    def test_has_yeat_vocals_positive_cases(self) -> None:
        self.assertTrue(has_yeat_vocals("Grind\n(prod. Chris Lucci)\n(Balmains)"))
        self.assertTrue(has_yeat_vocals("Drake & Yeat - MISS MY DOG [V3]\n(prod. Luc1us)"))
        self.assertTrue(has_yeat_vocals("Don Toliver - DIAMONDS [V1]\n(feat. Yeat)\n(prod. 206derek)"))
        self.assertTrue(has_yeat_vocals("Arvane & ??? - texas\n(with Lil Yeat)"))
        self.assertTrue(has_yeat_vocals("Yeat & SeptembersRich - 5 2 Üh 60"))

    def test_has_yeat_vocals_negative_cases(self) -> None:
        negatives = [
            "Childish Gambino - Cruisin' [V2]\n(Cruisin' Thru Africa)",
            "Suburban Plaza - FLUTEBEAT [V1]\n(Rose Colored)",
            "Lancey Foux - Outside Trippin [V2]\n(prod. BNYX®)",
            "Yung Kayo - fleek' [V1]\n(prod. Warpstr)",
            "Kankan - Zaza [V1]\n(feat. GOONIE) (prod. BenjiCold)",
            "Kankan - AMG C63\n(prod. YEAT & Rio Leyva)",
            "Summrs - dope sickk [V1]\n(prod. Goyxrd & Mingo)",
            "Lil Uzi Vert - Hehe [V7]\n(prod. Bugz Ronin)",
            "Summrs & PlaqueBoyMax - Rino Hercules [V4]\n(prod. Swish)",
        ]
        for cell in negatives:
            with self.subTest(cell=cell):
                self.assertFalse(has_yeat_vocals(cell))

    def test_parse_unreleased_csv_grouping_snippets_and_links(self) -> None:
        pid1 = "a" * 32
        pid2 = "b" * 32
        pid3 = "c" * 32
        pid4 = "d" * 32
        pid5 = "e" * 32
        pid6 = "f" * 32
        csv_text = _make_csv(
            [
                # Confirmed -> excluded by Available Length
                ["530", "foreign", "note", "", "", "", "", "", "Throwaway", "Confirmed", "High Quality", f"https://pillows.su/f/{pid1}"],
                # Non-Yeat -> excluded by has_yeat_vocals
                ["2 Alive", "Lil Uzi Vert - Hehe [V7]\n(prod. Bugz Ronin)", "note", "2:00", "", "", "", "", "OG", "OG File", "CD Quality", f"https://pillows.su/f/{pid1}"],
                # Multi-link Snippet row -> grouped under same group_key, clean name
                ["4L", "🏆 Curtains", "note", "", "", "", "", "", "Unknown", "Snippet", "High Quality", f"https://pillows.su/f/{pid1}\nhttps://pillows.su/f/{pid2}\nhttps://pillows.su/f/{pid3}"],
                # Separate ??? rows get distinct group_keys and alt names
                ["Wake Up Call", "???\n(prod. Maxx Bett)\n(Eyes Closed)", "note", "", "", "", "", "", "Unknown", "Snippet", "Recording", f"https://pillows.su/f/{pid4}"],
                ["Wake Up Call", "???\n(prod. Maxx Bett)\n(cool down)", "note", "", "", "", "", "", "Unknown", "Partial", "Recording", f"https://pillows.su/f/{pid5}"],
                # pillows.su + imgur.gg mirror + Tagged
                ["4L", "✨ Simple", "note", "2:30", "", "", "", "", "Throwaway", "Tagged", "CD Quality", f"https://pillows.su/f/{pid6}\nhttps://imgur.gg/f/Fqc1YCE"],
                # imgur.gg only
                ["ADL [V2]", "The Bell [V5]", "note", "2:45", "", "", "", "", "Throwaway", "OG File", "Lossless", "https://imgur.gg/f/gVkEGaC"],
                # Link Needed -> skipped_no_link
                ["Trendi", "???", "note", "", "", "", "", "", "OG File", "OG File", "CD Quality", "Link Needed"],
            ]
        )

        res = parse_unreleased_csv(csv_text, exclude_released_exports=False)
        self.assertEqual(res.total_matching_length, 7)
        self.assertEqual(len(res.excluded_non_yeat), 1)
        self.assertEqual(len(res.skipped_no_link), 1)
        self.assertEqual(len(res.entries), 7)

        # Grouped multi-link row
        for idx in range(3):
            self.assertEqual(res.entries[idx].name, "🏆 Curtains")
            self.assertEqual(res.entries[idx].group_key, f"song:pillows:{pid1}")
            self.assertEqual(res.entries[idx].link_index, idx + 1)
            self.assertEqual(res.entries[idx].link_count, 3)

        # Distinct ??? rows keep distinct group_keys and alt names
        self.assertEqual(res.entries[3].name, "??? (Eyes Closed)")
        self.assertEqual(res.entries[4].name, "??? (cool down)")
        self.assertNotEqual(res.entries[3].group_key, res.entries[4].group_key)

        self.assertEqual(res.entries[5].source_key, f"pillows:{pid6}")
        self.assertEqual(res.entries[5].fallback_urls, ["https://imgur.gg/f/Fqc1YCE"])

        self.assertEqual(res.entries[6].source_key, "imgur:gVkEGaC")
        self.assertEqual(res.entries[6].primary_url, "https://imgur.gg/f/gVkEGaC")

    def test_parse_released_csv(self) -> None:
        pid = "1" * 32
        pid2 = "2" * 32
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
        # Era banner row (should be skipped)
        writer.writerow(["5 EP Tracks", "", "Deep Blue $trips", "", "", "", "Long era description text " * 3, "", ""])
        # Non-Yeat track (should be excluded)
        writer.writerow(["530", "Rel", "Kankan - AMG C63\n(prod. YEAT)", "note", "2:00", "2020", "Feature", "Yes", f"https://pillows.su/f/{pid}"])
        # Multi-mirror Pillows + imgur Released track -> emits 1 entry with extra mirrors in fallback_urls
        writer.writerow(
            [
                "2 Alive",
                "2 Alivë",
                "Poppin",
                "note",
                "2:47",
                "Feb 18, 2022",
                "Album Track",
                "Yes",
                f"https://open.spotify.com/track/xyz\nhttps://pillows.su/f/{pid}\nhttps://pillows.su/f/{pid2}\nhttps://imgur.gg/f/RelMir1",
            ]
        )
        # SoundCloud-only Released track -> ytdlp
        writer.writerow(["530", "Deep Blue $trips", "Miami\n(prod. CashMoneyAP)", "note", "2:20", "May 12, 2017", "SoundCloud Throwaway", "SoundCloud", "https://soundcloud.com/lilyeat/miami"])

        res = parse_released_csv(buf.getvalue())
        self.assertEqual(res.total_matching_length, 3)
        self.assertEqual(len(res.excluded_non_yeat), 1)
        self.assertEqual(len(res.entries), 2)
        self.assertEqual(res.entries[0].sheet_tab, "Released")
        self.assertEqual(res.entries[0].available_length, "Released")
        self.assertEqual(res.entries[0].era, "2 Alivë")
        self.assertEqual(res.entries[0].source_key, f"pillows:{pid}")
        self.assertEqual(
            res.entries[0].group_key,
            released_song_key("2 Alivë", "Poppin", "Album Track"),
        )
        self.assertEqual(res.entries[0].link_index, 1)
        self.assertEqual(res.entries[0].link_count, 1)
        self.assertEqual(
            res.entries[0].fallback_urls,
            [f"https://pillows.su/f/{pid2}", "https://imgur.gg/f/RelMir1"],
        )
        self.assertTrue(res.entries[1].source_key.startswith("ytdlp:"))
        self.assertEqual(res.entries[1].primary_url, "https://soundcloud.com/lilyeat/miami")

    def test_released_export_detection_and_matching(self) -> None:
        self.assertTrue(is_released_file_export("OG File", "anything"))
        # Pre-mp3cut.net [V1] exports stay as their own Unreleased entries
        self.assertFalse(
            is_released_file_export(
                "OG",
                'Pre-mp3cut.net export of track 8 on 4L, "Off Tha Lot," originally titled "Right side."',
            )
        )
        self.assertFalse(
            is_released_file_export(
                "OG File",
                'Pre-mp3cut.net export of "New X," dated May 17, 2021.',
            )
        )
        self.assertTrue(
            is_released_file_export(
                "Master", "RIch Keller master for track 11 on Lyfë, \"Holy 1.\""
            )
        )
        self.assertFalse(
            is_released_file_export(
                "OG",
                'Original version of "2 Rich" with an alternate verse.',
            )
        )
        self.assertFalse(is_released_file_export("Demo", "OG file for something"))

        # Test Unreleased CSV keeps Pre-mp3cut in entries and excludes Master into released_exports
        pid_og = "7" * 32
        pid_demo = "8" * 32
        pid_pre = "9" * 32
        unrel_csv = _make_csv(
            [
                ["4L", "Right side [V2]\n(Off Tha Lot)", 'OG file for track 8 on 4L, "Off Tha Lot."', "2:03", "", "", "", "", "OG File", "OG File", "CD Quality", f"https://pillows.su/f/{pid_og}"],
                ["4L", "Right side [V1]\n(Off Tha Lot)", 'Pre-mp3cut.net export of track 8 on 4L, "Off Tha Lot."', "2:03", "", "", "", "", "OG", "OG File", "CD Quality", f"https://pillows.su/f/{pid_pre}"],
                ["4L", "Some Demo", "Original unreleased demo.", "2:10", "", "", "", "", "Demo", "OG File", "CD Quality", f"https://pillows.su/f/{pid_demo}"],
            ]
        )
        parsed = parse_unreleased_csv(unrel_csv)
        self.assertEqual([e.name for e in parsed.entries], ["Right side [V1]", "Some Demo"])
        self.assertEqual(len(parsed.released_exports), 1)
        self.assertEqual(parsed.released_exports[0].name, "Right side [V2]")

        # Test match_export_to_released
        rel_buf = io.StringIO()
        w = csv.writer(rel_buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["4L", "4L", "Off Tha Lot\n(Right side)", "note", "2:03", "2021", "Mixtape Track", "Yes", "https://soundcloud.com/lilyeat/off-tha-lot"])
        rel_rows = parse_all_released_yeat_rows(rel_buf.getvalue())
        m = match_export_to_released(
            parsed.released_exports[0].full_name_cell,
            parsed.released_exports[0].notes,
            parsed.released_exports[0].era,
            rel_rows,
        )
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.name, "Off Tha Lot")
        self.assertEqual(m.sheet_row, 2)

    def test_master_export_detection_and_exact_version_matching(self) -> None:
        # Digital album masters & MixedByTheBest masters are detected as released exports
        self.assertTrue(
            is_released_file_export(
                "Master",
                'OG Filename: 06Udntknwlyfprdsynth(mp3ct)MSTI\nTrack 6 on LYFESTYLE, "U DONT KNOW LYFE." Exported from Logic Pro. Used in the LYFESTYLE digital album.',
            )
        )
        self.assertTrue(
            is_released_file_export(
                "Master",
                'OG Filename: Yeat - 2Tone_MBTBMIX3\nMixedByTheBest master of track 9 on DANGEROUS SUMMER. Used in the DANGEROUS SUMMER digital album.',
            )
        )
        self.assertTrue(
            is_released_file_export(
                "Demo",
                'OG Filename: Different bootup v4\nOG file for track 9 on Luh Leakyz Vol. 1, "X with the boot up."',
            )
        )
        # Alternate/scrapped masters stay Unreleased
        self.assertFalse(
            is_released_file_export(
                "Master",
                'Mastered version of track 3 on AftërLyfe, "Bëttr 0ff," with an alternate mix and a Bugz Ronin producer tag missing from the final version.',
            )
        )
        self.assertFalse(
            is_released_file_export(
                "Master",
                'MixedByTheBest mix and master for Yeat\'s single "The Bell" with no outro.',
            )
        )
        self.assertFalse(
            is_released_file_export(
                "Master",
                'Final master of "the last supper" that was originally intended for 2093, but removed from the final tracklist last minute.',
            )
        )

        # Build a miniature Released sheet with physical [V1] vs digital [V2], clean vs explicit,
        # same-title songs across eras, and collab tracks.
        rel_buf = io.StringIO()
        w = csv.writer(rel_buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["Alivë", "Alivë", "nite\n(prod. 2AAB)", "Solo SoundCloud throwaway.", "1:19", "2021", "SoundCloud Throwaway", "SoundCloud", "https://pillows.su/f/" + "1" * 32])
        w.writerow(["Alivë", "Alivë", "Kankan - Nite\n(feat. Yeat)", "Track 4 on Live Fast Die Slay 2 by Kankan.", "2:34", "2021", "Feature", "SoundCloud", "https://soundcloud.com/kankan/nite"])
        w.writerow(["Alivë", "Alivë", "2day\n(prod. 2AAB)\n(Today)", "Single released to Yeat's SoundCloud.", "2:50", "2021", "SoundCloud Throwaway", "SoundCloud", "https://soundcloud.com/lilyeat/2day1"])
        w.writerow(["Trëndi", "Trëndi", "2day\n(prod. Synthetic)", "Throwaway released to Yeat's SoundCloud.", "2:44", "2021", "SoundCloud Throwaway", "SoundCloud", "https://soundcloud.com/lilyeat/2day2"])
        w.writerow(["Lyfë", "Lyfë", "Talk", "Track 2 on Lyfë.", "2:54", "2022", "EP Track", "Yes", "https://soundcloud.com/lilyeat/talk"])
        w.writerow(["2093", "2093", "Riot & Set it off [V1]", "Track 13 on the clean edition of 2093.", "2:38", "2024", "Album Track", "Yes", "https://open.spotify.com/track/1"])
        w.writerow(["2093", "2093", "Riot & Set it off [V2]", "Track 13 on 2093.", "2:38", "2024", "Updated Mix", "Yes", "https://soundcloud.com/lilyeat/riot"])
        w.writerow(["2093", "2093 (P2)", "Never quit", "Track 13 on 2093 (P2).", "3:00", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/never-quit"])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V1]", "Track 8 on the physical copies of LYFESTYLE. Lacks Kodak Black.", "2:09", "2024", "Album Track", "No", "https://pillows.su/f/" + "2" * 32])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V2]", "Track 8 on LYFESTYLE featuring Kodak Black.", "2:54", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/be-quiet"])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "LYFESTYLE", "Track 19 on LYFESTYLE.", "2:54", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/lyfestyle"])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "5BRAZY", "Exclusive track 3 on the LYFESTYLE SIGNED CD (DRONE EDITION) copy.", "2:42", "2024", "Album Track", "No", "https://pillows.su/f/" + "3" * 32])
        w.writerow(["LYFESTYLE", "LYFESTYLE DIGITAL DELUXE", "5BRAZY REMIX", "Exclusive track 10 on LYFESTYLE DIGITAL DELUXE.", "2:58", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/5brazy-remix"])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "FLY NITË [V1]", "Track 9 on the physical editions of DANGEROUS SUMMER. Solo version.", "2:38", "2025", "Album Track", "No", "https://pillows.su/f/" + "4" * 32])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "FLY NITË [V2]", "Track 10 on DANGEROUS SUMMER with FKA twigs.", "3:48", "2025", "Updated Mix", "Yes", "https://soundcloud.com/lilyeat/fly-nite"])
        w.writerow(["COCOON", "COCOON", "MISS MY DAWG\n(with Drake)\n(MISS MY DOG)", "Track 3 on COCOON.", "3:07", "2026", "EP Track", "Yes", "https://soundcloud.com/lilyeat/miss-my-dawg"])
        rel_rows = parse_all_released_yeat_rows(rel_buf.getvalue())

        # 1) Digital album master matches [V2] (never physical [V1])
        m_bq = match_export_to_released(
            "BË QUIET [V5]",
            'Master file for track 8 on LYFESTYLE, "BË QUIET" with Kodak Black. Used in the LYFESTYLE digital album.',
            "LYFESTYLE [V2]",
            rel_rows,
            entry_track_length="2:54",
        )
        self.assertIsNotNone(m_bq)
        self.assertEqual(m_bq.name, "BË QUIET [V2]")  # type: ignore[union-attr]

        m_fn = match_export_to_released(
            "FlyNite [V5]",
            'MixedByTheBest master of track 10 on DANGEROUS SUMMER, "FLY NITË" with FKA twigs. Used in the DANGEROUS SUMMER digital album.',
            "DANGEROUS SUMMER",
            rel_rows,
            entry_track_length="3:48",
        )
        self.assertIsNotNone(m_fn)
        self.assertEqual(m_fn.name, "FLY NITË [V2]")  # type: ignore[union-attr]

        # 2) Quoted unrelated song in later sentence does not hijack match
        m_nq = match_export_to_released(
            "neverquit [V3]",
            'Second and final master for track 13 on 2093 (P2), "Never quit." Announced at the end of the "Riot & Set it off" video.',
            "2093",
            rel_rows,
            entry_track_length="3:00",
        )
        self.assertIsNotNone(m_nq)
        self.assertEqual(m_nq.name, "Never quit")  # type: ignore[union-attr]

        # 3) "Lyfë" does not substring-match "LYFESTYLE [V2]"
        m_ls = match_export_to_released(
            "lyfestyle [V5]",
            'Master file for track 19 on LYFESTYLE, "LYFESTYLE" with Lil Durk. Used in the LYFESTYLE digital album. Previewed alongside "Talk."',
            "LYFESTYLE [V2]",
            rel_rows,
            entry_track_length="2:54",
        )
        self.assertIsNotNone(m_ls)
        self.assertEqual(m_ls.name, "LYFESTYLE")  # type: ignore[union-attr]

        # 4) Deluxe remix matches 5BRAZY REMIX, not physical CD solo 5BRAZY
        m_5b = match_export_to_released(
            "5BRAZY REMIX [V3]",
            'Master file for exclusive track 10 on LYFESTYLE DIGITAL DELUXE, "5BRAZY REMIX" with Quavo. Used in the LYFESTYLE DIGITAL DELUXE.',
            "LYFESTYLE DIGITAL DELUXE",
            rel_rows,
            entry_track_length="2:58",
        )
        self.assertIsNotNone(m_5b)
        self.assertEqual(m_5b.name, "5BRAZY REMIX")  # type: ignore[union-attr]

        # 5) Artist prefix separates Kankan - Nite from solo nite; collab prefix matches (with Drake)
        m_kk = match_export_to_released(
            "Kankan - Nite [V2]",
            'OG file for track 4 on Live Fast Die Slay 2 by Kankan, "Nite" featuring Yeat.',
            "Alivë",
            rel_rows,
            entry_track_length="2:34",
        )
        self.assertIsNotNone(m_kk)
        self.assertEqual(m_kk.name, "Kankan - Nite")  # type: ignore[union-attr]

        m_dr = match_export_to_released(
            "Drake & Yeat - MISS MY DOG [V3]",
            'Noel Cadastre master file for track 3 on COCOON, "MISS MY DAWG" by Drake and Yeat.',
            "COCOON",
            rel_rows,
            entry_track_length="3:07",
        )
        self.assertIsNotNone(m_dr)
        self.assertEqual(m_dr.name, "MISS MY DAWG")  # type: ignore[union-attr]

        # 6) Producer credit separates Trëndi 2day (Synthetic) from Alivë 2day (2AAB)
        m_2d = match_export_to_released(
            "2day [V1]\n(prod. Synthetic)",
            'Pre-mp3cut.net export of Yeat\'s SoundCloud throwaway, "2day."',
            "Up 2 Më [V1]",
            rel_rows,
            entry_track_length="2:44",
        )
        self.assertIsNotNone(m_2d)
        self.assertEqual(m_2d.era, "Trëndi")  # type: ignore[union-attr]

    def test_youtube_official_fallback_guardrails(self) -> None:
        self.assertEqual(parse_track_length_sec("2:34"), 154.0)
        self.assertEqual(parse_track_length_sec("1:02:05"), 3725.0)
        self.assertIsNone(parse_track_length_sec("?"))

        cands = [
            {
                "id": "bad1",
                "title": "Yeat - Talk (Slowed + Reverb)",
                "channel": "Random Slowed",
                "duration": 175.0,
            },
            {
                "id": "bad2",
                "title": "Yeat - Talk (Official Audio)",
                "channel": "Yeat - Topic",
                "duration": 29.0,  # too short (30s preview)
            },
            {
                "id": "bad3",
                "title": "Yeat - Talk (Live Concert)",
                "channel": "Rap Live",
                "duration": 154.0,
            },
            {
                "id": "good1",
                "title": "Talk",
                "channel": "Yeat - Topic",
                "artist": "Yeat",
                "duration": 155.0,
            },
        ]
        chosen = select_best_youtube_candidate(cands, "⭐️ Talk", 154.0)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["id"], "good1")

        # Duration mismatch (> 15s off expected) is rejected
        wrong_dur = select_best_youtube_candidate(
            [{"id": "wrong", "title": "Talk", "channel": "Yeat - Topic", "duration": 210.0}],
            "Talk",
            154.0,
        )
        self.assertIsNone(wrong_dur)

        # Distinct song containing target word ("King Tonka" vs "Tonka") is rejected
        wrong_song = select_best_youtube_candidate(
            [{"id": "king", "title": "Yeat - King Tonka (Official Audio)", "channel": "Yeat Audio", "duration": 173.0}],
            "Tonka",
            None,
        )
        self.assertIsNone(wrong_song)

        # Multi-artist collaboration and explicit [Speed Version] matching
        self.assertEqual(
            split_artist_and_title("YoungBoy Never Broke Again - I Don't Text Back"),
            ("YoungBoy Never Broke Again", "I Don't Text Back"),
        )
        collab = select_best_youtube_candidate(
            [
                {
                    "id": "nba1",
                    "title": "YoungBoy Never Broke Again - I Don't Text Back (feat. Yeat) (Official Audio)",
                    "channel": "YoungBoy Never Broke Again - Topic",
                    "duration": 131.0,
                }
            ],
            "YoungBoy Never Broke Again - I Don't Text Back",
            131.0,
        )
        self.assertIsNotNone(collab)

        speed_ver = select_best_youtube_candidate(
            [
                {
                    "id": "spd1",
                    "title": "Dammntc - Orion's Belt (Sped Up)",
                    "channel": "Dammntc - Topic",
                    "duration": 139.0,
                }
            ],
            "Dammntc - Orion's Belt [Speed Version]",
            139.0,
        )
        self.assertIsNotNone(speed_ver)

    def test_ytdlp_fallback_urls_and_ssrf_guard(self) -> None:
        from yeat_fp.downloader import DownloadError, validate_public_http_url

        csv_text = "\n".join(
            [
                "Rec. Era,Rel. Era,Name,Notes,Track Length,Date,Type,Streaming,Link(s)",
                '4L,4L,"drac - popped out (feat. Yeat)",,2:30,2021,Feature,No,"https://soundcloud.com/xodracostick/popped-out-feat-yeat https://youtu.be/P_4HtOh8tGc"',
            ]
        )
        parsed = parse_released_csv(csv_text, include_ytdlp=True)
        self.assertEqual(len(parsed.entries), 1)
        self.assertEqual(
            parsed.entries[0].primary_url,
            "https://soundcloud.com/xodracostick/popped-out-feat-yeat",
        )
        self.assertEqual(
            parsed.entries[0].fallback_urls,
            ["https://youtu.be/P_4HtOh8tGc"],
        )

        # SSRF guard blocks loopback, metadata, LAN, IPv6 loopback, and non-HTTP schemes
        for bad_url in (
            "http://127.0.0.1:8000/health",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.10/audio.mp3",
            "http://10.0.0.1/test.mp3",
            "http://[::1]:8080/x",
            "file:///C:/Windows/win.ini",
            "ftp://example.com/file.mp3",
        ):
            with self.assertRaises(DownloadError):
                validate_public_http_url(bad_url)

        # Public literal IP passes without DNS
        validate_public_http_url("https://1.1.1.1/audio.mp3")

    def test_fetch_sheet_csv_retries_and_caches(self) -> None:
        import asyncio
        from unittest import mock
        import httpx
        from yeat_fp.sheet import _CSV_CACHE, _fetch_sheet_csv

        _CSV_CACHE.clear()
        calls = 0

        class _FakeResp:
            status_code = 200
            text = "Era,Name\n4L,Test\n"

            def raise_for_status(self) -> None:
                return None

        async def _fake_get(self_client, url):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ReadTimeout("simulated timeout")
            return _FakeResp()

        async def _run() -> tuple[str, str]:
            with mock.patch.object(httpx.AsyncClient, "get", new=_fake_get), mock.patch(
                "yeat_fp.sheet.asyncio.sleep", new=mock.AsyncMock()
            ):
                t1 = await _fetch_sheet_csv("sheet_retry_test", "gid1", retries=3)
                t2 = await _fetch_sheet_csv("sheet_retry_test", "gid1", retries=3)
                return t1, t2

        t1, t2 = asyncio.run(_run())
        self.assertEqual(t1, "Era,Name\n4L,Test\n")
        self.assertEqual(t2, t1)
        self.assertEqual(calls, 2)  # 1 failed attempt + 1 retry; second call hit TTL cache

    def test_stream_to_file_retries_http_500_ffmpeg_timeout_and_prepared_index(self) -> None:
        import asyncio
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest import mock
        import httpx
        from yeat_fp.downloader import (
            DecodeError,
            _stream_to_file,
            decode_audio_to_pcm,
        )
        from yeat_fp.sheet import PreparedReleasedIndex

        # 1) _stream_to_file retries HTTP 500
        attempts = 0
        payload = b"OggS" + (b"\x00" * 2048)

        class _FakeStreamCtx:
            def __init__(self, status: int, req_url: str) -> None:
                self.status_code = status
                self.headers = {"content-type": "audio/ogg"}
                self.url = req_url
                self.request = httpx.Request("GET", req_url)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {self.status_code}",
                        request=self.request,
                        response=httpx.Response(self.status_code, request=self.request),
                    )

            async def aiter_bytes(self, chunk_size: int = 65536):
                yield payload

        class _FakeClient:
            def stream(self, method: str, url: str, headers=None):
                nonlocal attempts
                attempts += 1
                return _FakeStreamCtx(500 if attempts == 1 else 200, url)

        async def _run_stream() -> Path:
            with mock.patch("yeat_fp.downloader.asyncio.sleep", new=mock.AsyncMock()):
                p, is_temp = await _stream_to_file(
                    _FakeClient(),  # type: ignore[arg-type]
                    "https://api.pillows.su/api/get/test",
                    None,
                    retries=3,
                )
                self.assertTrue(is_temp)
                return p

        out_p = asyncio.run(_run_stream())
        try:
            self.assertEqual(attempts, 2)
            self.assertEqual(out_p.read_bytes(), payload)
        finally:
            out_p.unlink(missing_ok=True)

        # 2) decode_audio_to_pcm converts TimeoutExpired into DecodeError
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tmp_media = Path(tf.name)
        try:
            with mock.patch(
                "yeat_fp.downloader.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=0.5),
            ):
                with self.assertRaises(DecodeError):
                    decode_audio_to_pcm(tmp_media, timeout=0.5)
        finally:
            tmp_media.unlink(missing_ok=True)

        # 3) PreparedReleasedIndex parity with match_export_to_released
        rel_buf = io.StringIO()
        w = csv.writer(rel_buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V1]", "Physical edition.", "2:09", "2024", "Album Track", "No", "https://pillows.su/f/" + "1" * 32])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V2]", "Track 8 on LYFESTYLE.", "2:54", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/be-quiet"])
        rel_rows = parse_all_released_yeat_rows(rel_buf.getvalue())
        prep = PreparedReleasedIndex(rel_rows)
        m_default = match_export_to_released(
            "BË QUIET [V5]",
            'Master file for track 8 on LYFESTYLE, "BË QUIET." Used in the LYFESTYLE digital album.',
            "LYFESTYLE [V2]",
            rel_rows,
            entry_track_length="2:54",
        )
        m_prep = match_export_to_released(
            "BË QUIET [V5]",
            'Master file for track 8 on LYFESTYLE, "BË QUIET." Used in the LYFESTYLE digital album.',
            "LYFESTYLE [V2]",
            rel_rows,
            entry_track_length="2:54",
            prepared=prep,
        )
        self.assertIsNotNone(m_default)
        self.assertEqual(m_prep, m_default)

    def test_dedupe_released_rows_prefers_active_key_and_drops_dead_direct_url(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        from yeat_fp.db import FingerprintDB
        from yeat_fp.sheet import TrackEntry

        old_pid = "a" * 32
        new_pid = "b" * 32
        sc_url = "https://soundcloud.com/clibbbo/yeat-raised-me"
        gk = released_song_key("Deep Blue $trips", "Raised Me", "Hosted Throwaway")

        old_entry = TrackEntry(
            source_key=f"pillows:{old_pid}",
            sheet_row=59,
            era="Deep Blue $trips",
            name="Raised Me",
            full_name_cell="Raised Me",
            notes="old",
            track_length="2:37",
            file_date="",
            first_preview="",
            leak_date="Jun 20, 2018",
            og_file_leak_date="N/A",
            track_type="Hosted Throwaway",
            available_length="Released",
            quality="SoundCloud",
            primary_url=f"https://pillows.su/f/{old_pid}",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key=gk,
            all_urls=[sc_url, f"https://pillows.su/f/{old_pid}"],
        )
        new_entry = TrackEntry(
            source_key=f"pillows:{new_pid}",
            sheet_row=59,
            era="Deep Blue $trips",
            name="Raised Me",
            full_name_cell="Raised Me",
            notes="new master",
            track_length="2:37",
            file_date="",
            first_preview="",
            leak_date="Jun 20, 2018",
            og_file_leak_date="N/A",
            track_type="Hosted Throwaway",
            available_length="Released",
            quality="SoundCloud",
            primary_url=f"https://pillows.su/f/{new_pid}",
            sheet_tab="Released",
            sheet_gid="1617341558",
            group_key=gk,
            all_urls=[f"https://pillows.su/f/{new_pid}"],
        )

        with tempfile.TemporaryDirectory() as td:
            db = FingerprintDB(Path(td) / "test.db")
            try:
                # Older row gets lower id and slightly longer duration.
                db.upsert_indexed_track(old_entry, "pillows_get", 158.0, [(1, 1), (2, 2)])
                db.upsert_indexed_track(new_entry, "pillows_get", 157.5, [(3, 3), (4, 4)])

                removed = db.dedupe_released_rows(active_source_keys={f"pillows:{new_pid}"})
                self.assertEqual(removed, 1)

                rows = db.conn.execute(
                    "SELECT source_key, all_urls_json FROM tracks WHERE status = 'indexed'"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["source_key"], f"pillows:{new_pid}")
                merged_urls = json.loads(rows[0]["all_urls_json"])
                self.assertIn(f"https://pillows.su/f/{new_pid}", merged_urls)
                self.assertIn(sc_url, merged_urls)
                self.assertNotIn(f"https://pillows.su/f/{old_pid}", merged_urls)
            finally:
                db.close()

    def test_sync_sheet_drift_url_priority_and_direct_replacement(self) -> None:
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock
        from yeat_fp.db import FingerprintDB
        from yeat_fp.sheet import TrackEntry
        from yeat_fp.sync import sync_sheet

        old_raised = "1" * 32
        new_raised = "2" * 32
        keep_old = "3" * 32
        keep_new = "4" * 32
        hello_v1_pid = "5" * 32
        hello_sc = "https://soundcloud.com/september-swiper/hello-ft-yeat"
        hello_spot = "https://open.spotify.com/track/2fNUc8zRbS6Nh6hdg7lr8u"
        raised_sc = "https://soundcloud.com/clibbbo/yeat-raised-me"

        def _make_rel_csv() -> str:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
            w.writerow(["1500", "Deep Blue $trips", "Raised Me", "Updated notes", "2:37", "Jun 20, 2018", "Hosted Throwaway", "SoundCloud", f"{raised_sc}\nhttps://pillows.su/f/{new_raised}"])
            w.writerow(["Trëndi", "Trëndi", "SeptembersRich - Hello [V1]\n(feat. Yeat)", "SC note", "2:58", "Jul 9, 2021", "Single", "SoundCloud", hello_sc])
            w.writerow(["Trëndi", "Trëndi", "SeptembersRich - Hello [V2]\n(feat. Yeat)", "Streaming mix", "2:58", "Jul 22, 2021", "Updated Mix", "Yes", hello_spot])
            w.writerow(["ADL", "ADL", "Keep Mirror", "Two mirrors live", "2:10", "Jan 1, 2025", "Album Track", "Yes", f"https://pillows.su/f/{keep_new}\nhttps://pillows.su/f/{keep_old}"])
            return buf.getvalue()

        unrel_csv = _make_csv(
            [
                ["1500", "Raised Me [V2]", 'OG file master for "Raised Me."', "2:37", "", "N/A", "Dec 10, 2026", "Dec 10, 2026", "OG File", "OG File", "Lossless", f"https://pillows.su/f/{new_raised}"],
                ["4L", "Hello [V2]", 'OG file for "Hello."', "2:58", "", "N/A", "Sep 2, 2025", "Sep 2, 2025", "OG File", "OG File", "Lossless", f"https://pillows.su/f/{hello_v1_pid}"],
            ]
        )
        rel_csv = _make_rel_csv()

        processed_keys: list[str] = []

        async def _fake_process_one(entry, client, sem, keep_audio_dir, prefer_raw):
            processed_keys.append(entry.source_key)
            return entry, "pillows_get", 157.0, [(10, 1), (20, 2)], None

        async def _fake_fetch_unrel(sheet_id, gid, allowed_lengths=None, exclude_released_exports=True, include_ytdlp=False, use_cache=True):
            return parse_unreleased_csv(unrel_csv, allowed_lengths=allowed_lengths, exclude_released_exports=exclude_released_exports, include_ytdlp=include_ytdlp)

        async def _fake_fetch_rel(sheet_id, gid, include_ytdlp=True, use_cache=True):
            return parse_released_csv(rel_csv, sheet_gid=gid, include_ytdlp=include_ytdlp)

        async def _fake_fetch_all_rel(sheet_id, gid, use_cache=True):
            return parse_all_released_yeat_rows(rel_csv, sheet_gid=gid)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "sync_test.db"
            db = FingerprintDB(db_path)
            try:
                # Seed Released rows as they looked before the live sheet update.
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"pillows:{old_raised}",
                        sheet_row=2,
                        era="Deep Blue $trips",
                        name="Raised Me",
                        full_name_cell="Raised Me",
                        notes="Old notes",
                        track_length="2:37",
                        file_date="",
                        first_preview="",
                        leak_date="Jun 20, 2018",
                        og_file_leak_date="N/A",
                        track_type="Hosted Throwaway",
                        available_length="Released",
                        quality="SoundCloud",
                        primary_url=f"https://pillows.su/f/{old_raised}",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=released_song_key("Deep Blue $trips", "Raised Me", "Hosted Throwaway"),
                        all_urls=[raised_sc, f"https://pillows.su/f/{old_raised}"],
                    ),
                    "pillows_get",
                    157.8,
                    [(1, 1)],
                )
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"pillows:{hello_v1_pid}",
                        sheet_row=3,
                        era="Trëndi",
                        name="SeptembersRich - Hello [V1]",
                        full_name_cell="SeptembersRich - Hello [V1]",
                        notes="SC note",
                        track_length="2:58",
                        file_date="",
                        first_preview="",
                        leak_date="Jul 9, 2021",
                        og_file_leak_date="N/A",
                        track_type="Single",
                        available_length="Released",
                        quality="SoundCloud",
                        primary_url=f"https://pillows.su/f/{hello_v1_pid}",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=released_song_key("Trëndi", "SeptembersRich - Hello [V1]", "Single"),
                        all_urls=[f"https://pillows.su/f/{hello_v1_pid}", hello_sc],
                    ),
                    "pillows_get",
                    178.0,
                    [(2, 2)],
                )
                # Renamed [V1] -> [V2] Updated Mix on row 4; URL must keep it matched to row 4, not row 3.
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key="ytdlp_yt:hello_v2",
                        sheet_row=99,
                        era="Trëndi",
                        name="SeptembersRich - Hello [V1]",
                        full_name_cell="SeptembersRich - Hello [V1]",
                        notes="Streaming mix",
                        track_length="2:58",
                        file_date="",
                        first_preview="",
                        leak_date="Jul 22, 2021",
                        og_file_leak_date="N/A",
                        track_type="Updated Mix",
                        available_length="Released",
                        quality="Yes",
                        primary_url="https://www.youtube.com/watch?v=hello",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key="song:released:old_hello_v2",
                        all_urls=[hello_spot],
                    ),
                    "ytdlp_yt_fallback",
                    178.0,
                    [(3, 3)],
                )
                # Second mirror row: old key is still live on the sheet, so must NOT re-download.
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"pillows:{keep_old}",
                        sheet_row=5,
                        era="ADL",
                        name="Keep Mirror",
                        full_name_cell="Keep Mirror",
                        notes="Two mirrors live",
                        track_length="2:10",
                        file_date="",
                        first_preview="",
                        leak_date="Jan 1, 2025",
                        og_file_leak_date="N/A",
                        track_type="Album Track",
                        available_length="Released",
                        quality="Yes",
                        primary_url=f"https://pillows.su/f/{keep_old}",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=released_song_key("ADL", "Keep Mirror", "Album Track"),
                        all_urls=[f"https://pillows.su/f/{keep_old}", f"https://pillows.su/f/{keep_new}"],
                    ),
                    "pillows_get",
                    130.0,
                    [(4, 4)],
                )
            finally:
                db.close()

            with (
                mock.patch("yeat_fp.sync.fetch_unreleased_tracks", side_effect=_fake_fetch_unrel),
                mock.patch("yeat_fp.sync.fetch_released_tracks", side_effect=_fake_fetch_rel),
                mock.patch("yeat_fp.sync.fetch_all_released_yeat_rows", side_effect=_fake_fetch_all_rel),
                mock.patch(
                    "yeat_fp.sync.fetch_unreleased_cell_notes",
                    new=mock.AsyncMock(return_value={"K": {}, "E": {}}),
                ),
                mock.patch(
                    "yeat_fp.downloader.probe_pillows_file_meta",
                    new=mock.AsyncMock(return_value={"content_type": "", "content_length": 0, "filename": ""}),
                ),
                mock.patch("yeat_fp.sync._process_one", side_effect=_fake_process_one),
            ):
                summary = asyncio.run(
                    sync_sheet(
                        db_path=db_path,
                        tab="all",
                        rebuild_index=False,
                        show_progress=False,
                    )
                )

            # Only Raised Me should be re-downloaded; Keep Mirror stays on keep_old.
            self.assertEqual(processed_keys, [f"pillows:{new_raised}"])
            self.assertEqual(summary.newly_indexed, 1)
            self.assertEqual(summary.pruned_stale, 1)

            db2 = FingerprintDB(db_path)
            try:
                rows = db2.conn.execute(
                    "SELECT sheet_row, name, track_type, source_key, all_urls_json FROM tracks "
                    "WHERE status = 'indexed' ORDER BY sheet_row"
                ).fetchall()
                by_row = {int(r["sheet_row"]): dict(r) for r in rows}
                self.assertEqual(set(by_row.keys()), {2, 3, 4, 5})
                self.assertEqual(by_row[2]["source_key"], f"pillows:{new_raised}")
                raised_urls = json.loads(by_row[2]["all_urls_json"])
                self.assertIn(f"https://pillows.su/f/{new_raised}", raised_urls)
                self.assertIn(raised_sc, raised_urls)
                self.assertNotIn(f"https://pillows.su/f/{old_raised}", raised_urls)

                self.assertEqual(by_row[3]["name"], "SeptembersRich - Hello [V1]")
                self.assertEqual(by_row[3]["track_type"], "Single")
                self.assertEqual(by_row[4]["name"], "SeptembersRich - Hello [V2]")
                self.assertEqual(by_row[4]["track_type"], "Updated Mix")
                self.assertEqual(by_row[5]["source_key"], f"pillows:{keep_old}")
            finally:
                db2.close()

    def test_parse_all_unreleased_yeat_rows(self) -> None:
        from yeat_fp.sheet import parse_all_unreleased_yeat_rows

        csv_text = _make_csv(
            [
                ["4L", "Missing Track\n(prod. BNYX®)", "No link yet", "2:20", "", "N/A", "Jun 1, 2021", "N/A", "Throwaway", "Confirmed", "Not Available", "Link Needed"],
                ["4L", "Solo Artist - Not Yeat", "Exclude me", "2:00", "", "N/A", "Jun 1, 2021", "N/A", "Demo", "OG File", "Lossless", "N/A"],
                ["ADL [V2]", "Rumored Song", "Snippet rumored", "", "", "N/A", "Jan 1, 2025", "N/A", "Unknown", "Rumored", "Not Available", "N/A"],
                ["", "", "Whole Spreadsheet Data", "", "", "", "", "", "Types", "Categories", "", ""],
            ]
        )
        rows = parse_all_unreleased_yeat_rows(csv_text)
        self.assertEqual([r.name for r in rows], ["Missing Track", "Rumored Song"])
        self.assertEqual(rows[0].available_length, "Confirmed")
        self.assertEqual(rows[0].source_key, "unreleased:row:2")
        self.assertEqual(rows[0].primary_url, "")
        self.assertEqual(rows[1].available_length, "Rumored")

    def test_snapshot_zip_xz_roundtrip_and_rejections(self) -> None:
        import sqlite3
        import tempfile
        import zipfile
        from pathlib import Path
        from yeat_fp.db import FingerprintDB, extract_snapshot_to_path, import_snapshot
        from yeat_fp.sheet import TrackEntry

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db_path = root / "src.db"
            with FingerprintDB(src_db_path) as db:
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key="pillows:" + "9" * 32,
                        sheet_row=10,
                        era="4L",
                        name="Snap Song",
                        full_name_cell="Snap Song",
                        notes="snapshot test",
                        track_length="2:00",
                        file_date="",
                        first_preview="",
                        leak_date="",
                        og_file_leak_date="N/A",
                        track_type="Throwaway",
                        available_length="Full",
                        quality="CD Quality",
                        primary_url="https://pillows.su/f/" + "9" * 32,
                    ),
                    "pillows_get",
                    120.0,
                    [(111, 1), (222, 2)],
                )
                zip_def = root / "snap_deflate.zip"
                zip_lzma = root / "snap_lzma.zip"
                xz_path = root / "snap.db.xz"
                db.export_snapshot(zip_def, zip_compression="deflated")
                db.export_snapshot(zip_lzma, zip_compression="lzma")
                db.export_snapshot(xz_path)

            for idx, archive in enumerate((zip_def, zip_lzma, xz_path)):
                dest = root / f"imported_{idx}.db"
                info = import_snapshot(archive, dest)
                self.assertEqual(info["indexed_tracks"], 1)
                self.assertEqual(info["total_fingerprints"], 2)

            # Reject RAR magic
            rar_path = root / "bad.rar"
            rar_path.write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 128)
            with self.assertRaisesRegex(ValueError, "RAR"):
                extract_snapshot_to_path(rar_path, root / "out_rar.db")

            # Reject Zip Slip member path
            slip_zip = root / "slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("../evil.db", b"SQLite format 3\x00" + b"\x00" * 200)
            with self.assertRaisesRegex(ValueError, "unsafe path"):
                extract_snapshot_to_path(slip_zip, root / "out_slip.db")

            # Reject valid SQLite DB missing yeat_fp tables
            foreign_db = root / "foreign.db"
            conn = sqlite3.connect(str(foreign_db))
            conn.execute("CREATE TABLE other (id INTEGER)")
            conn.commit()
            conn.close()
            with self.assertRaisesRegex(ValueError, "tracks/fingerprints"):
                extract_snapshot_to_path(foreign_db, root / "out_foreign.db")

    def test_download_with_ytdlp_handles_timeout_cleanly(self) -> None:
        import subprocess
        from unittest import mock
        from yeat_fp.downloader import DownloadError, _download_with_ytdlp

        with (
            mock.patch("yeat_fp.downloader.validate_public_http_url"),
            mock.patch("yeat_fp.downloader.shutil.which", return_value="yt-dlp"),
            mock.patch(
                "yeat_fp.downloader.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="yt-dlp", timeout=60),
            ),
        ):
            with self.assertRaisesRegex(DownloadError, "timed out"):
                _download_with_ytdlp("https://www.youtube.com/watch?v=2ZGMuOuE6Fc", max_seconds=10.0)

    def test_recording_era_and_unreleased_ytdlp_fallback(self) -> None:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["I'm So Me", "2093", "Glisten - Backends\n(feat. Yeat)", "Note", "1:57", "Apr 10, 2023", "Feature", "No", "https://soundcloud.com/senseicay/glisten-x-yeat-backends"])
        rel_res = parse_released_csv(buf.getvalue())
        self.assertEqual(len(rel_res.entries), 1)
        self.assertEqual(rel_res.entries[0].recording_era, "I'm So Me")
        self.assertEqual(rel_res.entries[0].era, "2093")
        all_rel = parse_all_released_yeat_rows(buf.getvalue())
        self.assertEqual(all_rel[0].recording_era, "I'm So Me")

        pid = "9" * 32
        unrel_csv = _make_csv(
            [
                ["ADL", "Has Pillows Too", "Note", "2:00", "", "", "", "", "Throwaway", "Full", "CD Quality", f"https://pillows.su/f/{pid}\nhttps://www.youtube.com/watch?v=abc"],
                ["ADL", "SC Only Leak", "Note", "1:30", "", "", "", "", "Throwaway", "Full", "High Quality", "https://soundcloud.com/yeat/leak"],
                ["ADL", "Unavailable YT", "Note", "1:30", "", "", "", "", "OG", "Confirmed", "Not Available", "https://www.youtube.com/watch?v=def"],
            ]
        )
        u_res = parse_unreleased_csv(unrel_csv, include_ytdlp=True)
        by_name = {e.name: e for e in u_res.entries}
        self.assertIn("Has Pillows Too", by_name)
        self.assertTrue(by_name["Has Pillows Too"].source_key.startswith("pillows:"))
        self.assertIn("SC Only Leak", by_name)
        self.assertTrue(by_name["SC Only Leak"].source_key.startswith("ytdlp:"))
        self.assertNotIn("Unavailable YT", by_name)

    def test_sync_upgrades_released_to_lossless_master_and_protects_local_rip(self) -> None:
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock
        from yeat_fp.db import FingerprintDB
        from yeat_fp.sheet import TrackEntry
        from yeat_fp.sync import _export_quality_rank, sync_sheet

        v1_pid = "1" * 32
        v2_pid = "2" * 32
        rel_dig_pid = "3" * 32
        local_master_pid = "4" * 32
        og_only_rel_pid = "5" * 32
        og_only_unrel_pid = "6" * 32

        rel_buf = io.StringIO()
        w = csv.writer(rel_buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow([
            "Lyfëstyle [V1]", "2093 (P3)", "Timë Passed [V1]",
            'OG Filename: time passed prod synthetic_MST I\nTrack 25 on 2093 (P3).',
            "2:21", "Feb 21, 2024", "Album Track", "Digital",
            f"https://pillows.su/f/{rel_dig_pid}",
        ])
        w.writerow([
            "Lyfë", "Lyfë", "Holy 1",
            'Track 9 on Lyfë.',
            "3:20", "Sep 9, 2022", "EP Track", "Yes",
            "https://open.spotify.com/track/holy1",
        ])
        w.writerow([
            "4L", "4L", "Keep OG",
            'Track 1 on 4L.',
            "2:00", "Jun 11, 2021", "Mixtape Track", "Digital",
            f"https://pillows.su/f/{og_only_rel_pid}",
        ])
        rel_csv = rel_buf.getvalue()

        unrel_csv = _make_csv(
            [
                ["Lyfëstyle [V1]", "time passed [V1]", 'OG Filename: time passed prod synthetic\nOG file for track 25 on 2093 (P3), "Timë Passed."', "2:21", "", "N/A", "Feb 20, 2024", "Feb 20, 2024", "OG File", "OG File", "CD Quality", f"https://pillows.su/f/{v1_pid}"],
                ["2093", "time passed [V2]", 'OG Filename: time passed prod synthetic_MST I\nFinal master for track 25 on 2093 (P3), "Timë Passed."', "2:21", "", "N/A", "Apr 9, 2026", "Apr 9, 2026", "Master", "OG File", "Lossless", f"https://pillows.su/f/{v2_pid}"],
                ["Lyfë", "Holy 1 [V2]", 'Master file for track 9 on Lyfë, "Holy 1."', "3:20", "", "N/A", "Sep 9, 2022", "Sep 9, 2022", "Master", "OG File", "Lossless", f"https://pillows.su/f/{local_master_pid}"],
                ["4L", "Keep OG [V1]", 'OG file for track 1 on 4L, "Keep OG."', "2:00", "", "N/A", "Jun 10, 2021", "Jun 10, 2021", "OG File", "OG File", "CD Quality", f"https://pillows.su/f/{og_only_unrel_pid}"],
            ]
        )

        # Direct unit assertion on _export_quality_rank
        all_rel = parse_all_released_yeat_rows(rel_csv)
        u_res = parse_unreleased_csv(unrel_csv, exclude_released_exports=True, include_ytdlp=False)
        exp_by_name = {e.name: e for e in u_res.released_exports}
        self.assertGreater(
            _export_quality_rank(exp_by_name["time passed [V2]"], all_rel[0]),
            _export_quality_rank(exp_by_name["time passed [V1]"], all_rel[0]),
        )

        processed_keys: list[str] = []

        async def _fake_process_one(entry, client, sem, keep_audio_dir, prefer_raw):
            processed_keys.append(entry.source_key)
            return entry, "pillows_get", 141.8, [(10, 1), (20, 2)], None

        async def _fake_fetch_unrel(sheet_id, gid, allowed_lengths=None, exclude_released_exports=True, include_ytdlp=False, use_cache=True):
            return parse_unreleased_csv(unrel_csv, allowed_lengths=allowed_lengths, exclude_released_exports=exclude_released_exports, include_ytdlp=include_ytdlp)

        async def _fake_fetch_rel(sheet_id, gid, include_ytdlp=True, use_cache=True):
            return parse_released_csv(rel_csv, sheet_gid=gid, include_ytdlp=include_ytdlp)

        async def _fake_fetch_all_rel(sheet_id, gid, use_cache=True):
            return parse_all_released_yeat_rows(rel_csv, sheet_gid=gid)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "master_upgrade.db"
            with FingerprintDB(db_path) as db:
                # Seed Released #2 as older [V1] OG File with pillows_download (higher fine src_rank than pillows_get)
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"pillows:{v1_pid}",
                        sheet_row=2,
                        era="2093 (P3)",
                        recording_era="Lyfëstyle [V1]",
                        name="Timë Passed [V1]",
                        full_name_cell="Timë Passed [V1]",
                        notes=all_rel[0].notes,
                        track_length="2:21",
                        file_date="",
                        first_preview="",
                        leak_date="Feb 21, 2024",
                        og_file_leak_date="N/A",
                        track_type="Album Track",
                        available_length="Released",
                        quality="Digital",
                        primary_url=f"https://pillows.su/f/{v1_pid}",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=all_rel[0].group_key,
                        all_urls=[f"https://pillows.su/f/{v1_pid}", f"https://pillows.su/f/{rel_dig_pid}"],
                    ),
                    "pillows_download",
                    141.8,
                    [(1, 1)],
                )
                # Seed Released #3 as local_rip (must NOT be overwritten)
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"local:{all_rel[1].group_key}",
                        sheet_row=3,
                        era="Lyfë",
                        recording_era="Lyfë",
                        name="Holy 1",
                        full_name_cell="Holy 1",
                        notes=all_rel[1].notes,
                        track_length="3:20",
                        file_date="",
                        first_preview="",
                        leak_date="Sep 9, 2022",
                        og_file_leak_date="N/A",
                        track_type="EP Track",
                        available_length="Released",
                        quality="Yes",
                        primary_url="https://open.spotify.com/track/holy1",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=all_rel[1].group_key,
                        all_urls=["https://open.spotify.com/track/holy1"],
                    ),
                    "local_rip",
                    200.0,
                    [(2, 2)],
                )
                # Seed Released #4 with its own direct link (must NOT be replaced by non-Master OG File)
                db.upsert_indexed_track(
                    TrackEntry(
                        source_key=f"pillows:{og_only_rel_pid}",
                        sheet_row=4,
                        era="4L",
                        recording_era="4L",
                        name="Keep OG",
                        full_name_cell="Keep OG",
                        notes=all_rel[2].notes,
                        track_length="2:00",
                        file_date="",
                        first_preview="",
                        leak_date="Jun 11, 2021",
                        og_file_leak_date="N/A",
                        track_type="Mixtape Track",
                        available_length="Released",
                        quality="Digital",
                        primary_url=f"https://pillows.su/f/{og_only_rel_pid}",
                        sheet_tab="Released",
                        sheet_gid="1617341558",
                        group_key=all_rel[2].group_key,
                        all_urls=[f"https://pillows.su/f/{og_only_rel_pid}"],
                    ),
                    "pillows_get",
                    120.0,
                    [(3, 3)],
                )

            with (
                mock.patch("yeat_fp.sync.fetch_unreleased_tracks", side_effect=_fake_fetch_unrel),
                mock.patch("yeat_fp.sync.fetch_released_tracks", side_effect=_fake_fetch_rel),
                mock.patch("yeat_fp.sync.fetch_all_released_yeat_rows", side_effect=_fake_fetch_all_rel),
                mock.patch(
                    "yeat_fp.sync.fetch_unreleased_cell_notes",
                    new=mock.AsyncMock(return_value={"K": {}, "E": {}}),
                ),
                mock.patch(
                    "yeat_fp.downloader.probe_pillows_file_meta",
                    new=mock.AsyncMock(return_value={"content_type": "", "content_length": 0, "filename": ""}),
                ),
                mock.patch("yeat_fp.sync._process_one", side_effect=_fake_process_one),
            ):
                summary = asyncio.run(
                    sync_sheet(
                        db_path=db_path,
                        tab="released",
                        include_ytdlp=False,
                        rebuild_index=False,
                        show_progress=False,
                    )
                )

            self.assertEqual(processed_keys, [f"pillows:{v2_pid}"])
            self.assertEqual(summary.newly_indexed, 1)
            self.assertEqual(summary.pruned_stale, 1)

            with FingerprintDB(db_path) as db2:
                rows = {
                    int(r["sheet_row"]): dict(r)
                    for r in db2.conn.execute(
                        "SELECT sheet_row, source_key, download_source, all_urls_json FROM tracks WHERE status = 'indexed'"
                    ).fetchall()
                }
                self.assertEqual(set(rows.keys()), {2, 3, 4})
                self.assertEqual(rows[2]["source_key"], f"pillows:{v2_pid}")
                tp_urls = json.loads(rows[2]["all_urls_json"])
                self.assertIn(f"https://pillows.su/f/{v2_pid}", tp_urls)
                self.assertIn(f"https://pillows.su/f/{rel_dig_pid}", tp_urls)
                self.assertNotIn(f"https://pillows.su/f/{v1_pid}", tp_urls)
                self.assertEqual(rows[3]["download_source"], "local_rip")
                self.assertEqual(rows[4]["source_key"], f"pillows:{og_only_rel_pid}")

    def test_parse_xlsx_cell_notes(self) -> None:
        import zipfile
        from yeat_fp.sheet import parse_xlsx_cell_notes

        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<commentList>"
            '<comment ref="K1"><text><t>Header note ignored</t></text></comment>'
            '<comment ref="K1256"><text><t>Properties\nCodec: MPEG-1 Audio Layer III\nBitrate: 160 kbps</t></text></comment>'
            '<comment ref="E2050"><text><t>DateTimeOriginal: 2025:04:08 22:13:46</t></text></comment>'
            '<comment ref="B5"><text><t>Other col ignored</t></text></comment>'
            "</commentList>"
            "</comments>"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/comments1.xml", xml)
        notes = parse_xlsx_cell_notes(buf.getvalue())
        self.assertEqual(
            notes,
            {
                "K": {1256: "Properties\nCodec: MPEG-1 Audio Layer III\nBitrate: 160 kbps"},
                "E": {2050: "DateTimeOriginal: 2025:04:08 22:13:46"},
            },
        )
        self.assertEqual(parse_xlsx_cell_notes(b"not a zip"), {"K": {}, "E": {}})

    def test_og_type_strict_isolation_and_physical_version_matching(self) -> None:
        from yeat_fp.sheet import TrackEntry, build_tracker_link_maps

        # OG type is NEVER treated as a Released file export
        self.assertFalse(
            is_released_file_export(
                "OG", 'OG file for the original, unedited version of "Already Rich" titled "Ard Up."'
            )
        )
        self.assertFalse(is_released_file_export("OG", 'OG file for "Safe."'))
        self.assertFalse(is_released_file_export("OG", 'OG file for "Tha Worstie," dated March 1, 2021.'))
        self.assertFalse(
            is_released_file_export(
                "OG", 'Master for track 7 on 2093 (P2), "As We Speak," seemingly without Drake.'
            )
        )
        self.assertFalse(
            is_released_file_export(
                "OG", 'MixedByTheBest mix and master for Yeat\'s single "The Bell," which seemingly contains a scrapped outro.'
            )
        )
        # Alt master phrasing excluded too
        self.assertFalse(
            is_released_file_export(
                "Master", 'Master for track 7 on 2093 (P2), "As We Speak," seemingly without Drake.'
            )
        )
        self.assertFalse(
            is_released_file_export(
                "Master", 'Master for "The Bell" with a scrapped outro.'
            )
        )

        # Build Released rows for physical/clean/track-number/feature disambiguation
        rel_buf = io.StringIO()
        w = csv.writer(rel_buf)
        w.writerow(["Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)"])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V1]", "Track 8 on the physical copies of LYFESTYLE. This version lacks vocals from Kodak Black.", "2:09", "2024", "Album Track", "Physical Release", "https://pillows.su/f/" + "1" * 32])
        w.writerow(["LYFESTYLE", "LYFESTYLE", "BË QUIET [V2]", 'Track 8 on LYFESTYLE, "BE QUIET" featuring Kodak Black.', "2:54", "2024", "Album Track", "Yes", "https://soundcloud.com/lilyeat/be-quiet"])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "FLY NITË [V1]", "Track 9 on the physical editions of DANGEROUS SUMMER. Solo version prior to FKA twigs contributions.", "2:38", "2025", "Album Track", "Physical Release", "https://pillows.su/f/" + "2" * 32])
        w.writerow(["DANGEROUS SUMMER", "DANGEROUS SUMMER", "FLY NITË [V2]", "Track 10 on DANGEROUS SUMMER.", "3:48", "2025", "Updated Mix", "Yes", "https://soundcloud.com/lilyeat/fly-nite"])
        w.writerow(["ADL", "ADL", "Dangerous House [V1]", 'Version of "Dangerous House" included in physical editions of ADL as track 8.', "3:55", "2026", "Other", "Physical Release", "https://pillows.su/f/" + "3" * 32])
        w.writerow(["ADL", "ADL", "Dangerous House [V2]", "Track 10 on ADL.", "3:52", "2026", "Album Track", "Yes", "https://soundcloud.com/lilyeat/dangerous-house"])
        w.writerow(["AftërLyfe", "DANGEROUS SUMMER", "PUT IT ONG [V1]", "Track 1 on the physical editions of DANGEROUS SUMMER with an alternate mix.", "2:38", "2025", "EP Track", "Physical Release", "https://pillows.su/f/" + "4" * 32])
        w.writerow(["AftërLyfe", "DANGEROUS SUMMER", "PUT IT ONG [V2]", "Track 1 on DANGEROUS SUMMER.", "2:37", "2025", "Updated Mix", "Yes", "https://soundcloud.com/lilyeat/put-it-ong"])
        w.writerow(["2 Alivë", "2 Alivë", "Nvr again", "Track 4 on 2 Alivë.", "2:46", "2022", "Album Track", "Yes", "https://soundcloud.com/lilyeat/nvr-again"])
        w.writerow(["2 Alivë", "2 Alivë", "On tha linë", "Track 8 on 2 Alivë.", "2:34", "2022", "Album Track", "Yes", "https://soundcloud.com/lilyeat/on-tha-line"])
        rel_rows = parse_all_released_yeat_rows(rel_buf.getvalue())

        m_bq = match_export_to_released(
            "be quiet [V4]", 'OG file for track 8 on LYFESTYLE, "BË QUIET" with Kodak Black and LAZER DIM 700 ad-libs.', "LYFESTYLE", rel_rows
        )
        self.assertEqual(m_bq.name, "BË QUIET [V2]")  # type: ignore[union-attr]

        m_fn3 = match_export_to_released(
            "FlyNite [V3]", 'Master file for the solo version of track 10 on DANGEROUS SUMMER, "FLY NITË." Pressed onto the CDs before FKA twigs.', "DANGEROUS SUMMER", rel_rows
        )
        self.assertEqual(m_fn3.name, "FLY NITË [V1]")  # type: ignore[union-attr]

        m_fn4 = match_export_to_released(
            "FlyNite [V4]", 'OG file for track 10 on DANGEROUS SUMMER, "FLY NITË" with FKA twigs.', "DANGEROUS SUMMER", rel_rows
        )
        self.assertEqual(m_fn4.name, "FLY NITË [V2]")  # type: ignore[union-attr]

        m_dh3 = match_export_to_released(
            "DANGEROUS HOUSE [V3]", 'OG file for track 10 on ADL, "Dangerous House."', "ADL", rel_rows
        )
        self.assertEqual(m_dh3.name, "Dangerous House [V2]")  # type: ignore[union-attr]

        m_pio = match_export_to_released(
            "PUT IT ONG THO [V2]", 'OG file for track 1 on DANGEROUS SUMMER, "PUT IT ONG," originally titled "PUT IT ONG THO."', "DANGEROUS SUMMER", rel_rows
        )
        self.assertEqual(m_pio.name, "PUT IT ONG [V2]")  # type: ignore[union-attr]

        # OG-type Unreleased rows appear ONLY as Tier 3 display-only alt_version links
        # (never exact_audio/Audio Source exports, even with identical URL & title).
        og_unrel = TrackEntry(
            source_key="pillows:" + "4" * 32,
            sheet_row=1534,
            era="AftërLyfe",
            name="Passed dat [V1]",
            full_name_cell="Passed dat [V1]\n(PUT IT ONG)",
            notes='Original version of track 1 on DANGEROUS SUMMER, "PUT IT ONG."',
            track_length="2:13",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="OG",
            available_length="OG File",
            quality="CD Quality",
            primary_url="https://pillows.su/f/" + "4" * 32,
            sheet_tab="Unreleased",
            all_urls=["https://pillows.su/f/" + "4" * 32],
        )
        og_nvr = TrackEntry(
            source_key="pillows:" + "5" * 32,
            sheet_row=1422,
            era="2 Alivë",
            name="nvr again [V2]",
            full_name_cell="nvr again [V2]\n(prod. Trgc & bart how)\n(Nvr again)",
            notes='Original version of track 4 on 2 Alivë, "Nvr again."',
            track_length="2:46",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="OG",
            available_length="OG File",
            quality="CD Quality",
            primary_url="https://pillows.su/f/" + "5" * 32,
            sheet_tab="Unreleased",
            all_urls=["https://pillows.su/f/" + "5" * 32],
        )
        og_otl = TrackEntry(
            source_key="pillows:" + "6" * 32,
            sheet_row=1423,
            era="2 Alivë",
            name="on tha line [V1]",
            full_name_cell="on tha line [V1]\n(prod. Dreamawake & Hue)\n(On tha linë)",
            notes='Original version of track 8 on 2 Alivë, "On tha linë."',
            track_length="2:31",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="OG",
            available_length="OG File",
            quality="CD Quality",
            primary_url="https://pillows.su/f/" + "6" * 32,
            sheet_tab="Unreleased",
            all_urls=["https://pillows.su/f/" + "6" * 32],
        )
        links = build_tracker_link_maps([og_unrel, og_nvr, og_otl], rel_rows)
        pio_v1_row = next(r.sheet_row for r in rel_rows if r.name == "PUT IT ONG [V1]")
        pio_v2_row = next(r.sheet_row for r in rel_rows if r.name == "PUT IT ONG [V2]")
        nvr_row = next(r.sheet_row for r in rel_rows if r.name == "Nvr again")
        otl_row = next(r.sheet_row for r in rel_rows if r.name == "On tha linë")

        self.assertEqual(links["unrel_to_rel"][1534]["rel_row"], pio_v2_row)
        self.assertEqual(links["unrel_to_rel"][1534]["relation"], "alt_version")
        self.assertFalse(links["unrel_to_rel"][1534]["exact_audio"])
        # Multi-version Released fan-out includes both [V1] and [V2]
        self.assertEqual(
            [x["rel_row"] for x in links["unrel_to_rels"][1534]],
            [pio_v1_row, pio_v2_row],
        )
        self.assertTrue(all(x["relation"] == "alt_version" and not x["exact_audio"] for x in links["unrel_to_rels"][1534]))

        self.assertEqual(links["unrel_to_rel"][1422]["rel_row"], nvr_row)
        self.assertEqual(links["unrel_to_rel"][1422]["relation"], "alt_version")
        self.assertFalse(links["unrel_to_rel"][1422]["exact_audio"])

        self.assertEqual(links["unrel_to_rel"][1423]["rel_row"], otl_row)
        self.assertEqual(links["unrel_to_rel"][1423]["relation"], "alt_version")
        self.assertFalse(links["unrel_to_rel"][1423]["exact_audio"])

        self.assertEqual(links["rel_to_unrel"][pio_v1_row][0]["unrel_row"], 1534)
        self.assertEqual(links["rel_to_unrel"][pio_v2_row][0]["unrel_row"], 1534)
        self.assertEqual(links["rel_to_unrel"][nvr_row][0]["unrel_row"], 1422)
        self.assertEqual(links["rel_to_unrel"][otl_row][0]["unrel_row"], 1423)

        # Master export for [V2] shows exact_audio=True on [V2] and display-only on [V1]
        ptsog_v4 = TrackEntry(
            source_key="pillows:" + "7" * 32,
            sheet_row=2137,
            era="DANGEROUS SUMMER",
            name="PTSOG [V4]",
            full_name_cell="PTSOG [V4]\n(PUT IT ONG)",
            notes='Master file for track 1 on DANGEROUS SUMMER, "PUT IT ONG."',
            track_length="2:37",
            file_date="",
            first_preview="",
            leak_date="",
            og_file_leak_date="N/A",
            track_type="Master",
            available_length="OG File",
            quality="Lossless",
            primary_url="https://pillows.su/f/" + "7" * 32,
            sheet_tab="Unreleased",
            all_urls=["https://pillows.su/f/" + "7" * 32],
        )
        links2 = build_tracker_link_maps(
            [og_unrel, ptsog_v4],
            rel_rows,
            db_by_source_key={
                "pillows:" + "7" * 32: {"sheet_tab": "Released", "sheet_row": pio_v2_row}
            },
        )
        v2_map = {x["unrel_row"]: x for x in links2["rel_to_unrel"][pio_v2_row]}
        v1_map = {x["unrel_row"]: x for x in links2["rel_to_unrel"][pio_v1_row]}
        self.assertEqual(set(v2_map.keys()), {2137, 1534})
        self.assertEqual(set(v1_map.keys()), {2137, 1534})
        self.assertEqual(v2_map[2137]["relation"], "master_export")
        self.assertTrue(v2_map[2137]["exact_audio"])
        self.assertEqual(v1_map[2137]["relation"], "alt_version")
        self.assertFalse(v1_map[2137]["exact_audio"])
        self.assertEqual(v1_map[1534]["relation"], "alt_version")
        self.assertFalse(v1_map[1534]["exact_audio"])

        # Physical Release download label + master override
        from yeat_fp.metadata import enrich_track_payload

        phys_payload = {
            "sheet_tab": "Released",
            "name": "PUT IT ONG [V1]",
            "era": "DANGEROUS SUMMER",
            "available_length": "Released",
            "quality": "Physical Release",
            "primary_url": "https://pillows.su/f/" + "4" * 32,
            "all_urls": ["https://pillows.su/f/" + "4" * 32],
        }
        self.assertEqual(
            enrich_track_payload(phys_payload)["parsed"]["download_label"],
            "Physical Release Rip",
        )
        self.assertEqual(
            enrich_track_payload(
                phys_payload,
                leaked_master={
                    "same_audio": True,
                    "track_type": "Master",
                    "quality": "Lossless",
                    "url": "https://pillows.su/f/" + "4" * 32,
                    "all_urls": ["https://pillows.su/f/" + "4" * 32],
                },
            )["parsed"]["download_label"],
            "Master · Lossless",
        )

    def test_select_best_pillows_urls_prefers_lossless_and_og_filename(self) -> None:
        import asyncio
        from unittest import mock
        from yeat_fp.downloader import select_best_pillows_urls

        p_mp3 = "a" * 32
        p_wav = "b" * 32
        p_aac = "c" * 32
        p_alac = "d" * 32
        p_og_mp3 = "e" * 32
        p_other_mp3 = "f" * 32

        fake_meta = {
            p_mp3: {"content_type": "audio/mpeg", "content_length": 6_000_000, "filename": "01 Track 1.mp3"},
            p_wav: {"content_type": "audio/wav", "content_length": 28_000_000, "filename": "01 Track 1.wav"},
            p_aac: {"content_type": "audio/mp4", "content_length": 3_000_000, "filename": "song.m4a"},
            p_alac: {"content_type": "audio/mp4", "content_length": 22_000_000, "filename": "song_alac.m4a"},
            p_og_mp3: {"content_type": "audio/mpeg", "content_length": 5_000_000, "filename": "exact_og_name.mp3"},
            p_other_mp3: {"content_type": "audio/mpeg", "content_length": 7_000_000, "filename": "reencode.mp3"},
        }

        async def _fake_probe(_client, pid):
            return dict(fake_meta.get(pid, {"content_type": "", "content_length": 0, "filename": ""}))

        with mock.patch("yeat_fp.downloader.probe_pillows_file_meta", side_effect=_fake_probe):
            # Physical rip: WAV beats MP3 even when MP3 is listed first
            out_phys = asyncio.run(
                select_best_pillows_urls(
                    [f"https://pillows.su/f/{p_mp3}", f"https://pillows.su/f/{p_wav}", "https://imgur.gg/f/xyz"],
                    quality="Physical Release",
                    notes="Track 1 on physical CD.",
                )
            )
            self.assertEqual(
                out_phys,
                [f"https://pillows.su/f/{p_wav}", f"https://pillows.su/f/{p_mp3}", "https://imgur.gg/f/xyz"],
            )

            # Digital: lossless WAV beats lossy OG Filename MP3
            out_dig = asyncio.run(
                select_best_pillows_urls(
                    [f"https://pillows.su/f/{p_og_mp3}", f"https://pillows.su/f/{p_wav}"],
                    quality="Digital",
                    notes="OG Filename: exact_og_name",
                )
            )
            self.assertEqual(out_dig[0], f"https://pillows.su/f/{p_wav}")

            # ALAC M4A beats AAC M4A
            out_alac = asyncio.run(
                select_best_pillows_urls(
                    [f"https://pillows.su/f/{p_aac}", f"https://pillows.su/f/{p_alac}"],
                    track_length="2:30",
                )
            )
            self.assertEqual(out_alac[0], f"https://pillows.su/f/{p_alac}")

            # Same lossy tier: OG Filename breaks tie over larger non-OG MP3
            out_og = asyncio.run(
                select_best_pillows_urls(
                    [f"https://pillows.su/f/{p_other_mp3}", f"https://pillows.su/f/{p_og_mp3}"],
                    notes="OG Filename: exact_og_name",
                )
            )
            self.assertEqual(out_og[0], f"https://pillows.su/f/{p_og_mp3}")

        # All probes failing -> original order preserved
        async def _empty_probe(_client, _pid):
            return {"content_type": "", "content_length": 0, "filename": ""}

        with mock.patch("yeat_fp.downloader.probe_pillows_file_meta", side_effect=_empty_probe):
            orig = [f"https://pillows.su/f/{p_mp3}", f"https://pillows.su/f/{p_wav}"]
            self.assertEqual(asyncio.run(select_best_pillows_urls(orig)), orig)

    def test_promoted_export_allowlist_is_pair_only(self) -> None:
        self.assertTrue(
            is_released_file_export(
                "Master",
                'MixedByTheBest mix and master for Yeat\'s single "The Bell" with no outro.',
                source_key="imgur:gVkEGaC",
            )
        )
        self.assertFalse(
            is_released_file_export(
                "Master",
                'MixedByTheBest mix and master for Yeat\'s single "Other" with no outro.',
                source_key="imgur:other123",
            )
        )
        csv_text = _make_csv(
            [
                [
                    "ADL [V2]",
                    "The Bell [V5]\n(prod. Synthetic, Primo & Cai Burns)",
                    'MixedByTheBest mix and master for Yeat\'s single "The Bell" with no outro.',
                    "2:45",
                    "Apr 8, 2025",
                    "N/A",
                    "Sep 28, 2026",
                    "Sep 28, 2026",
                    "Master",
                    "OG File",
                    "Lossless",
                    "https://imgur.gg/f/gVkEGaC",
                ],
                [
                    "ADL [V2]",
                    "Other Song [V2]",
                    'MixedByTheBest mix and master for Yeat\'s single "Other Song" with no outro.',
                    "2:40",
                    "Apr 8, 2025",
                    "N/A",
                    "Sep 28, 2026",
                    "Sep 28, 2026",
                    "Master",
                    "OG File",
                    "Lossless",
                    "https://imgur.gg/f/other99",
                ],
            ]
        )
        res = parse_unreleased_csv(csv_text, exclude_released_exports=True)
        self.assertEqual([e.source_key for e in res.released_exports], ["imgur:gVkEGaC"])
        self.assertEqual([e.source_key for e in res.entries], ["imgur:other99"])

    def test_conflicting_sources_row_is_indexed_and_searchable(self) -> None:
        from yeat_fp.sheet import parse_all_unreleased_yeat_rows

        pid1 = "a" * 32
        pid2 = "b" * 32
        csv_text = _make_csv(
            [
                [
                    "ADL [V3]",
                    "Lil Yachty & Yeat - 4 and a 5\n(ride or die, Hole In His Eye)",
                    "It is unconfirmed which file is the real one.",
                    "",
                    "",
                    "Oct 30, 2025",
                    "Dec 22, 2026",
                    "N/A",
                    "Throwaway",
                    "Conflicting Sources",
                    "CD Quality",
                    f"https://pillows.su/f/{pid1}\nhttps://pillows.su/f/{pid2}",
                ],
            ]
        )
        entries = parse_unreleased_csv(csv_text).entries
        self.assertEqual(
            [e.source_key for e in entries], [f"pillows:{pid1}", f"pillows:{pid2}"]
        )
        self.assertEqual(len({e.group_key for e in entries}), 1)

        rows = parse_all_unreleased_yeat_rows(csv_text)
        self.assertEqual([r.name for r in rows], ["Lil Yachty & Yeat - 4 and a 5"])
        self.assertEqual(rows[0].available_length, "Conflicting Sources")


if __name__ == "__main__":
    unittest.main()
