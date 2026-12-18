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

        res = parse_unreleased_csv(csv_text)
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
        self.assertTrue(
            is_released_file_export(
                "OG",
                'Pre-mp3cut.net export of track 8 on 4L, "Off Tha Lot," originally titled "Right side."',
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

        # Test Unreleased CSV excludes OG File / Pre-mp3cut into released_exports
        pid_og = "7" * 32
        pid_demo = "8" * 32
        unrel_csv = _make_csv(
            [
                ["4L", "Right side [V1]\n(Off Tha Lot)", 'Pre-mp3cut.net export of track 8 on 4L, "Off Tha Lot."', "2:03", "", "", "", "", "OG", "OG File", "CD Quality", f"https://pillows.su/f/{pid_og}"],
                ["4L", "Some Demo", "Original unreleased demo.", "2:10", "", "", "", "", "Demo", "OG File", "CD Quality", f"https://pillows.su/f/{pid_demo}"],
            ]
        )
        parsed = parse_unreleased_csv(unrel_csv)
        self.assertEqual(len(parsed.entries), 1)
        self.assertEqual(parsed.entries[0].name, "Some Demo")
        self.assertEqual(len(parsed.released_exports), 1)
        self.assertEqual(parsed.released_exports[0].name, "Right side [V1]")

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


if __name__ == "__main__":
    unittest.main()
