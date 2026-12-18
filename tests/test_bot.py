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
        noise = _sample_match("Noise Candidate", hits=4, pct=2.5, confident=False)
        resp_noise = IdentifyResponse(
            matched=False,
            best=noise,
            candidates=[noise],
            query_duration_sec=8.0,
            query_landmarks=250,
            elapsed_ms=9.1,
        )
        embed_noise = build_identify_embed(resp_noise)
        self.assertEqual(embed_noise.title, "No Confident Match Found")
        self.assertFalse(
            any(f.name == "Closest Candidates (Low Confidence)" for f in embed_noise.fields)
        )

        plausible = _sample_match("Plausible Candidate", hits=11, pct=8.5, confident=False)
        resp_plaus = IdentifyResponse(
            matched=False,
            best=plausible,
            candidates=[plausible, noise],
            query_duration_sec=8.0,
            query_landmarks=250,
            elapsed_ms=9.1,
        )
        embed_plaus = build_identify_embed(resp_plaus)
        cand_field = next(
            f for f in embed_plaus.fields if f.name == "Closest Candidates (Low Confidence)"
        )
        self.assertIn("Plausible Candidate", cand_field.value)
        self.assertNotIn("Noise Candidate", cand_field.value)

    def test_build_identify_embed_released_uses_release_date_label(self) -> None:
        rel_match = _sample_match("Swërved It", hits=60, pct=92.0, confident=True)
        rel_match.sheet_tab = "Released"
        resp = IdentifyResponse(
            matched=True,
            best=rel_match,
            candidates=[rel_match],
            query_duration_sec=5.0,
            query_landmarks=300,
            elapsed_ms=12.0,
        )
        embed = build_identify_embed(resp)
        field_names = [f.name for f in embed.fields]
        self.assertIn("Release Date", field_names)
        self.assertNotIn("Leak Date", field_names)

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
        self.assertEqual(
            extract_first_url("||https://pillows.su/f/123456||"),
            "https://pillows.su/f/123456",
        )
        self.assertEqual(
            extract_first_url("try `https://youtu.be/abc987`"),
            "https://youtu.be/abc987",
        )
        self.assertIsNone(extract_first_url("no url in this message"))

    def test_cli_identify_filters_low_confidence_noise(self) -> None:
        from unittest import mock
        from rich.console import Console
        from yeat_fp import cli

        best = _sample_match("Swërved It", hits=45, pct=88.0, confident=True)
        noise = _sample_match("Random Noise", hits=3, pct=0.5, confident=False)
        resp = IdentifyResponse(
            matched=True,
            best=best,
            candidates=[best, noise],
            query_duration_sec=4.0,
            query_landmarks=220,
            elapsed_ms=11.0,
        )

        buf = Console(record=True, width=120)
        with mock.patch.object(cli, "console", buf):
            cli._print_identify_response(resp, json_out=False, show_all=False)
        out_default = buf.export_text()
        self.assertIn("Swërved It", out_default)
        self.assertNotIn("Random Noise", out_default)

        buf_all = Console(record=True, width=120)
        with mock.patch.object(cli, "console", buf_all):
            cli._print_identify_response(resp, json_out=False, show_all=True)
        out_all = buf_all.export_text()
        self.assertIn("Random Noise", out_all)

    def test_multiline_embed_lists_preserve_newlines(self) -> None:
        m1 = _sample_match("Track A", hits=50, pct=90.0, confident=True)
        m2 = _sample_match("Track B", hits=20, pct=28.0, confident=False)
        m3 = _sample_match("Track C", hits=18, pct=22.0, confident=False)

        embed_match = build_identify_embed(
            IdentifyResponse(
                matched=True,
                best=m1,
                candidates=[m1, m2, m3],
                query_duration_sec=10.0,
                query_landmarks=400,
                elapsed_ms=10.0,
            )
        )
        other_field = next(
            f for f in embed_match.fields if f.name == "Other Close Versions"
        )
        self.assertIn("\n", other_field.value)
        self.assertEqual(len(other_field.value.splitlines()), 2)

        embed_low = build_identify_embed(
            IdentifyResponse(
                matched=False,
                best=m2,
                candidates=[m2, m3],
                query_duration_sec=10.0,
                query_landmarks=400,
                elapsed_ms=10.0,
            )
        )
        cand_field = next(
            f
            for f in embed_low.fields
            if f.name == "Closest Candidates (Low Confidence)"
        )
        self.assertIn("\n", cand_field.value)
        self.assertEqual(len(cand_field.value.splitlines()), 2)

        sync_embed = build_sync_log_embed(
            SyncSummary(
                total_matching_length=10,
                excluded_non_yeat=0,
                skipped_no_link=0,
                already_indexed=8,
                newly_indexed=2,
                failed=0,
                skipped_previous_failures=0,
                total_landmarks_added=1000,
                pruned_stale=0,
                newly_indexed_tracks=[
                    {"name": "New 1", "era": "Lyfë", "sheet_tab": "Unreleased", "available_length": "Full", "primary_url": "https://pillows.su/f/" + ("a" * 32)},
                    {"name": "New 2", "era": "2093", "sheet_tab": "Unreleased", "available_length": "OG File", "primary_url": "https://pillows.su/f/" + ("b" * 32)},
                ],
            )
        )
        assert sync_embed is not None
        added_field = next(f for f in sync_embed.fields if "Added to DB" in f.name)
        self.assertIn("\n", added_field.value)
        self.assertEqual(len(added_field.value.splitlines()), 2)

    def test_error_message_truncation_and_clip_offset_embed(self) -> None:
        from yeat_fp.bot import _fmt_error_msg

        long_exc = RuntimeError("err `bad` " + ("x" * 5000))
        formatted = _fmt_error_msg("Failed to identify audio", long_exc)
        self.assertLess(len(formatted), 500)
        self.assertTrue(formatted.startswith("Failed to identify audio: `"))
        self.assertEqual(formatted.count("`"), 2)

        m = _sample_match("Long Intro Track", hits=50, pct=91.0, confident=True)
        embed = build_identify_embed(
            IdentifyResponse(
                matched=True,
                best=m,
                candidates=[m],
                query_duration_sec=45.0,
                query_landmarks=500,
                elapsed_ms=15.0,
                clip_offset_sec=25.0,
            )
        )
        ts_field = next(f for f in embed.fields if f.name == "Timestamp")
        self.assertIn("(clip 0:25)", ts_field.value)

    def test_cli_batch_identify_clean_errors_and_clip_offset(self) -> None:
        import json
        from unittest import mock
        from rich.console import Console
        from typer.testing import CliRunner
        from yeat_fp import cli
        from yeat_fp.db import FingerprintDB
        from yeat_fp.downloader import DecodeError

        best = _sample_match("Clip Offset Track", hits=45, pct=89.0, confident=True)
        resp_ok = IdentifyResponse(
            matched=True,
            best=best,
            candidates=[best],
            query_duration_sec=35.0,
            query_landmarks=300,
            elapsed_ms=12.0,
            clip_offset_sec=25.0,
        )
        buf = Console(record=True, width=120)
        with mock.patch.object(cli, "console", buf):
            cli._print_identify_response(resp_ok, json_out=False, show_all=False)
        self.assertIn("from 0:25 in clip", buf.export_text())

        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "cli_qol.db"
            with FingerprintDB(db_path):
                pass
            f1 = root / "a.mp3"
            f2 = root / "b.mp3"
            f1.write_bytes(b"ok")
            f2.write_bytes(b"bad")

            # Single-source decode error exits cleanly with code 1 and no traceback
            with mock.patch(
                "yeat_fp.api.YeatFingerprinter.identify_file",
                side_effect=DecodeError("corrupt file"),
            ):
                r_err = runner.invoke(cli.app, ["identify", str(f2), "--db", str(db_path)])
            self.assertEqual(r_err.exit_code, 1)
            self.assertIn("corrupt file", r_err.output)
            self.assertNotIn("Traceback", r_err.output)

            # Batch identify handles multiple files + one bad file cleanly (JSON + table)
            def _fake_id_file(path: Path, **kwargs):
                if path.name == "b.mp3":
                    raise DecodeError("corrupt b")
                return resp_ok

            with mock.patch(
                "yeat_fp.api.YeatFingerprinter.identify_file",
                side_effect=_fake_id_file,
            ):
                r_json = runner.invoke(
                    cli.app, ["identify", str(f1), str(f2), "--db", str(db_path), "--json"]
                )
                r_tbl = runner.invoke(
                    cli.app, ["identify", str(root), "--db", str(db_path)]
                )
            self.assertEqual(r_json.exit_code, 0)
            payload = json.loads(r_json.stdout)
            self.assertEqual(len(payload), 2)
            self.assertTrue(payload[0]["ok"])
            self.assertFalse(payload[1]["ok"])
            self.assertEqual(payload[1]["error"], "corrupt b")
            self.assertEqual(r_tbl.exit_code, 0)
            flat_tbl = " ".join(r_tbl.output.split())
            self.assertIn("Clip Offset", flat_tbl)
            self.assertIn("Track", flat_tbl)
            self.assertIn("0:25", flat_tbl)
            self.assertIn("corrupt b", flat_tbl)


if __name__ == "__main__":
    unittest.main()
