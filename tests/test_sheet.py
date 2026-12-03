"""Unit tests for Google Sheet CSV parsing, grouping, and Yeat-vocals filtering."""

from __future__ import annotations

import csv
import io
import unittest

from yeat_fp.sheet import format_display_name, has_yeat_vocals, parse_unreleased_csv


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
                ["ADL [V2]", "The Bell [V5]", "note", "2:45", "", "", "", "", "OG File", "OG File", "Lossless", "https://imgur.gg/f/gVkEGaC"],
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


if __name__ == "__main__":
    unittest.main()
