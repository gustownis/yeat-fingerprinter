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
from yeat_fp.listen import parse_dshow_audio_devices, pick_default_device
from yeat_fp.sheet import (
    format_display_name,
    has_yeat_vocals,
    is_released_file_export,
    match_export_to_released,
    parse_all_released_yeat_rows,
    parse_released_csv,
    parse_unreleased_csv,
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
        # Pillows Released track
        writer.writerow(["2 Alive", "2 Alivë", "Poppin", "note", "2:47", "Feb 18, 2022", "Album Track", "Yes", f"https://open.spotify.com/track/xyz\nhttps://pillows.su/f/{pid}"])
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

    def test_dshow_device_parsing_and_loopback_priority(self) -> None:
        sample = (
            '[in#0 @ 000001] "Integrated Camera" (video)\n'
            '[in#0 @ 000001]   Alternative name\n'
            '"@device_pnp_cam"\n'
            '[in#0 @ 000001] "Microphone Array (Realtek(R) Audio)" (audio)\n'
            '[in#0 @ 000001]   Alternative name\n'
            '"@device_cm_mic1"\n'
            '[in#0 @ 000001] "Loop-back 1/2 (Audient iD4)" (audio)\n'
            '[in#0 @ 000001]   Alternative name\n'
            '"@device_cm_loop1"\n'
        )
        devs = parse_dshow_audio_devices(sample)
        self.assertEqual(len(devs), 2)
        self.assertFalse(devs[0].is_loopback)
        self.assertEqual(devs[0].alt_name, "@device_cm_mic1")
        self.assertTrue(devs[1].is_loopback)
        self.assertEqual(devs[1].alt_name, "@device_cm_loop1")

        loop_pick = pick_default_device(devs, prefer_loopback=True)
        self.assertIsNotNone(loop_pick)
        assert loop_pick is not None
        self.assertEqual(loop_pick.name, "Loop-back 1/2 (Audient iD4)")

        mic_pick = pick_default_device(devs, prefer_loopback=False)
        assert mic_pick is not None
        self.assertEqual(mic_pick.name, "Microphone Array (Realtek(R) Audio)")


if __name__ == "__main__":
    unittest.main()
