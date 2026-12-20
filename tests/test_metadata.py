"""Unit tests for yeat_fp.metadata parsing, covers, URL categorization, and filenames."""

from __future__ import annotations

import unittest

from yeat_fp.metadata import (
    build_download_filename,
    categorize_urls,
    enrich_track_payload,
    parse_name_cell,
    parse_notes,
    resolve_era_cover,
)


class TestMetadata(unittest.TestCase):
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

        empty = parse_notes("")
        self.assertEqual(empty["og_filename"], "")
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


if __name__ == "__main__":
    unittest.main()
