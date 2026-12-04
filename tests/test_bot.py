"""Dry-run tests for Discord bot command registration and embed formatting."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

import discord
from discord.ext import commands

from yeat_fp.api import IdentifyResponse, TimelineResponse, TimelineSegment
from yeat_fp.bot import (
    YeatIdentifyCog,
    build_identify_embed,
    build_sync_log_embed,
    build_timeline_embed,
    extract_first_url,
)
from yeat_fp.db import MatchResult
from yeat_fp.sync import SyncSummary


def _sample_match(
    name: str = "Grind",
    hits: int = 42,
    pct: float = 95.4,
    confident: bool = True,
    link_index: int = 1,
    link_count: int = 1,
) -> MatchResult:
    return MatchResult(
        track_id=1,
        source_key="pillows:" + ("a" * 32),
        sheet_row=4,
        name=name,
        era="530",
        available_length="OG File",
        quality="Lossless",
        track_type="Throwaway",
        track_length="2:20",
        leak_date="Sep 9, 2024",
        og_file_leak_date="Aug 12, 2025",
        notes="X" * 600,
        primary_url="https://pillows.su/f/" + ("a" * 32),
        sheet_url="https://docs.google.com/spreadsheets/d/test/edit?gid=1#gid=1&range=B4",
        aligned_hits=hits,
        exact_hits=hits - 4,
        total_hits=hits + 10,
        match_time_sec=65.2,
        accuracy_pct=pct,
        confidence="high" if confident else "low",
        is_confident=confident,
        group_key="song:pillows:" + ("a" * 32),
        link_index=link_index,
        link_count=link_count,
    )


class TestDiscordBot(unittest.TestCase):
    def test_build_identify_embed_confident_and_truncation(self) -> None:
        m1 = _sample_match("Grind", hits=42, pct=95.4, confident=True, link_index=2, link_count=4)
        m2 = _sample_match("Grind [V2]", hits=18, pct=38.0, confident=True)
        resp = IdentifyResponse(
            matched=True,
            best=m1,
            candidates=[m1, m2],
            query_duration_sec=10.0,
            query_landmarks=400,
            elapsed_ms=12.4,
            speed_factor=1.15,
        )
        embed = build_identify_embed(resp)
        self.assertEqual(embed.title, "Grind")
        self.assertLessEqual(len(embed.title or ""), 256)
        sheet_field = next(f for f in embed.fields if f.name == "Sheet")
        self.assertEqual(sheet_field.value, "Unreleased")
        acc_field = next(f for f in embed.fields if f.name == "Accuracy")
        self.assertIn("%", acc_field.value)
        self.assertIn("1.15x sped up", acc_field.value)
        self.assertNotIn("hits", acc_field.value)
        avail_field = next(f for f in embed.fields if f.name == "Availability")
        self.assertIn("Clip 2/4", avail_field.value)
        links_field = next(f for f in embed.fields if f.name == "Links")
        self.assertIn("&range=B4", links_field.value)
        self.assertIn("Unreleased Row #4", links_field.value)
        self.assertIn("Matched Clip (2/4)", links_field.value)
        notes_field = next(f for f in embed.fields if f.name == "Notes")
        self.assertLessEqual(len(notes_field.value), 300)
        other_field = next(f for f in embed.fields if f.name == "Other Close Versions")
        self.assertIn("Unreleased", other_field.value)

    def test_build_identify_embed_no_match(self) -> None:
        weak = _sample_match("Weak Candidate", hits=4, pct=2.5, confident=False)
        resp = IdentifyResponse(
            matched=False,
            best=weak,
            candidates=[weak],
            query_duration_sec=8.0,
            query_landmarks=250,
            elapsed_ms=9.1,
        )
        embed = build_identify_embed(resp)
        self.assertEqual(embed.title, "No Confident Match Found")
        self.assertTrue(
            any(f.name == "Closest Candidates (Low Confidence)" for f in embed.fields)
        )

    def test_cog_dropin_registers_commands(self) -> None:
        async def _check() -> list[str]:
            with tempfile.TemporaryDirectory() as tmpdir:
                db_path = Path(tmpdir) / "bot_test.db"
                bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
                cog = YeatIdentifyCog(bot, db_path=db_path)
                await bot.add_cog(cog)
                try:
                    return [cmd.name for cmd in bot.tree.get_commands()]
                finally:
                    await bot.remove_cog(cog.qualified_name)
                    await bot.close()

        names = asyncio.run(_check())
        self.assertIn("identify", names)
        self.assertIn("timeline", names)
        self.assertIn("stats", names)
        self.assertIn("sync", names)
        self.assertIn("Identify Song", names)

    def test_build_timeline_embed(self) -> None:
        m = _sample_match("Off Tha Lot", hits=40, pct=64.2, confident=True)
        m.sheet_tab = "Released"
        m.era = "4L"
        tl = TimelineResponse(
            duration_sec=120.0,
            segments=[TimelineSegment(start_sec=0.0, end_sec=35.0, match=m, speed_factor=1.12)],
            elapsed_ms=140.0,
        )
        embed = build_timeline_embed(tl)
        self.assertIn("1 song", embed.title or "")
        self.assertIn("Off Tha Lot", embed.description or "")
        self.assertIn("Released", embed.description or "")
        self.assertIn("1.12x", embed.description or "")

        empty_embed = build_timeline_embed(TimelineResponse(duration_sec=30.0, segments=[], elapsed_ms=20.0))
        self.assertEqual(empty_embed.title, "No Songs Matched in Timeline")

    def test_build_sync_log_embed(self) -> None:
        noop = SyncSummary(100, 5, 2, 100, 0, 0, 0, 0, 0)
        self.assertIsNone(build_sync_log_embed(noop))

        sync_res = SyncSummary(
            total_matching_length=100,
            excluded_non_yeat=5,
            skipped_no_link=2,
            already_indexed=98,
            newly_indexed=2,
            failed=0,
            skipped_previous_failures=0,
            total_landmarks_added=45000,
            pruned_stale=1,
            newly_indexed_tracks=[
                {
                    "name": "Grail Track",
                    "era": "Lyfë",
                    "sheet_tab": "Unreleased",
                    "available_length": "Full",
                    "primary_url": "https://pillows.su/f/" + ("a" * 32),
                },
                {
                    "name": "Fresh Track",
                    "era": "ADL",
                    "sheet_tab": "Unreleased",
                    "available_length": "OG File",
                    "primary_url": "https://pillows.su/f/" + ("b" * 32),
                },
            ],
            pruned_stale_tracks=[
                {
                    "name": "Grail Track",
                    "era": "Lyfë",
                    "sheet_tab": "Unreleased",
                    "available_length": "Snippet",
                }
            ],
        )
        embed = build_sync_log_embed(sync_res)
        self.assertIsNotNone(embed)
        assert embed is not None
        self.assertEqual(embed.title, "Fingerprint DB Sync Log")
        field_names = [f.name for f in embed.fields]
        self.assertTrue(any("Replaced Snippets -> Full" in fn for fn in field_names))
        self.assertTrue(any("Added to DB" in fn for fn in field_names))

    def test_extract_first_url_strips_trailing_punctuation(self) -> None:
        self.assertEqual(
            extract_first_url("listen here (https://pillows.su/f/abc123)."),
            "https://pillows.su/f/abc123",
        )
        self.assertEqual(
            extract_first_url("check https://youtu.be/xyz123, please!"),
            "https://youtu.be/xyz123",
        )
        self.assertEqual(
            extract_first_url("<https://pillows.su/f/def456>?"),
            "https://pillows.su/f/def456",
        )
        self.assertIsNone(extract_first_url("no url in this message"))


if __name__ == "__main__":
    unittest.main()
