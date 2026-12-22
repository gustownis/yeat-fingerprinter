"""Unit tests for yeat_fp.metadata parsing, covers, URL categorization, and filenames."""

from __future__ import annotations

import unittest

from yeat_fp.metadata import (
    build_download_filename,
    categorize_urls,
    enrich_track_payload,
    parse_cell_properties,
    parse_name_cell,
    parse_notes,
    resolve_era_cover,
)


class TestMetadata(unittest.TestCase):
    def test_only_a_prod_credit_counts_as_a_producer(self) -> None:
        for credit in ("prod. X", "prod.X", "prod X", "Prod. by X", "prod by X", "prod.by X"):
            parsed = parse_name_cell(f"Song\n({credit})")
            self.assertEqual((parsed["producers"], parsed["alt_names"]), (["X"], []), credit)
        for other in ("Prodigy Remix", "Prodigal Son"):
            parsed = parse_name_cell(f"Song\n({other})")
            self.assertEqual((parsed["producers"], parsed["alt_names"]), ([], [other]), other)

    def test_parse_name_cell_variants(self) -> None:
        solo = parse_name_cell("🏆 Are you serious\n(prod. DKanee & BenjiCold)\n(Siri, hello, Serious)")
        self.assertEqual(solo["tier_badge"], "Grail")
        self.assertEqual(solo["title"], "Are you serious")
        self.assertEqual(solo["artist"], "Yeat")
        self.assertEqual(solo["producers"], ["DKanee & BenjiCold"])
        self.assertEqual(solo["alt_names"], ["Siri", "hello", "Serious"])
        self.assertIsNone(solo["version_tag"])

        collab = parse_name_cell(
            "Drake - IDGAF [V2]\n(feat. Yeat) (prod. BNYX®, Sebastian Shah)\n(idgaf, IDBGNF)"
        )
        self.assertEqual(collab["artist"], "Drake")
        self.assertEqual(collab["title"], "IDGAF")
        self.assertEqual(collab["version_tag"], "V2")
        self.assertEqual(collab["features"], ["Yeat"])
        self.assertEqual(collab["producers"], ["BNYX®, Sebastian Shah"])
        self.assertEqual(collab["alt_names"], ["idgaf", "IDBGNF"])
        self.assertIsNone(collab["tier_badge"])

        best_of = parse_name_cell("⭐️ out of my hands [V3]\n(with Don Toliver) (prod. Synthetic)")
        self.assertEqual(best_of["tier_badge"], "Best Of")
        self.assertEqual(best_of["version_tag"], "V3")
        self.assertEqual(best_of["features"], ["Don Toliver"])
        self.assertEqual(best_of["producers"], ["Synthetic"])

        special = parse_name_cell("✨ some track\n(Alt One)")
        self.assertEqual(special["tier_badge"], "Special")
        self.assertEqual(special["alt_names"], ["Alt One"])

        untitled = parse_name_cell("???\n(prod. Woodpecker)\n(Eyes Closed, Late Night)")
        self.assertEqual(untitled["title"], "???")
        self.assertEqual(untitled["producers"], ["Woodpecker"])
        self.assertEqual(untitled["alt_names"], ["Eyes Closed", "Late Night"])

    def test_parse_notes_headers_and_body(self) -> None:
        p1 = parse_notes("OG Filename: Grind_master_final.wav\nDated July 16, 2017.\nLeaked in 2024.")
        self.assertEqual(p1["og_filename_label"], "OG Filename")
        self.assertEqual(p1["og_filename"], "Grind_master_final.wav")
        self.assertEqual(p1["notes_body"], "Dated July 16, 2017.\nLeaked in 2024.")

        p2 = parse_notes("OG Filename (Partial): king god me prod synth...\nRecorded for ADL.")
        self.assertEqual(p2["og_filename_label"], "OG Filename (Partial)")
        self.assertEqual(p2["og_filename"], "king god me prod synth...")
        self.assertEqual(p2["notes_body"], "Recorded for ADL.")

        p3 = parse_notes("Alternate Filename: YEAT - Cant See HOOK\nHook only demo.")
        self.assertEqual(p3["og_filename_label"], "Alternate Filename")
        self.assertEqual(p3["og_filename"], "YEAT - Cant See HOOK")
        self.assertEqual(p3["notes_body"], "Hook only demo.")

        p4 = parse_notes("Rumored OG Filename: yeat x ly - ho tel\nHas a different intro.")
        self.assertEqual(p4["og_filename_label"], "Rumored OG Filename")
        self.assertEqual(p4["og_filename"], "yeat x ly - ho tel")
        self.assertEqual(p4["notes_body"], "Has a different intro.")

        # Every filename line is listed, and the first one stays the main one.
        p5 = parse_notes(
            "OG Filename: Grind v2\nAlternate Filename (Partial): grind...\n"
            "Alternate FIlename: grind mix2\nDated 2017.\nHis filename: unknown."
        )
        self.assertEqual(
            p5["filenames"],
            [
                {"label": "OG Filename", "name": "Grind v2"},
                {"label": "Alternate Filename (Partial)", "name": "grind..."},
                {"label": "Alternate Filename", "name": "grind mix2"},
            ],
        )
        self.assertEqual(p5["og_filename"], "Grind v2")
        self.assertEqual(p5["notes_body"], "Dated 2017.\nHis filename: unknown.")

        empty = parse_notes("")
        self.assertEqual(empty["og_filename"], "")
        self.assertEqual(empty["filenames"], [])
        self.assertEqual(empty["notes_body"], "")

    def test_resolve_era_cover_fallbacks(self) -> None:
        self.assertTrue(resolve_era_cover("2093").startswith("https://"))
        self.assertEqual(resolve_era_cover("2093 (P2)"), resolve_era_cover("2093"))
        self.assertEqual(resolve_era_cover("2093 (P3)"), resolve_era_cover("2093"))
        self.assertEqual(resolve_era_cover("Up 2 Më"), resolve_era_cover("Up 2 Më [V3]"))
        self.assertEqual(resolve_era_cover("Trëndi"), resolve_era_cover("Trendi"))
        self.assertEqual(resolve_era_cover("LYFESTYLE"), resolve_era_cover("LYFESTYLE [V2]"))
        self.assertEqual(resolve_era_cover("ADL (Deluxe)"), resolve_era_cover("ADL [V3]"))
        self.assertEqual(resolve_era_cover("2 Alivë (Geëk Pack)"), resolve_era_cover("2 Alivë (Geek Pack)"))
        self.assertEqual(
            resolve_era_cover("Slime In Da City"),
            "https://i1.sndcdn.com/artworks-000442852935-a0twto-original.jpg",
        )
        self.assertEqual(
            resolve_era_cover("Collaboration with 2kthagoon"),
            "https://i1.sndcdn.com/artworks-000442852935-a0twto-original.jpg",
        )
        self.assertEqual(
            resolve_era_cover("Lyfëstyle [V1]"),
            "https://i.ibb.co/sJVTZx8x/Lyfe-style-V1-jpg-filename-UTF-8-Lyfe-style-V1.jpg",
        )
        self.assertEqual(resolve_era_cover("Ongoing"), "")
        self.assertEqual(resolve_era_cover("Nonexistent Era 9999"), "")

    def test_categorize_urls_and_enrich(self) -> None:
        urls = [
            "https://pillows.su/f/11111111111111111111111111111111",
            "https://open.spotify.com/track/abc",
            "https://music.apple.com/us/song/test/123",
            "https://soundcloud.com/lilyeat/test",
            "https://youtu.be/xyz",
            "https://yeat.lnk.to/Talk",
            "https://open.spotify.com/track/abc",  # duplicate
        ]
        links = categorize_urls(urls[0], urls)
        platforms = [item["platform"] for item in links]
        self.assertEqual(
            platforms, ["pillows", "spotify", "apple", "soundcloud", "youtube", "smartlink"]
        )

        # Released row without own direct link becomes downloadable via leaked master
        rel_only = {
            "track_id": 9,
            "name": "Talk",
            "full_name_cell": "Talk\n(prod. BNYX®)",
            "era": "Lyfë",
            "sheet_tab": "Released",
            "available_length": "Released",
            "quality": "Yes",
            "primary_url": "https://open.spotify.com/track/0ypjMI7vHiDP4sLB1C0Qna",
            "all_urls": ["https://open.spotify.com/track/0ypjMI7vHiDP4sLB1C0Qna"],
            "notes": "",
        }
        enriched_none = enrich_track_payload(rel_only)
        self.assertFalse(enriched_none["parsed"]["downloadable"])

        enriched_master = enrich_track_payload(
            rel_only,
            leaked_master={
                "url": "https://pillows.su/f/22222222222222222222222222222222",
                "all_urls": ["https://pillows.su/f/22222222222222222222222222222222"],
                "label": "Leaked Master",
                "quality": "Lossless",
                "available_length": "OG File",
                "sheet_url": "https://docs.google.com/spreadsheets/d/x",
                "sheet_row": 55,
                "name": "Talk [V2]",
            },
        )
        self.assertTrue(enriched_master["parsed"]["downloadable"])
        self.assertEqual(enriched_master["parsed"]["download_label"], "Leaked Master")
        self.assertTrue(
            any(ln["label"] == "Leaked Master" for ln in enriched_master["parsed"]["links"])
        )

        # Released SoundCloud row with direct pillows.su link should not badge download as "SoundCloud"
        rel_sc_direct = {
            "track_id": 10,
            "name": "Flawless",
            "full_name_cell": "Flawless",
            "era": "Hold Ön",
            "sheet_tab": "Released",
            "available_length": "Released",
            "quality": "SoundCloud",
            "primary_url": "https://pillows.su/f/33333333333333333333333333333333",
            "all_urls": [
                "https://pillows.su/f/33333333333333333333333333333333",
                "https://soundcloud.com/lilyeat/flawless",
            ],
            "notes": "",
        }
        enriched_sc = enrich_track_payload(rel_sc_direct)
        self.assertTrue(enriched_sc["parsed"]["downloadable"])
        self.assertEqual(enriched_sc["parsed"]["download_label"], "Original File")

    def test_recording_era_cover_priority_and_distinct_flag(self) -> None:
        glisten = {
            "track_id": 1825,
            "name": "Glisten - Backends",
            "full_name_cell": "Glisten - Backends\n(feat. Yeat)",
            "era": "2093",
            "recording_era": "I'm So Me",
            "sheet_tab": "Released",
            "available_length": "Released",
            "quality": "No",
            "primary_url": "https://soundcloud.com/senseicay/glisten-x-yeat-backends",
            "all_urls": ["https://soundcloud.com/senseicay/glisten-x-yeat-backends"],
            "notes": "",
        }
        enriched = enrich_track_payload(glisten)
        self.assertEqual(enriched["recording_era"], "I'm So Me")
        self.assertTrue(enriched["parsed"]["has_distinct_recording_era"])
        self.assertEqual(enriched["parsed"]["cover_url"], resolve_era_cover("2093"))

        # Falls back to Recording Era cover when Release Era has no cover art
        fallback = dict(glisten, era="Ongoing", recording_era="I'm So Me")
        enriched_fb = enrich_track_payload(fallback)
        self.assertEqual(enriched_fb["parsed"]["cover_url"], resolve_era_cover("I'm So Me"))

        # Same recording and release era -> has_distinct_recording_era is False
        same = dict(glisten, recording_era="2093")
        enriched_same = enrich_track_payload(same)
        self.assertFalse(enriched_same["parsed"]["has_distinct_recording_era"])

    def test_build_download_filename_sanitizes_and_dedupes_ext(self) -> None:
        t1 = {
            "name": "Grind",
            "full_name_cell": "Grind",
            "notes": "OG Filename: Grind: final/v1*.wav\nInfo.",
        }
        self.assertEqual(build_download_filename(t1, ".wav"), "Grind_ final_v1_.wav")

        # Truncated OG filename falls back to Artist - Title [Ver]
        t2 = {
            "name": "king god me [V1]",
            "full_name_cell": "king god me [V1]\n(prod. Synthetic)",
            "notes": "OG Filename (Partial): king god me prod synth...\nRecorded for ADL.",
        }
        self.assertEqual(build_download_filename(t2, ".mp3"), "Yeat - king god me [V1].mp3")

    def test_parse_cell_properties_and_enrich_inheritance(self) -> None:
        raw_q = (
            "Properties\n"
            "Codec: MPEG-1 Audio Layer III\n"
            "Bitrate: 160 kbps\n"
            "Frequency: 44100 Hz\n"
            "ID3Size: 4096\n"
            "Encode\xa0Settingsr: Logic Pro X 10.5.1\n"
            "Sample Rate: 44100 Hz\n"
            "Custom Flag"
        )
        props = parse_cell_properties(raw_q, default_label="File Property")
        self.assertEqual(
            props,
            [
                {"label": "Codec", "value": "MPEG-1 Audio Layer III"},
                {"label": "Bitrate", "value": "160 kbps"},
                {"label": "Sample Rate", "value": "44100 Hz"},
                {"label": "ID3 Size", "value": "4096"},
                {"label": "Encoder Settings", "value": "Logic Pro X 10.5.1"},
                {"label": "File Property", "value": "Custom Flag"},
            ],
        )

        # Direct Unreleased track
        unrel = {
            "track_id": 1,
            "name": "Demo",
            "full_name_cell": "Demo",
            "era": "Up 2 Më [V1]",
            "sheet_tab": "Unreleased",
            "available_length": "OG File",
            "quality": "CD Quality",
            "quality_note": raw_q,
            "file_date_note": "DateTimeOriginal: 2025:04:08 22:13:46",
            "primary_url": "https://pillows.su/f/" + "1" * 32,
            "all_urls": ["https://pillows.su/f/" + "1" * 32],
            "notes": "",
        }
        enr_u = enrich_track_payload(unrel)
        self.assertEqual(len(enr_u["parsed"]["file_properties"]), 6)
        self.assertEqual(
            enr_u["parsed"]["file_date_properties"],
            [{"label": "DateTimeOriginal", "value": "2025:04:08 22:13:46"}],
        )

        # Released track inherits file properties from same_audio leaked master
        rel = {
            "track_id": 2,
            "name": "MISS MY DAWG",
            "full_name_cell": "MISS MY DAWG",
            "era": "COCOON",
            "sheet_tab": "Released",
            "available_length": "Released",
            "quality": "Yes",
            "primary_url": "https://pillows.su/f/" + "2" * 32,
            "all_urls": ["https://pillows.su/f/" + "2" * 32],
            "notes": "",
        }
        enr_r = enrich_track_payload(
            rel,
            leaked_master={
                "url": "https://pillows.su/f/" + "2" * 32,
                "all_urls": ["https://pillows.su/f/" + "2" * 32],
                "label": "Leaked Master",
                "quality": "Lossless",
                "track_type": "Master",
                "same_audio": True,
                "quality_note": "Properties\nCodec: PCM\nSample Rate: 48000 Hz",
                "file_date_note": "CreateDate: 2026:01:01 12:00:00",
            },
        )
        self.assertEqual(
            enr_r["parsed"]["file_properties"],
            [
                {"label": "Codec", "value": "PCM"},
                {"label": "Sample Rate", "value": "48000 Hz"},
            ],
        )
        self.assertEqual(
            enr_r["parsed"]["file_date_properties"],
            [{"label": "Create Date", "value": "2026:01:01 12:00:00"}],
        )


if __name__ == "__main__":
    unittest.main()
