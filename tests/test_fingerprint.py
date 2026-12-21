"""Unit tests for constellation fingerprinting and SQLite DB matching."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from yeat_fp.api import YeatFingerprinter
from yeat_fp.config import SAMPLE_RATE
from yeat_fp.db import FingerprintDB, _is_cross_tab_duplicate, import_snapshot
from yeat_fp.downloader import DownloadResult
from yeat_fp.fast_index import csr_paths_for, index_paths_for
from yeat_fp.fingerprint import (
    extract_peaks,
    fingerprint_pcm,
    fingerprint_pcm_half_hop,
    generate_landmarks,
    generate_landmarks_speed_scaled,
    pick_top_energy_windows,
    preemphasize_pcm,
    resample_for_speed,
)
from yeat_fp.sheet import SheetParseResult, TrackEntry
from yeat_fp.sync import sync_sheet


def _make_song(seed: int, duration_sec: float = 20.0) -> np.ndarray:
    """Synthesize a time-varying harmonic + percussive test signal."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(duration_sec * SAMPLE_RATE), dtype=np.float32) / SAMPLE_RATE
    sig = rng.normal(0.0, 0.01, size=len(t)).astype(np.float32)
    step = int(0.25 * SAMPLE_RATE)
    for start in range(0, len(t), step):
        end = min(len(t), start + step)
        seg_t = t[start:end] - t[start]
        env = np.exp(-3.0 * seg_t).astype(np.float32)
        freqs = rng.uniform(180.0, 4000.0, size=5)
        for f in freqs:
            sig[start:end] += 0.22 * env * np.sin(2.0 * np.pi * f * seg_t)
    return sig.astype(np.float32)


def _dummy_entry(idx: int, name: str) -> TrackEntry:
    fid = f"{idx:032x}"
    return TrackEntry(
        source_key=f"pillows:{fid}",
        sheet_row=idx + 1,
        era="2093",
        name=name,
        full_name_cell=name,
        notes="Test note",
        track_length="0:20",
        file_date="",
        first_preview="",
        leak_date="Jan 1, 2025",
        og_file_leak_date="N/A",
        track_type="Throwaway",
        available_length="OG File",
        quality="CD Quality",
        primary_url=f"https://pillows.su/f/{fid}",
        all_urls=[f"https://pillows.su/f/{fid}"],
    )


class TestFingerprintAndDB(unittest.TestCase):
    def test_peaks_and_landmark_bit_packing(self) -> None:
        pcm = _make_song(seed=1, duration_sec=10.0)
        peaks = extract_peaks(pcm)
        self.assertGreater(len(peaks), 50)
        landmarks = generate_landmarks(peaks)
        self.assertGreater(len(landmarks), 100)
        for h, t1 in landmarks:
            self.assertGreaterEqual(h, 0)
            self.assertLess(h, 1 << 25)
            self.assertGreaterEqual(t1, 0)

    def test_db_roundtrip_offset_alignment_and_noise_rejection(self) -> None:
        song_a = _make_song(seed=101, duration_sec=24.0)
        song_b = _make_song(seed=202, duration_sec=24.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(
                    _dummy_entry(1, "Song Alpha"),
                    "pillows_get",
                    24.0,
                    fingerprint_pcm(song_a),
                )
                db.upsert_indexed_track(
                    _dummy_entry(2, "Song Beta"),
                    "pillows_get",
                    24.0,
                    fingerprint_pcm(song_b),
                )

                # Slice 8.0s .. 14.0s from Song B and add moderate noise
                s0 = int(8.0 * SAMPLE_RATE)
                s1 = int(14.0 * SAMPLE_RATE)
                rng = np.random.default_rng(999)
                noisy_clip = song_b[s0:s1] + rng.normal(0.0, 0.025, size=s1 - s0).astype(
                    np.float32
                )

                matches = db.identify(fingerprint_pcm(noisy_clip), top_k=3)
                self.assertTrue(matches)
                top = matches[0]
                self.assertEqual(top.name, "Song Beta")
                self.assertTrue(top.is_confident)
                self.assertGreaterEqual(top.accuracy_pct, 40.0)
                self.assertTrue(top.sheet_url.endswith("&range=B3"))
                self.assertAlmostEqual(top.match_time_sec, 8.0, delta=0.5)

                # Pure random noise should not produce a confident match
                pure_noise = rng.normal(0.0, 0.25, size=int(6.0 * SAMPLE_RATE)).astype(
                    np.float32
                )
                noise_matches = db.identify(fingerprint_pcm(pure_noise), top_k=3)
                if noise_matches:
                    self.assertFalse(noise_matches[0].is_confident)
                    self.assertLess(noise_matches[0].accuracy_pct, 15.0)

    def test_sped_up_slowed_and_talking_intro(self) -> None:
        song_a = _make_song(seed=101, duration_sec=24.0)
        song_b = _make_song(seed=202, duration_sec=24.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_adv.db"
            with YeatFingerprinter(db_path) as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Song Alpha"),
                    "pillows_get",
                    24.0,
                    fingerprint_pcm(song_a),
                )
                fp.db.upsert_indexed_track(
                    _dummy_entry(2, "Song Beta"),
                    "pillows_get",
                    24.0,
                    fingerprint_pcm(song_b),
                )

                excerpt = song_b[int(4.0 * SAMPLE_RATE) : int(16.0 * SAMPLE_RATE)]

                # 1.15x sped up (time compressed by 1/1.15 -> undo by 1.15)
                sped_up = resample_for_speed(excerpt, 1.0 / 1.15)
                res_fast = fp._identify_pcm(
                    sped_up, len(sped_up) / SAMPLE_RATE, top_k=3, speed_search=True
                )
                self.assertTrue(res_fast.matched)
                self.assertIsNotNone(res_fast.best)
                assert res_fast.best is not None
                self.assertEqual(res_fast.best.name, "Song Beta")
                self.assertAlmostEqual(res_fast.speed_factor, 1.15, delta=0.03)

                # 0.85x slowed
                slowed = resample_for_speed(excerpt, 1.0 / 0.85)
                res_slow = fp._identify_pcm(
                    slowed, len(slowed) / SAMPLE_RATE, top_k=3, speed_search=True
                )
                self.assertTrue(res_slow.matched)
                assert res_slow.best is not None
                self.assertEqual(res_slow.best.name, "Song Beta")
                self.assertAlmostEqual(res_slow.speed_factor, 0.85, delta=0.03)

                # 25s quiet/noise talking intro before 12s excerpt
                rng = np.random.default_rng(77)
                intro = rng.normal(0.0, 0.02, size=int(25.0 * SAMPLE_RATE)).astype(
                    np.float32
                )
                with_intro = np.concatenate([intro, excerpt])
                res_intro = fp._identify_pcm(
                    with_intro,
                    len(with_intro) / SAMPLE_RATE,
                    top_k=3,
                    speed_search=False,
                )
                self.assertTrue(res_intro.matched)
                assert res_intro.best is not None
                self.assertEqual(res_intro.best.name, "Song Beta")

    def test_grouped_multi_link_snippets(self) -> None:
        song_a = _make_song(seed=101, duration_sec=24.0)
        song_b = _make_song(seed=202, duration_sec=24.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_group.db"
            with FingerprintDB(db_path) as db:
                e_a = _dummy_entry(1, "Song Alpha")
                e_a.group_key = "song:alpha"
                db.upsert_indexed_track(e_a, "pillows_get", 24.0, fingerprint_pcm(song_a))

                # 3 overlapping snippets of Song Beta sharing one group_key
                for idx, (s_sec, e_sec) in enumerate([(2, 12), (4, 16), (6, 18)], start=1):
                    e_b = _dummy_entry(10 + idx, "Song Beta")
                    e_b.group_key = "song:beta"
                    e_b.link_index = idx
                    e_b.link_count = 3
                    snip = song_b[int(s_sec * SAMPLE_RATE) : int(e_sec * SAMPLE_RATE)]
                    db.upsert_indexed_track(e_b, "pillows_get", float(e_sec - s_sec), fingerprint_pcm(snip))

                query = song_b[int(6.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)]
                matches = db.identify(fingerprint_pcm(query), top_k=5)
                # Grouped: only 1 entry for Song Beta (+ at most 1 for Song Alpha)
                beta_matches = [m for m in matches if m.group_key == "song:beta"]
                self.assertEqual(len(beta_matches), 1)
                top = matches[0]
                self.assertEqual(top.name, "Song Beta")
                self.assertEqual(top.link_count, 3)
                self.assertGreaterEqual(top.matched_links, 2)
                self.assertTrue(top.is_confident)
                self.assertGreaterEqual(top.accuracy_pct, 80.0)
                self.assertEqual(db.stats()["unique_songs"], 2)
                self.assertEqual(db.stats()["indexed_tracks"], 4)

    def test_fast_mmap_index_and_snapshot_roundtrip(self) -> None:
        song_a = _make_song(seed=101, duration_sec=20.0)
        song_b = _make_song(seed=202, duration_sec=20.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "src.db"
            snap_path = root / "snap.db.xz"
            imported_path = root / "imported.db"

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(_dummy_entry(1, "Song Alpha"), "pillows_get", 20.0, fingerprint_pcm(song_a))
                db.upsert_indexed_track(_dummy_entry(2, "Song Beta"), "pillows_get", 20.0, fingerprint_pcm(song_b))
                meta = db.build_fast_index()
                self.assertGreater(meta["rows_written"], 100)
                self.assertTrue(db.stats()["fast_index_ready"])

                clip = song_b[int(4.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)]
                matches = db.identify(fingerprint_pcm(clip), top_k=3)
                self.assertTrue(matches and matches[0].name == "Song Beta")
                self.assertTrue(matches[0].is_confident)

                db.export_snapshot(snap_path)
                self.assertTrue(snap_path.is_file())

            info = import_snapshot(snap_path, imported_path)
            self.assertEqual(info["unique_songs"], 2)
            with FingerprintDB(imported_path) as db2:
                self.assertTrue(db2.stats()["fast_index_ready"])
                matches2 = db2.identify(
                    fingerprint_pcm(song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)])
                )
                self.assertTrue(matches2 and matches2[0].name == "Song Alpha")

    def test_pitch_only_shift_fallback(self) -> None:
        # Synthesize a song and its +2 semitone pitch-shifted twin (same tempo)
        rng = np.random.default_rng(303)
        dur = 18.0
        t = np.arange(int(dur * SAMPLE_RATE), dtype=np.float32) / SAMPLE_RATE
        base = rng.normal(0.0, 0.005, size=len(t)).astype(np.float32)
        shifted = rng.normal(0.0, 0.005, size=len(t)).astype(np.float32)
        step = int(0.25 * SAMPLE_RATE)
        pitch_scale = 2.0 ** (2.0 / 12.0)
        for start in range(0, len(t), step):
            end = min(len(t), start + step)
            seg_t = t[start:end] - t[start]
            env = np.exp(-3.0 * seg_t).astype(np.float32)
            for f in rng.uniform(220.0, 3000.0, size=5):
                base[start:end] += 0.22 * env * np.sin(2.0 * np.pi * f * seg_t)
                shifted[start:end] += 0.22 * env * np.sin(2.0 * np.pi * (f * pitch_scale) * seg_t)

        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "pitch.db") as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Original Pitch Song"),
                    "pillows_get",
                    dur,
                    fingerprint_pcm(base),
                )
                fp.db.build_fast_index()
                res = fp._identify_pcm(
                    shifted[: int(12.0 * SAMPLE_RATE)],
                    12.0,
                    top_k=3,
                    speed_search=False,
                    pitch_search=True,
                )
                self.assertTrue(res.matched)
                assert res.best is not None
                self.assertEqual(res.best.name, "Original Pitch Song")
                self.assertEqual(res.pitch_semitones, 2.0)

    def test_timeline_multi_song_scan(self) -> None:
        song_a = _make_song(seed=101, duration_sec=20.0)
        song_b = _make_song(seed=202, duration_sec=20.0)
        combined = np.concatenate([song_a[: int(18.0 * SAMPLE_RATE)], song_b[: int(18.0 * SAMPLE_RATE)]])

        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "tl.db") as fp:
                fp.db.upsert_indexed_track(_dummy_entry(1, "Song Alpha"), "pillows_get", 20.0, fingerprint_pcm(song_a))
                fp.db.upsert_indexed_track(_dummy_entry(2, "Song Beta"), "pillows_get", 20.0, fingerprint_pcm(song_b))
                fp.db.build_fast_index()
                tl = fp.identify_timeline_pcm(combined, len(combined) / SAMPLE_RATE)
                names = [seg.match.name for seg in tl.segments]
                self.assertIn("Song Alpha", names)
                self.assertIn("Song Beta", names)

    def test_cross_tab_collapse_og_file_but_keep_og_type(self) -> None:
        song_b = _make_song(seed=202, duration_sec=20.0)
        lm_b = fingerprint_pcm(song_b)

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "xtab.db") as db:
                e_rel = _dummy_entry(1, "Song Beta")
                e_rel.source_key = "ytdlp:beta1"
                e_rel.group_key = "song:ytdlp:beta1"
                e_rel.sheet_tab = "Released"
                e_rel.track_type = "Mixtape Track"
                db.upsert_indexed_track(e_rel, "ytdlp", 20.0, lm_b)

                e_og_file = _dummy_entry(2, "Song Beta")
                e_og_file.source_key = "pillows:" + ("2" * 32)
                e_og_file.group_key = "song:" + e_og_file.source_key
                e_og_file.sheet_tab = "Unreleased"
                e_og_file.track_type = "OG File"
                db.upsert_indexed_track(e_og_file, "pillows_get", 20.0, lm_b)

                e_og = _dummy_entry(3, "Song Beta [V1]")
                e_og.source_key = "pillows:" + ("3" * 32)
                e_og.group_key = "song:" + e_og.source_key
                e_og.sheet_tab = "Unreleased"
                e_og.track_type = "OG"
                db.upsert_indexed_track(e_og, "pillows_get", 20.0, lm_b)

                db.build_fast_index()
                clip = song_b[int(2.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)]
                matches = db.identify(fingerprint_pcm(clip), top_k=5)
                # OG File collapses into Released, while OG [V1] remains separate -> 2 entries
                self.assertEqual(len(matches), 2)
                self.assertEqual(matches[0].sheet_tab, "Released")
                self.assertEqual(matches[1].name, "Song Beta [V1]")
                self.assertEqual(matches[1].sheet_tab, "Unreleased")
                self.assertEqual(matches[1].track_type, "OG")

    def test_promote_released_og_files_replaces_30s_preview(self) -> None:
        full_song = _make_song(seed=404, duration_sec=120.0)
        preview_30s = full_song[: int(29.5 * SAMPLE_RATE)]

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "promo.db") as db:
                e_rel = _dummy_entry(1, "Off Tha Lot")
                e_rel.source_key = "ytdlp:offthalot"
                e_rel.group_key = "song:ytdlp:offthalot"
                e_rel.sheet_tab = "Released"
                e_rel.sheet_gid = "1617341558"
                e_rel.sheet_row = 340
                e_rel.track_type = "Mixtape Track"
                e_rel.era = "4L"
                e_rel.primary_url = "https://soundcloud.com/lilyeat/off-tha-lot"
                db.upsert_indexed_track(e_rel, "ytdlp", 29.5, fingerprint_pcm(preview_30s))

                e_unrel = _dummy_entry(2, "Right side [V1]")
                e_unrel.full_name_cell = "Right side [V1]\n(Off Tha Lot)"
                e_unrel.notes = 'Master file for track 8 on 4L, "Off Tha Lot."'
                e_unrel.sheet_tab = "Unreleased"
                e_unrel.sheet_row = 1075
                e_unrel.track_type = "Master"
                e_unrel.era = "4L"
                db.upsert_indexed_track(e_unrel, "pillows_get", 120.0, fingerprint_pcm(full_song))

                res = db.promote_released_og_files([e_rel])
                self.assertEqual(res["promoted"], 1)
                self.assertEqual(res["replaced_previews"], 1)
                self.assertEqual(db.stats()["indexed_tracks"], 1)

                # Query at 1:30 (90s) -> previously impossible on 29.5s preview, now matches Released!
                q_late = full_song[int(90.0 * SAMPLE_RATE) : int(102.0 * SAMPLE_RATE)]
                matches = db.identify(fingerprint_pcm(q_late), top_k=5)
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].name, "Off Tha Lot")
                self.assertEqual(matches[0].sheet_tab, "Released")
                self.assertEqual(matches[0].sheet_row, 340)
                self.assertTrue(matches[0].is_confident)

    def test_csr_v2_parity_optimize_and_hot_reload(self) -> None:
        song_a = _make_song(seed=111, duration_sec=22.0)
        song_b = _make_song(seed=222, duration_sec=22.0)
        song_c = _make_song(seed=333, duration_sec=22.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "csr_test.db"
            # Separate reader instance simulating long-lived bot/HTTP server
            reader_db = FingerprintDB(db_path)
            writer_db = FingerprintDB(db_path)
            try:
                writer_db.upsert_indexed_track(_dummy_entry(1, "Alpha"), "pillows_get", 22.0, fingerprint_pcm(song_a))
                writer_db.upsert_indexed_track(_dummy_entry(2, "Beta"), "pillows_get", 22.0, fingerprint_pcm(song_b))
                clip_b = fingerprint_pcm(song_b[int(3.0 * SAMPLE_RATE) : int(13.0 * SAMPLE_RATE)])

                # Compare SQLite fallback vs CSR v2
                sql_res = writer_db.identify(clip_b, top_k=3)
                meta = writer_db.build_fast_index()
                self.assertEqual(meta["index_version"], 2)
                uniq_p, off_p, tt_p, meta_p = csr_paths_for(db_path)
                legacy_h, _, _ = index_paths_for(db_path)
                self.assertTrue(uniq_p.is_file() and off_p.is_file() and tt_p.is_file() and meta_p.is_file())
                self.assertFalse(legacy_h.exists())

                csr_res = writer_db.identify(clip_b, top_k=3)
                self.assertEqual(csr_res[0].track_id, sql_res[0].track_id)
                self.assertEqual(csr_res[0].aligned_hits, sql_res[0].aligned_hits)
                self.assertEqual(csr_res[0].exact_hits, sql_res[0].exact_hits)

                # Hot-reload: writer indexes Song C + rebuilds, reader picks it up automatically
                writer_db.upsert_indexed_track(_dummy_entry(3, "Gamma"), "pillows_get", 22.0, fingerprint_pcm(song_c))
                writer_db.build_fast_index()
                clip_c = fingerprint_pcm(song_c[int(4.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)])
                reloaded = reader_db.identify(clip_c, top_k=3)
                self.assertTrue(reloaded and reloaded[0].name == "Gamma" and reloaded[0].is_confident)

                # Optimize roundtrip
                writer_db.delete_track(1)
                opt = writer_db.optimize()
                self.assertGreater(opt["unique_hashes"], 0)
                self.assertEqual(writer_db.stats()["fast_index_version"], 2)
            finally:
                reader_db.close()
                writer_db.close()

    def test_multi_window_consensus_and_timeline_silence_gate(self) -> None:
        song_long = _make_song(seed=515, duration_sec=60.0)
        rng = np.random.default_rng(909)
        noisy = (song_long + rng.normal(0.0, 0.08, size=len(song_long))).astype(np.float32)

        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "cons.db") as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Consensus Song"),
                    "pillows_get",
                    60.0,
                    fingerprint_pcm(song_long),
                )
                fp.db.build_fast_index()

                # 45s noisy clip exercises single-pass landmarking + multi-window consensus
                q = noisy[int(5.0 * SAMPLE_RATE) : int(50.0 * SAMPLE_RATE)]
                res = fp._identify_pcm(q, len(q) / SAMPLE_RATE, top_k=3, speed_search=False, pitch_search=False)
                self.assertTrue(res.matched)
                assert res.best is not None
                self.assertEqual(res.best.name, "Consensus Song")

                # Timeline with 20s true silence + 18s song -> silence skipped safely, song matched
                silence = np.zeros(int(20.0 * SAMPLE_RATE), dtype=np.float32)
                tl_audio = np.concatenate([silence, song_long[: int(18.0 * SAMPLE_RATE)]])
                tl = fp.identify_timeline_pcm(tl_audio, len(tl_audio) / SAMPLE_RATE)
                self.assertTrue(any(seg.match.name == "Consensus Song" for seg in tl.segments))

    def test_sync_prunes_old_snippets_when_full_cdq_leaks(self) -> None:
        song_a = _make_song(seed=701, duration_sec=20.0)
        song_b = _make_song(seed=702, duration_sec=20.0)
        song_c = _make_song(seed=703, duration_sec=20.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "prune_test.db"
            dummy_audio = root / "dummy.wav"
            dummy_audio.write_bytes(b"RIFF0000")

            snip_a1 = _dummy_entry(10, "Song A")
            snip_a1.available_length = "Snippet"
            snip_a1.source_key = "pillows:" + ("a" * 31) + "1"
            snip_a1.group_key = "song:" + snip_a1.source_key
            snip_a2 = _dummy_entry(10, "Song A")
            snip_a2.available_length = "Snippet"
            snip_a2.source_key = "pillows:" + ("a" * 31) + "2"
            snip_a2.group_key = snip_a1.group_key

            snip_b1 = _dummy_entry(11, "Song B")
            snip_b1.available_length = "Snippet"
            snip_b1.source_key = "pillows:" + ("b" * 31) + "1"
            snip_b1.group_key = "song:" + snip_b1.source_key

            extra_c = _dummy_entry(12, "Song C")
            extra_c.available_length = "Full"
            extra_c.source_key = "pillows:" + ("c" * 31) + "1"
            extra_c.group_key = "song:" + extra_c.source_key

            full_a = _dummy_entry(10, "Song A")
            full_a.available_length = "Full"
            full_a.source_key = "pillows:" + ("a" * 31) + "9"
            full_a.group_key = "song:" + full_a.source_key

            full_b_fail = _dummy_entry(11, "Song B")
            full_b_fail.available_length = "Full"
            full_b_fail.source_key = "pillows:" + ("b" * 31) + "9"
            full_b_fail.group_key = "song:" + full_b_fail.source_key

            # Enough unchanged songs to stay above the 90% prune safety floor
            others = [_dummy_entry(100 + i, f"Other {i}") for i in range(15)]
            with FingerprintDB(db_path) as db:
                for i, entry in enumerate(others):
                    entry.source_key = f"pillows:{i:032x}"
                    db.upsert_indexed_track(entry, "pillows_get", 20.0, [(i, i)])

            parse_1 = SheetParseResult(
                entries=[snip_a1, snip_a2, snip_b1, extra_c, *others],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=4,
            )
            parse_2 = SheetParseResult(
                entries=[full_a, full_b_fail, extra_c, *others],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=3,
            )

            async def _fake_dl(entry: TrackEntry, *_: object, **__: object) -> DownloadResult:
                if entry.source_key.endswith("b" * 31 + "9"):
                    raise RuntimeError("HTTP 404")
                return DownloadResult(audio_path=dummy_audio, source_used="pillows_get", is_temp=False)

            def _fake_decode(
                path: Path,
                max_seconds: float | None = None,
                timeout: float | None = None,
            ):
                return song_a, 20.0

            with mock.patch("yeat_fp.sync.download_track_audio", side_effect=_fake_dl), mock.patch(
                "yeat_fp.sync.decode_audio_to_pcm", side_effect=_fake_decode
            ):
                with mock.patch("yeat_fp.sync.fetch_unreleased_tracks", return_value=parse_1):
                    s1 = asyncio.run(sync_sheet(db_path=db_path, show_progress=False))
                self.assertEqual(s1.newly_indexed, 4)
                self.assertEqual(s1.pruned_stale, 0)

                # Song A leaks in full CDQ (succeeds -> old 2 snippets pruned by the second sync);
                # Song B's new full link fails -> old snippet b1 MUST be kept!
                with mock.patch("yeat_fp.sync.fetch_unreleased_tracks", return_value=parse_2):
                    s2 = asyncio.run(sync_sheet(db_path=db_path, show_progress=False))
                    s3 = asyncio.run(sync_sheet(db_path=db_path, show_progress=False))

                self.assertEqual(s2.newly_indexed, 1)
                self.assertEqual(s2.failed, 1)
                self.assertEqual(s2.pruned_stale, 0)
                self.assertEqual(s3.pruned_stale, 2)

            with FingerprintDB(db_path) as db:
                statuses = db.get_existing_statuses()
                self.assertNotIn(snip_a1.source_key, statuses)
                self.assertNotIn(snip_a2.source_key, statuses)
                self.assertEqual(statuses.get(full_a.source_key), "indexed")
                self.assertEqual(statuses.get(snip_b1.source_key), "indexed")
                self.assertEqual(statuses.get(extra_c.source_key), "indexed")
                self.assertEqual(db.stats()["indexed_tracks"], 3 + len(others))

    def test_released_preferred_over_sibling_og_demo_when_close(self) -> None:
        song_rel = _make_song(seed=801, duration_sec=24.0)
        # Synthesize an OG/Demo with the shared beat + slightly higher amplitude at a closer frame offset
        song_demo = song_rel.copy()

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "pref.db") as db:
                e_demo = _dummy_entry(1, "2 Rich [V1]")
                e_demo.full_name_cell = "2 Rich [V1]\n(Flawless)"
                e_demo.sheet_tab = "Unreleased"
                e_demo.track_type = "Demo"
                db.upsert_indexed_track(
                    e_demo, "pillows_get", 24.0, fingerprint_pcm(song_demo)
                )

                # Slightly altered Released version so Demo gets marginally more raw hits
                rng = np.random.default_rng(12)
                e_rel = _dummy_entry(2, "Flawless")
                e_rel.full_name_cell = "Flawless\n(2 Rich)"
                e_rel.sheet_tab = "Released"
                e_rel.track_type = "EP Track"
                song_rel_mod = (song_rel + rng.normal(0.0, 0.004, size=len(song_rel))).astype(np.float32)
                db.upsert_indexed_track(
                    e_rel, "local_rip", 24.0, fingerprint_pcm(song_rel_mod)
                )
                db.build_fast_index()

                q = song_demo[int(4.0 * SAMPLE_RATE) : int(14.0 * SAMPLE_RATE)]
                matches = db.identify(fingerprint_pcm(q), top_k=5)
                self.assertEqual(len(matches), 2)
                self.assertEqual(matches[0].name, "Flawless")
                self.assertEqual(matches[0].sheet_tab, "Released")
                self.assertTrue(matches[0].is_confident)
                self.assertEqual(matches[1].name, "2 Rich [V1]")
                self.assertEqual(matches[1].sheet_tab, "Unreleased")

                # Exclusive OG section (only in Demo) still ranks Demo #1
                rng2 = np.random.default_rng(99)
                solo_only = _make_song(seed=999, duration_sec=24.0)
                e_og_solo = _dummy_entry(3, "2 Rich [OG Verse]")
                e_og_solo.full_name_cell = "2 Rich [OG Verse]\n(Flawless)"
                e_og_solo.sheet_tab = "Unreleased"
                e_og_solo.track_type = "OG"
                db.upsert_indexed_track(
                    e_og_solo, "pillows_get", 24.0, fingerprint_pcm(solo_only)
                )
                db.build_fast_index()
                q_solo = (solo_only + rng2.normal(0.0, 0.01, size=len(solo_only))).astype(np.float32)
                matches_solo = db.identify(
                    fingerprint_pcm(q_solo[int(2.0 * SAMPLE_RATE) : int(12.0 * SAMPLE_RATE)]),
                    top_k=5,
                )
                self.assertEqual(matches_solo[0].name, "2 Rich [OG Verse]")
                self.assertEqual(matches_solo[0].sheet_tab, "Unreleased")

    def test_half_hop_preemphasis_peak_speed_and_timeline_gap_merge(self) -> None:
        song = _make_song(seed=616, duration_sec=40.0)
        hh = fingerprint_pcm_half_hop(song[: int(10.0 * SAMPLE_RATE)])
        pe = preemphasize_pcm(song[: int(5.0 * SAMPLE_RATE)])
        self.assertGreater(len(hh), 50)
        self.assertEqual(pe.shape, song[: int(5.0 * SAMPLE_RATE)].shape)

        sped = resample_for_speed(song[: int(18.0 * SAMPLE_RATE)], 1.0 / 1.15)
        ps_lms = generate_landmarks_speed_scaled(extract_peaks(sped), 1.15)
        self.assertGreater(len(ps_lms), 50)

        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "gap.db") as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Long Live Song"), "pillows_get", 40.0, fingerprint_pcm(song)
                )
                fp.db.build_fast_index()

                # Same song with an 8s silent pause in the middle merges into 1 segment
                part1 = song[: int(16.0 * SAMPLE_RATE)]
                pause = np.zeros(int(8.0 * SAMPLE_RATE), dtype=np.float32)
                part2 = song[int(24.0 * SAMPLE_RATE) :]
                live = np.concatenate([part1, pause, part2])
                tl = fp.identify_timeline_pcm(
                    live, len(live) / SAMPLE_RATE, merge_gap_sec=25.0, speed_search=False
                )
                self.assertEqual(len(tl.segments), 1)
                self.assertEqual(tl.segments[0].match.name, "Long Live Song")

    def test_cross_tab_duplicate_requires_acoustic_agreement(self) -> None:
        rel_row = {
            "sheet_tab": "Released",
            "track_type": "Album Track",
            "name": "WYA",
            "full_name_cell": "WYA",
        }
        unrel_row = {
            "sheet_tab": "Unreleased",
            "track_type": "Throwaway",
            "name": "WYA",
            "full_name_cell": "WYA",
        }
        # Same title across tabs with weak noise hits MUST NOT collapse
        self.assertFalse(_is_cross_tab_duplicate(rel_row, unrel_row, 100, 8, 2.0))
        self.assertFalse(_is_cross_tab_duplicate(rel_row, unrel_row, 100, 30, 2.0))
        # Strong acoustic agreement (>= 35% of kept_hits and >= 12) collapses as duplicate
        self.assertTrue(_is_cross_tab_duplicate(rel_row, unrel_row, 100, 45, 2.0))

        # Pre-mp3cut.net exports, alt masters, and versioned non-export rows must stay separate
        pre_mp3 = {
            "sheet_tab": "Unreleased",
            "track_type": "OG File",
            "name": "✨ New X [V1]",
            "full_name_cell": "✨ New X [V1]",
            "notes": 'Pre-mp3cut.net export of "New X," dated May 17, 2021.',
        }
        rel_nx = {
            "sheet_tab": "Released",
            "track_type": "Hosted Throwaway",
            "name": "New X",
            "full_name_cell": "New X",
            "notes": "",
        }
        self.assertFalse(_is_cross_tab_duplicate(rel_nx, pre_mp3, 100, 95, 2.0))

        alt_master = {
            "sheet_tab": "Unreleased",
            "track_type": "Master",
            "name": "The Bell [V5]",
            "full_name_cell": "The Bell [V5]",
            "notes": 'MixedByTheBest mix and master for Yeat\'s single "The Bell" with no outro.',
        }
        rel_bell = {
            "sheet_tab": "Released",
            "track_type": "Single",
            "name": "The Bell",
            "full_name_cell": "The Bell",
            "notes": "",
        }
        self.assertFalse(_is_cross_tab_duplicate(rel_bell, alt_master, 100, 95, 2.0))
        alt_master_promoted = {**alt_master, "source_key": "imgur:gVkEGaC"}
        self.assertTrue(_is_cross_tab_duplicate(rel_bell, alt_master_promoted, 100, 95, 2.0))

        ver_non_export = {
            "sheet_tab": "Unreleased",
            "track_type": "Throwaway",
            "name": "New X [V2]",
            "full_name_cell": "New X [V2]",
            "notes": "mp3cut.net mix privately uploaded to SoundCloud.",
        }
        self.assertFalse(_is_cross_tab_duplicate(rel_nx, ver_non_export, 100, 95, 2.0))

    def test_og_and_verbatim_demo_not_hijacked_by_released(self) -> None:
        base = _make_song(seed=910, duration_sec=24.0)
        alt = _make_song(seed=911, duration_sec=24.0)
        # First 12s match Released, last 12s are unique to Unreleased
        unrel_song = np.concatenate([base[: int(12.0 * SAMPLE_RATE)], alt[int(12.0 * SAMPLE_RATE) :]])

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "no_hijack.db") as db:
                e_rel = _dummy_entry(1, "PUT IT ONG [V1]")
                e_rel.full_name_cell = "PUT IT ONG [V1]\n(Passed dat)"
                e_rel.sheet_tab = "Released"
                e_rel.track_type = "EP Track"
                db.upsert_indexed_track(e_rel, "pillows_get", 24.0, fingerprint_pcm(base))

                e_og = _dummy_entry(2, "Passed dat [V1]")
                e_og.full_name_cell = "Passed dat [V1]\n(PUT IT ONG)"
                e_og.sheet_tab = "Unreleased"
                e_og.track_type = "OG"
                db.upsert_indexed_track(e_og, "pillows_get", 24.0, fingerprint_pcm(unrel_song))

                e_demo = _dummy_entry(3, "Passed dat Demo [V1]")
                e_demo.full_name_cell = "Passed dat Demo [V1]\n(PUT IT ONG)"
                e_demo.sheet_tab = "Unreleased"
                e_demo.track_type = "Demo"
                db.upsert_indexed_track(e_demo, "pillows_get", 24.0, fingerprint_pcm(unrel_song))
                db.build_fast_index()

                # Querying the Unreleased audio itself keeps OG #1 (and Demo #1 when verbatim vs ~50% Released)
                q_lms = fingerprint_pcm(unrel_song)
                res_og = db.identify(q_lms, top_k=5)
                self.assertEqual(res_og[0].name, "Passed dat [V1]")
                self.assertEqual(res_og[0].sheet_tab, "Unreleased")

                # Delete OG to test Demo verbatim tie-break rule independently
                db.delete_track(res_og[0].track_id)
                db.build_fast_index()
                res_demo = db.identify(q_lms, top_k=5)
                self.assertEqual(res_demo[0].name, "Passed dat Demo [V1]")
                self.assertEqual(res_demo[0].sheet_tab, "Unreleased")

    def test_dedupe_released_rows_keeps_best_and_merges_urls(self) -> None:
        song = _make_song(seed=777, duration_sec=22.0)
        lms = fingerprint_pcm(song)

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "dedupe.db") as db:
                # Mirror 1: shorter pillows copy
                e1 = _dummy_entry(1, "PROJECT LYFESTYLE")
                e1.sheet_tab = "Released"
                e1.sheet_row = 728
                e1.source_key = "pillows:" + ("1" * 32)
                e1.primary_url = "https://pillows.su/f/" + ("1" * 32)
                e1.all_urls = [e1.primary_url]
                db.upsert_indexed_track(e1, "pillows_get", 18.0, lms[: len(lms) // 2])

                # Mirror 2: higher-priority local_rip on the same sheet_row
                e2 = _dummy_entry(2, "PROJECT LYFESTYLE")
                e2.sheet_tab = "Released"
                e2.sheet_row = 728
                e2.source_key = "local:proj_lyfestyle"
                e2.primary_url = "https://pillows.su/f/" + ("2" * 32)
                e2.all_urls = [e2.primary_url]
                db.upsert_indexed_track(e2, "local_rip", 22.0, lms)

                # Mirror 3: another pillows mirror on the same sheet_row
                e3 = _dummy_entry(3, "PROJECT LYFESTYLE")
                e3.sheet_tab = "Released"
                e3.sheet_row = 728
                e3.source_key = "pillows:" + ("3" * 32)
                e3.primary_url = "https://pillows.su/f/" + ("3" * 32)
                e3.all_urls = [e3.primary_url]
                db.upsert_indexed_track(e3, "pillows_get", 22.0, lms)

                removed = db.dedupe_released_rows()
                self.assertEqual(removed, 2)
                self.assertEqual(db.stats()["indexed_tracks"], 1)
                row = db.conn.execute(
                    "SELECT source_key, group_key, link_index, link_count, all_urls_json FROM tracks"
                ).fetchone()
                self.assertEqual(row["source_key"], "local:proj_lyfestyle")
                self.assertTrue(row["group_key"].startswith("song:released:"))
                self.assertNotIn(":row:", row["group_key"])
                self.assertEqual(row["link_index"], 1)
                self.assertEqual(row["link_count"], 1)
                self.assertIn("1" * 32, row["all_urls_json"])
                self.assertIn("3" * 32, row["all_urls_json"])

    def test_sync_all_protects_promoted_released_and_unmatched_exports(self) -> None:
        song_a = _make_song(seed=811, duration_sec=20.0)
        song_b = _make_song(seed=812, duration_sec=20.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "sync_all_safe.db"

            # Pre-seed DB with:
            # 1) A promoted OG-file Released row whose source_key is pillows:* while Released sheet only has ytdlp:*
            promoted_rel = _dummy_entry(1, "Off Tha Lot")
            promoted_rel.sheet_tab = "Released"
            promoted_rel.sheet_row = 340
            promoted_rel.era = "4L"
            promoted_rel.available_length = "Released"
            promoted_rel.source_key = "pillows:" + ("a" * 32)
            promoted_rel.group_key = "song:released:row:340"

            # 2) An unmatched Unreleased export (e.g. blood on the field [V2])
            unmatched_exp = _dummy_entry(2, "blood on the field [V2]")
            unmatched_exp.sheet_tab = "Unreleased"
            unmatched_exp.sheet_row = 950
            unmatched_exp.era = "2093"
            unmatched_exp.track_type = "OG File"
            unmatched_exp.source_key = "pillows:" + ("b" * 32)
            unmatched_exp.group_key = "song:" + unmatched_exp.source_key

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(promoted_rel, "pillows_get", 20.0, fingerprint_pcm(song_a))
                db.upsert_indexed_track(unmatched_exp, "pillows_get", 20.0, fingerprint_pcm(song_b))

            # Released sheet has row 340 under a different ytdlp source_key (and NO matching row for blood on the field)
            rel_sheet_entry = _dummy_entry(3, "Off Tha Lot")
            rel_sheet_entry.sheet_tab = "Released"
            rel_sheet_entry.sheet_row = 340
            rel_sheet_entry.era = "4L"
            rel_sheet_entry.available_length = "Released"
            rel_sheet_entry.source_key = "ytdlp:sc_off_tha_lot"
            rel_sheet_entry.group_key = "song:released:row:340"

            unrel_parse = SheetParseResult(
                entries=[],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=1,
                released_exports=[unmatched_exp],
            )
            rel_parse = SheetParseResult(
                entries=[rel_sheet_entry],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=1,
            )

            with mock.patch("yeat_fp.sync.fetch_unreleased_tracks", return_value=unrel_parse), mock.patch(
                "yeat_fp.sync.fetch_released_tracks", return_value=rel_parse
            ), mock.patch(
                "yeat_fp.sync.fetch_all_released_yeat_rows", return_value=[rel_sheet_entry]
            ):
                summary = asyncio.run(
                    sync_sheet(db_path=db_path, tab="all", show_progress=False)
                )

            self.assertEqual(summary.pruned_stale, 0)
            self.assertEqual(summary.newly_indexed, 0)
            with FingerprintDB(db_path) as db:
                statuses = db.get_existing_statuses()
                self.assertEqual(statuses.get(promoted_rel.source_key), "indexed")
                self.assertEqual(statuses.get(unmatched_exp.source_key), "indexed")

    def test_signed_raw_offset_top_energy_windows_and_timeline_adjacent_sped_up(self) -> None:
        song_a = _make_song(seed=911, duration_sec=24.0)
        song_b = _make_song(seed=912, duration_sec=24.0)

        # 1) Signed raw_offset_sec preserves negative offset when clip starts with intro before 0:00
        rng = np.random.default_rng(42)
        lead_silence = rng.normal(0.0, 0.005, size=int(4.0 * SAMPLE_RATE)).astype(np.float32)
        with_lead = np.concatenate([lead_silence, song_a[: int(10.0 * SAMPLE_RATE)]])
        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "neg_off.db") as db:
                db.upsert_indexed_track(_dummy_entry(1, "Song A"), "pillows_get", 24.0, fingerprint_pcm(song_a))
                db.build_fast_index()
                matches = db.identify(fingerprint_pcm(with_lead), top_k=3)
                self.assertTrue(matches)
                self.assertEqual(matches[0].match_time_sec, 0.0)
                self.assertAlmostEqual(matches[0].raw_offset_sec, -4.0, delta=0.5)

        # 2) pick_top_energy_windows returns 2 non-overlapping windows (loud intro + quieter music)
        loud_intro = rng.normal(0.0, 0.35, size=int(14.0 * SAMPLE_RATE)).astype(np.float32)
        quiet_music = (song_a[: int(26.0 * SAMPLE_RATE)] * 0.25).astype(np.float32)
        combo = np.concatenate([loud_intro, quiet_music])
        wins = pick_top_energy_windows(combo, window_sec=12.0, max_windows=2)
        self.assertEqual(len(wins), 2)
        # Second window must fall into the music section (well past the 14s intro overlap)
        self.assertGreaterEqual(abs(wins[0][1] - wins[1][1]), 8.0)

        # 3) Timeline Pass 2 still matches a sped-up song adjacent to a 1.0x song
        sped_b = resample_for_speed(song_b[: int(20.0 * SAMPLE_RATE)], 1.0 / 1.15)
        adj_live = np.concatenate([song_a[: int(18.0 * SAMPLE_RATE)], sped_b])
        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "adj_tl.db") as fp:
                fp.db.upsert_indexed_track(_dummy_entry(1, "Song A"), "pillows_get", 24.0, fingerprint_pcm(song_a))
                fp.db.upsert_indexed_track(_dummy_entry(2, "Song B"), "pillows_get", 24.0, fingerprint_pcm(song_b))
                fp.db.build_fast_index()
                tl = fp.identify_timeline_pcm(adj_live, len(adj_live) / SAMPLE_RATE, speed_search=True)
                names = [seg.match.name for seg in tl.segments]
                self.assertIn("Song A", names)
                self.assertIn("Song B", names)
                seg_b = next(seg for seg in tl.segments if seg.match.name == "Song B")
                self.assertAlmostEqual(seg_b.speed_factor, 1.15, delta=0.04)

    def test_promote_protects_native_physical_and_upgrades_yt_fallback(self) -> None:
        song_phys = _make_song(seed=951, duration_sec=60.0)
        song_dig = _make_song(seed=952, duration_sec=75.0)
        lms_phys = fingerprint_pcm(song_phys)
        lms_dig = fingerprint_pcm(song_dig)

        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "phys_safe.db") as db:
                # 1) Native physical Released row (pillows_get, 60s)
                rel_v1 = _dummy_entry(1, "BË QUIET [V1]")
                rel_v1.sheet_tab = "Released"
                rel_v1.sheet_row = 706
                rel_v1.era = "LYFESTYLE"
                rel_v1.track_length = "1:00"
                rel_v1.notes = "Track 8 on the physical copies of LYFESTYLE."
                rel_v1.source_key = "pillows:" + ("1" * 32)
                rel_v1.group_key = "song:released:row:706"
                db.upsert_indexed_track(rel_v1, "pillows_get", 60.0, lms_phys)

                # 2) Streaming Released row indexed from compressed ytdlp_yt_fallback (75s)
                rel_v2 = _dummy_entry(2, "BË QUIET [V2]")
                rel_v2.sheet_tab = "Released"
                rel_v2.sheet_row = 707
                rel_v2.era = "LYFESTYLE"
                rel_v2.track_length = "1:15"
                rel_v2.notes = "Track 8 on LYFESTYLE featuring Kodak Black."
                rel_v2.source_key = "ytdlp:be_quiet_v2"
                rel_v2.group_key = "song:released:row:707"
                db.upsert_indexed_track(rel_v2, "ytdlp_yt_fallback", 75.0, lms_dig)

                # 3) Unreleased studio master targeting BË QUIET [V2]
                master = _dummy_entry(3, "BË QUIET [V5]")
                master.sheet_tab = "Unreleased"
                master.sheet_row = 1890
                master.era = "LYFESTYLE [V2]"
                master.track_type = "Master"
                master.available_length = "OG File"
                master.track_length = "1:15"
                master.notes = 'Master file for track 8 on LYFESTYLE, "BË QUIET" with Kodak Black. Used in the LYFESTYLE digital album.'
                master.source_key = "pillows:" + ("5" * 32)
                db.upsert_indexed_track(master, "pillows_get", 75.0, lms_dig)

                res = db.promote_released_og_files([rel_v1, rel_v2])
                self.assertEqual(res["promoted"], 1)

                # Physical [V1] is completely untouched; [V2] is upgraded from ytdlp_yt_fallback to studio master
                rows = {
                    int(r["sheet_row"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT sheet_row, sheet_tab, name, source_key, download_source FROM tracks WHERE status='indexed'"
                    ).fetchall()
                }
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[706]["source_key"], "pillows:" + ("1" * 32))
                self.assertEqual(rows[706]["sheet_tab"], "Released")
                self.assertEqual(rows[707]["source_key"], "pillows:" + ("5" * 32))
                self.assertEqual(rows[707]["download_source"], "pillows_get")
                self.assertEqual(rows[707]["sheet_tab"], "Released")

    def test_sync_survives_row_insertion_at_top_of_released_sheet(self) -> None:
        from yeat_fp.sheet import released_song_key

        song_talk = _make_song(seed=971, duration_sec=20.0)
        song_v1 = _make_song(seed=972, duration_sec=20.0)
        song_v2 = _make_song(seed=973, duration_sec=20.0)
        song_other = _make_song(seed=974, duration_sec=20.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "shift_safe.db"

            # Seed DB at original row numbers:
            # row 554: Talk (local_rip), row 706: BË QUIET [V1] (physical),
            # row 707: BË QUIET [V2] (ytdlp_yt_fallback), row 708: THE COSTËS (pillows)
            e_talk = _dummy_entry(1, "Talk")
            e_talk.sheet_tab = "Released"
            e_talk.sheet_row = 554
            e_talk.era = "Lyfë"
            e_talk.track_type = "EP Track"
            e_talk.available_length = "Released"
            e_talk.source_key = f"local:{released_song_key('Lyfë', 'Talk', 'EP Track')}"
            e_talk.group_key = released_song_key("Lyfë", "Talk", "EP Track")
            e_talk.all_urls = ["https://open.spotify.com/track/talk123"]

            e_v1 = _dummy_entry(2, "BË QUIET [V1]")
            e_v1.sheet_tab = "Released"
            e_v1.sheet_row = 706
            e_v1.era = "LYFESTYLE"
            e_v1.track_type = "Album Track"
            e_v1.available_length = "Released"
            e_v1.source_key = "pillows:" + ("1" * 32)
            e_v1.group_key = released_song_key("LYFESTYLE", "BË QUIET [V1]", "Album Track")
            e_v1.all_urls = ["https://pillows.su/f/" + ("1" * 32)]

            e_v2 = _dummy_entry(3, "BË QUIET [V2]")
            e_v2.sheet_tab = "Released"
            e_v2.sheet_row = 707
            e_v2.era = "LYFESTYLE"
            e_v2.track_type = "Album Track"
            e_v2.available_length = "Released"
            e_v2.source_key = "ytdlp:be_quiet_v2"
            e_v2.group_key = released_song_key("LYFESTYLE", "BË QUIET [V2]", "Album Track")
            e_v2.all_urls = ["https://soundcloud.com/lilyeat/be-quiet"]

            e_other = _dummy_entry(4, "THE COSTËS")
            e_other.sheet_tab = "Released"
            e_other.sheet_row = 708
            e_other.era = "LYFESTYLE"
            e_other.track_type = "Album Track"
            e_other.available_length = "Released"
            e_other.source_key = "pillows:" + ("4" * 32)
            e_other.group_key = released_song_key("LYFESTYLE", "THE COSTËS", "Album Track")
            e_other.all_urls = ["https://pillows.su/f/" + ("4" * 32)]

            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(e_talk, "local_rip", 20.0, fingerprint_pcm(song_talk))
                db.upsert_indexed_track(e_v1, "pillows_get", 20.0, fingerprint_pcm(song_v1))
                db.upsert_indexed_track(e_v2, "ytdlp_yt_fallback", 20.0, fingerprint_pcm(song_v2))
                db.upsert_indexed_track(e_other, "pillows_get", 20.0, fingerprint_pcm(song_other))

                # Also verify dedupe_released_rows NEVER deletes distinct songs/versions colliding on a row
                with db.conn:
                    db.conn.execute(
                        "UPDATE tracks SET sheet_row = 707 WHERE source_key = ?",
                        (e_v1.source_key,),
                    )
                self.assertEqual(db.dedupe_released_rows(), 0)
                self.assertEqual(db.stats()["indexed_tracks"], 4)
                with db.conn:
                    db.conn.execute(
                        "UPDATE tracks SET sheet_row = 706 WHERE source_key = ?",
                        (e_v1.source_key,),
                    )

            # Now simulate inserting 1 row at the top of the Released sheet (+1 shift:
            # Talk 554->555, BË QUIET [V1] 706->707 (old row of [V2]!), [V2] 707->708, THE COSTËS 708->709)
            def _shifted(src: TrackEntry, delta: int) -> TrackEntry:
                return TrackEntry(
                    source_key=src.source_key,
                    sheet_row=src.sheet_row + delta,
                    era=src.era,
                    name=src.name,
                    full_name_cell=src.full_name_cell,
                    notes=src.notes,
                    track_length=src.track_length,
                    file_date=src.file_date,
                    first_preview=src.first_preview,
                    leak_date=src.leak_date,
                    og_file_leak_date=src.og_file_leak_date,
                    track_type=src.track_type,
                    available_length=src.available_length,
                    quality=src.quality,
                    primary_url=src.primary_url,
                    sheet_tab=src.sheet_tab,
                    sheet_gid=src.sheet_gid,
                    group_key=src.group_key,
                    all_urls=list(src.all_urls),
                )

            shifted_all = [_shifted(e, 1) for e in (e_talk, e_v1, e_v2, e_other)]
            # Note: Talk on the sheet has ytdlp/Spotify key, NOT local:*
            sheet_talk = _shifted(e_talk, 1)
            sheet_talk.source_key = "ytdlp:sc_talk"
            rel_parse = SheetParseResult(
                entries=[sheet_talk, shifted_all[1], shifted_all[2], shifted_all[3]],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=4,
            )
            unrel_parse = SheetParseResult(
                entries=[],
                excluded_non_yeat=[],
                skipped_no_link=[],
                total_matching_length=0,
                released_exports=[],
            )

            with mock.patch("yeat_fp.sync.fetch_unreleased_tracks", return_value=unrel_parse), mock.patch(
                "yeat_fp.sync.fetch_released_tracks", return_value=rel_parse
            ), mock.patch(
                "yeat_fp.sync.fetch_all_released_yeat_rows", return_value=shifted_all
            ):
                summary = asyncio.run(
                    sync_sheet(db_path=db_path, tab="all", show_progress=False)
                )

            self.assertEqual(summary.newly_indexed, 0)
            self.assertEqual(summary.pruned_stale, 0)
            with FingerprintDB(db_path) as db:
                by_name = {
                    r["name"]: (int(r["sheet_row"]), r["source_key"])
                    for r in db.conn.execute(
                        "SELECT name, sheet_row, source_key FROM tracks WHERE status='indexed'"
                    ).fetchall()
                }
                self.assertEqual(len(by_name), 4)
                self.assertEqual(by_name["Talk"][0], 555)
                self.assertEqual(by_name["Talk"][1], e_talk.source_key)
                self.assertEqual(by_name["BË QUIET [V1]"][0], 707)
                self.assertEqual(by_name["BË QUIET [V2]"][0], 708)
                self.assertEqual(by_name["THE COSTËS"][0], 709)

    def test_ultra_short_subhop_phase_and_sped_up_recovery(self) -> None:
        song_a = _make_song(seed=1011, duration_sec=24.0)
        song_b = _make_song(seed=1012, duration_sec=24.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "short_clips.db"
            with YeatFingerprinter(db_path) as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Swërved It"), "pillows_get", 24.0, fingerprint_pcm(song_a)
                )
                fp.db.upsert_indexed_track(
                    _dummy_entry(2, "Other Track"), "pillows_get", 24.0, fingerprint_pcm(song_b)
                )
                fp.db.build_fast_index()

                # 1) 1.2s clip deliberately cut out-of-phase (+128 samples off STFT hop grid) + mild noise
                rng = np.random.default_rng(77)
                start_samp = int(8.0 * SAMPLE_RATE) + 128
                short_seg = song_a[start_samp : start_samp + int(1.2 * SAMPLE_RATE)].copy()
                short_seg += rng.normal(0.0, 0.015, size=short_seg.size).astype(np.float32)
                resp = fp.identify_pcm(short_seg, top_k=3)
                self.assertTrue(resp.matched)
                assert resp.best is not None
                self.assertEqual(resp.best.name, "Swërved It")

                # 2) 1.8s sped-up clip (1.15x) recovers below the old 3.0s cutoff
                fast_song = resample_for_speed(song_a, 1.0 / 1.15)
                s_fast = int(6.0 * SAMPLE_RATE)
                short_fast = fast_song[s_fast : s_fast + int(1.8 * SAMPLE_RATE)]
                resp_fast = fp.identify_pcm(short_fast, top_k=3)
                self.assertTrue(resp_fast.matched)
                assert resp_fast.best is not None
                self.assertEqual(resp_fast.best.name, "Swërved It")
                self.assertAlmostEqual(resp_fast.speed_factor, 1.15, delta=0.04)

                # 3) Pure random noise 1.2s clip must NOT false-positive
                noise = rng.normal(0.0, 0.25, size=int(1.2 * SAMPLE_RATE)).astype(np.float32)
                resp_noise = fp.identify_pcm(noise, top_k=3)
                self.assertFalse(resp_noise.matched)

    def test_concurrent_mmap_hot_reload_refcount(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        song_a = _make_song(seed=1101, duration_sec=20.0)
        song_b = _make_song(seed=1102, duration_sec=20.0)
        q_lms = fingerprint_pcm(song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)])

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "concurrent_reload.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(
                    _dummy_entry(1, "Concurrent A"), "pillows_get", 20.0, fingerprint_pcm(song_a)
                )
                db.build_fast_index()

                errors: list[Exception] = []

                def _reader(iters: int) -> None:
                    try:
                        for _ in range(iters):
                            res = db.identify(q_lms, top_k=2)
                            if not res or res[0].name != "Concurrent A":
                                raise AssertionError(f"Unexpected match: {res}")
                    except Exception as exc:
                        errors.append(exc)

                def _reloader() -> None:
                    try:
                        for i in range(4):
                            # Trigger fresh CSR generations while readers are actively querying
                            with FingerprintDB(db_path) as writer:
                                if i == 1:
                                    writer.upsert_indexed_track(
                                        _dummy_entry(2, "Concurrent B"),
                                        "pillows_get",
                                        20.0,
                                        fingerprint_pcm(song_b),
                                    )
                                writer.build_fast_index()
                    except Exception as exc:
                        errors.append(exc)

                with ThreadPoolExecutor(max_workers=6) as ex:
                    futs = [ex.submit(_reader, 25) for _ in range(5)]
                    futs.append(ex.submit(_reloader))
                    for f in futs:
                        f.result()

                self.assertEqual(errors, [])

    def test_extreme_speeds_075x_130x_and_buried_short_snippet(self) -> None:
        song_a = _make_song(seed=1201, duration_sec=24.0)
        song_b = _make_song(seed=1202, duration_sec=24.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "wide_speed_buried.db"
            with YeatFingerprinter(db_path) as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Wide Song"), "pillows_get", 24.0, fingerprint_pcm(song_a)
                )
                fp.db.upsert_indexed_track(
                    _dummy_entry(2, "Decoy Song"), "pillows_get", 24.0, fingerprint_pcm(song_b)
                )
                fp.db.build_fast_index()

                excerpt = song_a[int(5.0 * SAMPLE_RATE) : int(15.0 * SAMPLE_RATE)]

                # 1) 0.75x heavy slowed
                slow_075 = resample_for_speed(excerpt, 1.0 / 0.75)
                res_075 = fp.identify_pcm(slow_075, top_k=3)
                self.assertTrue(res_075.matched)
                assert res_075.best is not None
                self.assertEqual(res_075.best.name, "Wide Song")
                self.assertAlmostEqual(res_075.speed_factor, 0.75, delta=0.03)

                # 2) 1.30x nightcore / heavy sped up
                fast_130 = resample_for_speed(excerpt, 1.0 / 1.30)
                res_130 = fp.identify_pcm(fast_130, top_k=3)
                self.assertTrue(res_130.matched)
                assert res_130.best is not None
                self.assertEqual(res_130.best.name, "Wide Song")
                self.assertAlmostEqual(res_130.speed_factor, 1.30, delta=0.03)

                # 3) Short 1.5s snippet buried after 9s of quiet talking/noise (12.5s total)
                rng = np.random.default_rng(1203)
                quiet_intro = rng.normal(0.0, 0.015, size=int(9.0 * SAMPLE_RATE)).astype(np.float32)
                quiet_tail = rng.normal(0.0, 0.015, size=int(2.0 * SAMPLE_RATE)).astype(np.float32)
                short_mid = song_a[int(8.0 * SAMPLE_RATE) + 128 : int(9.5 * SAMPLE_RATE) + 128]
                buried = np.concatenate([quiet_intro, short_mid, quiet_tail])
                res_buried = fp.identify_pcm(buried, top_k=3)
                self.assertTrue(res_buried.matched)
                assert res_buried.best is not None
                self.assertEqual(res_buried.best.name, "Wide Song")

    def test_released_wins_source_key_overlap_in_merge(self) -> None:
        from yeat_fp.sync import _merge_parse_results

        unrel = _dummy_entry(1316, "all of it [V1]")
        unrel.sheet_tab = "Unreleased"
        rel = _dummy_entry(1316, "All of it")
        rel.sheet_row = 457
        rel.sheet_tab = "Released"
        merged = _merge_parse_results(
            [
                SheetParseResult([unrel], [], [], 1),
                SheetParseResult([rel], [], [], 1),
            ]
        )
        self.assertEqual(len(merged.entries), 1)
        self.assertEqual(merged.entries[0].sheet_tab, "Released")
        self.assertEqual(merged.entries[0].name, "All of it")

    def test_fast_index_max_posting_and_exact_parity(self) -> None:
        from yeat_fp import fast_index as fi_mod

        song_a = _make_song(seed=1301, duration_sec=20.0)
        song_b = _make_song(seed=1302, duration_sec=20.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "mp_test.db"
            with FingerprintDB(db_path) as db:
                db.upsert_indexed_track(
                    _dummy_entry(1, "Alpha"), "pillows_get", 20.0, fingerprint_pcm(song_a)
                )
                db.upsert_indexed_track(
                    _dummy_entry(2, "Beta"), "pillows_get", 20.0, fingerprint_pcm(song_b)
                )
                sql_res = db.identify(
                    fingerprint_pcm(song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)]),
                    top_k=3,
                )
                db.build_fast_index()
                q_lms = fingerprint_pcm(song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)])
                idx_res = db.identify(q_lms, top_k=3)
                self.assertEqual(idx_res[0].track_id, sql_res[0].track_id)
                self.assertEqual(idx_res[0].aligned_hits, sql_res[0].aligned_hits)
                self.assertEqual(idx_res[0].exact_hits, sql_res[0].exact_hits)

                fast_idx = db._get_fast_index()
                assert fast_idx is not None
                with mock.patch.object(fi_mod, "LARGE_INDEX_MIN_UNIQUE_HASHES", 1):
                    capped = fast_idx.query_top_tracks(
                        list(set(q_lms)), raw_limit=5, max_posting=1
                    )
                    self.assertTrue(capped)
                    self.assertEqual(capped[0][4], sql_res[0].track_id)
                    # Floor check: even with max_posting=0.5 (none <= 0), short-clip floor keeps hits
                    h_list = list(set(q_lms))[:30]
                    floored = fast_idx.query_top_tracks(
                        h_list, raw_limit=5, max_posting=1
                    )
                    self.assertTrue(floored)
                    self.assertEqual(floored[0][4], sql_res[0].track_id)

    def test_single_pass_npy_header_csr_v2_roundtrip(self) -> None:
        from yeat_fp.fast_index import _make_npy_u32_1d_header

        for n in (0, 1, 1234, 37_378_104):
            hdr = _make_npy_u32_1d_header(n, 128)
            self.assertEqual(len(hdr), 128)
            self.assertTrue(hdr.startswith(b"\x93NUMPY\x01\x00"))
            self.assertTrue(hdr.endswith(b"\n"))

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "empty_csr.db"
            with FingerprintDB(db_path) as db:
                meta = db.build_fast_index()
                self.assertEqual(meta["rows_written"], 0)
                self.assertEqual(meta["unique_hashes"], 0)
                uniq_p, off_p, tt_p, _ = csr_paths_for(db_path)
                self.assertEqual(np.load(str(uniq_p), mmap_mode="r").shape, (0,))
                self.assertEqual(np.load(str(off_p), mmap_mode="r").shape, (1,))
                self.assertEqual(np.load(str(tt_p), mmap_mode="r").shape, (0,))

    def test_zero_write_open_and_metadata_cache_invalidation(self) -> None:
        song_a = _make_song(seed=1401, duration_sec=20.0)
        q_lms = fingerprint_pcm(song_a[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)])
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "zw_cache.db"
            with FingerprintDB(db_path) as writer:
                writer.upsert_indexed_track(
                    _dummy_entry(1, "Original Title"),
                    "pillows_get",
                    20.0,
                    fingerprint_pcm(song_a),
                )
                writer.build_fast_index()

            # Flush WAL once and record timestamps
            with FingerprintDB(db_path) as reader:
                self.assertEqual(
                    int(reader.conn.execute("PRAGMA user_version").fetchone()[0]), 4
                )
                st_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
                res1 = reader.identify(q_lms, top_k=2)
                self.assertEqual(res1[0].name, "Original Title")
                _ = reader.stats()

            # Second read-only open must NOT write to DB file
            with FingerprintDB(db_path) as reader2:
                res2 = reader2.identify(q_lms, top_k=2)
                self.assertEqual(res2[0].name, "Original Title")
                st_after = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
                self.assertEqual(st_before, st_after)

                # External connection updates metadata -> PRAGMA data_version invalidates cache
                with FingerprintDB(db_path) as writer2:
                    updated = _dummy_entry(1, "Renamed Track")
                    writer2.upsert_tracks_metadata_bulk([updated])

                res3 = reader2.identify(q_lms, top_k=2)
                self.assertEqual(res3[0].name, "Renamed Track")

    def test_sibling_song_ratio_in_short_and_sped_up_fallback(self) -> None:
        song_base = _make_song(seed=1501, duration_sec=24.0)
        rng = np.random.default_rng(1502)
        song_rel = (song_base + rng.normal(0.0, 0.008, size=len(song_base))).astype(
            np.float32
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "sibling_fb.db") as fp:
                e_demo = _dummy_entry(1, "2 Rich [V1]")
                e_demo.full_name_cell = "2 Rich [V1]\n(Flawless)"
                e_demo.sheet_tab = "Unreleased"
                e_demo.track_type = "Demo"
                fp.db.upsert_indexed_track(
                    e_demo, "pillows_get", 24.0, fingerprint_pcm(song_base)
                )

                e_rel = _dummy_entry(2, "Flawless")
                e_rel.full_name_cell = "Flawless\n(2 Rich)"
                e_rel.sheet_tab = "Released"
                e_rel.track_type = "EP Track"
                fp.db.upsert_indexed_track(
                    e_rel, "local_rip", 24.0, fingerprint_pcm(song_rel)
                )
                fp.db.build_fast_index()

                # Short 1.4s out-of-phase clip matches despite identical sibling version
                start = int(6.0 * SAMPLE_RATE) + 128
                short_clip = song_base[start : start + int(1.4 * SAMPLE_RATE)]
                r_short = fp.identify_pcm(short_clip, top_k=3)
                self.assertTrue(r_short.matched)
                assert r_short.best is not None
                self.assertIn(r_short.best.name, {"Flawless", "2 Rich [V1]"})

                # Short 2.0s sped-up 1.15x clip matches despite identical sibling version
                fast_song = resample_for_speed(song_base, 1.0 / 1.15)
                s_fast = int(5.0 * SAMPLE_RATE)
                fast_clip = fast_song[s_fast : s_fast + int(2.0 * SAMPLE_RATE)]
                r_fast = fp.identify_pcm(fast_clip, top_k=3)
                self.assertTrue(r_fast.matched)
                assert r_fast.best is not None
                self.assertIn(r_fast.best.name, {"Flawless", "2 Rich [V1]"})

    def test_quiet_recording_normalization_fallback(self) -> None:
        from yeat_fp.fingerprint import normalize_quiet_pcm

        song = _make_song(seed=1601, duration_sec=20.0)
        excerpt = song[int(4.0 * SAMPLE_RATE) : int(14.0 * SAMPLE_RATE)]
        peak = float(np.max(np.abs(excerpt)))
        quiet = (excerpt * (0.04 / peak)).astype(np.float32)

        normed = normalize_quiet_pcm(quiet)
        self.assertIsNotNone(normed)
        assert normed is not None
        self.assertAlmostEqual(float(np.max(np.abs(normed))), 0.8, delta=0.01)
        self.assertIsNone(normalize_quiet_pcm(excerpt))

        with tempfile.TemporaryDirectory() as tmpdir:
            with YeatFingerprinter(Path(tmpdir) / "quiet.db") as fp:
                fp.db.upsert_indexed_track(
                    _dummy_entry(1, "Quiet Grail"),
                    "pillows_get",
                    20.0,
                    fingerprint_pcm(song),
                )
                fp.db.build_fast_index()
                resp = fp.identify_pcm(quiet, top_k=3)
                self.assertTrue(resp.matched)
                assert resp.best is not None
                self.assertEqual(resp.best.name, "Quiet Grail")

    def test_multiphase_stft_and_bisect_slice_parity(self) -> None:
        from yeat_fp.api import _SHORT_CLIP_PHASES, _slice_landmarks
        from yeat_fp.fingerprint import extract_peaks_multiphase

        song = _make_song(seed=1701, duration_sec=6.0)
        mp = extract_peaks_multiphase(
            song, _SHORT_CLIP_PHASES, peak_percentile=55.0, neighborhood=(7, 9)
        )
        for ph in _SHORT_CLIP_PHASES:
            ref = extract_peaks(
                song[ph:] if ph > 0 else song,
                peak_percentile=55.0,
                neighborhood=(7, 9),
            )
            self.assertEqual(mp[ph].shape, ref.shape)
            self.assertTrue(np.array_equal(mp[ph], ref), f"Mismatch at phase {ph}")

        lms = generate_landmarks(mp[0])
        lm_times = [t for _, t in lms]
        for f0, f1 in ((0, 50), (20, 90), (45, 130), (100, 300)):
            self.assertEqual(
                _slice_landmarks(lms, f0, f1, lm_times=lm_times),
                _slice_landmarks(lms, f0, f1),
            )

    def test_search_tracks_accent_insensitive_and_failed_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with FingerprintDB(Path(tmpdir) / "search_qol.db") as db:
                e1 = _dummy_entry(1, "Flawlëss")
                e1.sheet_tab = "Released"
                e1.sheet_row = 553
                e1.era = "Lyfë"
                db.upsert_indexed_track(e1, "local_rip", 176.0, [(1, 1)])

                e2 = _dummy_entry(2, "Morning Mudd")
                e2.sheet_tab = "Unreleased"
                e2.sheet_row = 200
                e2.era = "Up 2 Më"
                db.upsert_indexed_track(e2, "pillows_get", 150.0, [(2, 2)])

                e3 = _dummy_entry(3, "Dead Link")
                e3.sheet_tab = "Released"
                e3.sheet_row = 12
                db.mark_track_failed(e3, "HTTP 404")

                e4 = _dummy_entry(4, "Bad Unrel")
                e4.sheet_tab = "Unreleased"
                e4.sheet_row = 99
                db.mark_track_failed(e4, "HTTP 500")

                r_flaw = db.search_tracks("flawless")
                self.assertEqual(len(r_flaw), 1)
                self.assertEqual(r_flaw[0]["name"], "Flawlëss")
                self.assertIn("range=C553", r_flaw[0]["sheet_url"])

                r_era = db.search_tracks("up 2 me")
                self.assertEqual(len(r_era), 1)
                self.assertEqual(r_era[0]["name"], "Morning Mudd")

                self.assertEqual(db.search_tracks("flawless", tab="unreleased"), [])
                self.assertEqual(len(db.search_tracks("dead", status="failed")), 1)

                failed_all = db.list_failed_tracks()
                self.assertEqual(len(failed_all), 2)
                failed_rel = db.list_failed_tracks(tab="released")
                self.assertEqual(len(failed_rel), 1)
                self.assertEqual(failed_rel[0]["name"], "Dead Link")
                self.assertIn("range=C12", failed_rel[0]["sheet_url"])

    def test_migrate_promoted_bell_pair_removes_local_rip_and_is_idempotent(self) -> None:
        import json

        song = _make_song(seed=1801, duration_sec=22.0)
        lms = fingerprint_pcm(song)
        q_lms = fingerprint_pcm(song[int(2.0 * SAMPLE_RATE) : int(10.0 * SAMPLE_RATE)])
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "bell_mig.db"
            with FingerprintDB(db_path) as db:
                rel_entry = _dummy_entry(738, "The Bell")
                rel_entry.sheet_row = 738
                rel_entry.source_key = "local:song:released:0dddd4661bcf84f3"
                rel_entry.sheet_tab = "Released"
                rel_entry.sheet_gid = "1617341558"
                rel_entry.era = "DANGEROUS SUMMER"
                rel_entry.recording_era = "ADL [V2]"
                rel_entry.track_type = "Single"
                rel_entry.available_length = "Released"
                rel_entry.quality = "Yes"
                rel_entry.primary_url = "https://yeat.lnk.to/TheBell"
                rel_entry.all_urls = [
                    "https://yeat.lnk.to/TheBell",
                    "https://open.spotify.com/track/3p1wCo1LLu41XK83rHO4K8",
                ]
                rel_entry.group_key = "song:released:0dddd4661bcf84f3"
                db.upsert_indexed_track(rel_entry, "local_rip", 22.0, lms)

                master_entry = _dummy_entry(2050, "The Bell [V5]")
                master_entry.source_key = "imgur:gVkEGaC"
                master_entry.sheet_tab = "Unreleased"
                master_entry.sheet_gid = "1241081326"
                master_entry.era = "ADL [V2]"
                master_entry.track_type = "Master"
                master_entry.available_length = "OG File"
                master_entry.quality = "Lossless"
                master_entry.primary_url = "https://imgur.gg/f/gVkEGaC"
                master_entry.all_urls = ["https://imgur.gg/f/gVkEGaC"]
                master_entry.group_key = "song:imgur:gVkEGaC"
                db.upsert_indexed_track(master_entry, "imgur_gg", 22.0, lms)
                db.build_fast_index()

            # Reopen triggers automatic one-time migration
            with FingerprintDB(db_path) as db2:
                rows = db2.conn.execute(
                    "SELECT source_key, sheet_tab, sheet_row, era, recording_era, name, "
                    "download_source, all_urls_json FROM tracks ORDER BY id"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                r = rows[0]
                self.assertEqual(r["source_key"], "imgur:gVkEGaC")
                self.assertEqual(r["sheet_tab"], "Released")
                self.assertEqual(r["sheet_row"], 738)
                self.assertEqual(r["era"], "DANGEROUS SUMMER")
                self.assertEqual(r["recording_era"], "ADL [V2]")
                self.assertEqual(r["name"], "The Bell")
                self.assertEqual(r["download_source"], "imgur_gg")
                urls = json.loads(r["all_urls_json"])
                self.assertEqual(urls[0], "https://imgur.gg/f/gVkEGaC")
                self.assertIn("https://open.spotify.com/track/3p1wCo1LLu41XK83rHO4K8", urls)

                # Identify returns only the single promoted Released track
                hits = db2.identify(q_lms, top_k=5)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].sheet_tab, "Released")
                self.assertEqual(hits[0].name, "The Bell")
                self.assertEqual(hits[0].source_key, "imgur:gVkEGaC")

                st_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)

            # Re-opening again is strictly read-only / zero writes
            with FingerprintDB(db_path) as db3:
                _ = db3.stats()
                st_after = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
                self.assertEqual(st_before, st_after)

    def test_timeline_consolidates_pingpong_sibling_versions_without_hijacking_og(
        self,
    ) -> None:
        from yeat_fp.api import _consolidate_sibling_timeline_windows
        from yeat_fp.db import MatchResult

        def _mr(
            tid: int,
            sk: str,
            name: str,
            full_name: str,
            tab: str,
            ttype: str,
            hits: int,
            acc: float,
            *,
            conf: bool = True,
        ) -> MatchResult:
            return MatchResult(
                track_id=tid,
                source_key=sk,
                group_key=sk,
                sheet_row=tid,
                name=name,
                full_name_cell=full_name,
                era="2 Alivë",
                available_length="Released" if tab == "Released" else "OG File",
                quality="Yes" if tab == "Released" else "CD Quality",
                track_type=ttype,
                track_length="2:34",
                leak_date="",
                og_file_leak_date="",
                notes="",
                primary_url="",
                sheet_url="",
                aligned_hits=hits,
                exact_hits=hits,
                total_hits=hits,
                match_time_sec=0.0,
                accuracy_pct=acc,
                confidence="high" if conf else "low",
                is_confident=conf,
                sheet_tab=tab,
            )

        # 1) Ping-ponging Released vs Unreleased OG + distinct outro song (Nvr again)
        win_results = []
        win_cands = []
        spec = [
            (0.0, 18.0, 100, 89.4, True, 93, 73.2, True, "rel"),
            (10.0, 28.0, 238, 88.2, True, 245, 95.2, True, "unr"),
            (20.0, 38.0, 356, 93.9, True, 364, 97.0, True, "unr"),
            (30.0, 48.0, 191, 89.5, True, 189, 72.5, True, "rel"),
            (40.0, 58.0, 141, 62.8, True, 160, 87.6, True, "unr"),
            (50.0, 68.0, 57, 50.7, True, 29, 17.1, False, "rel"),
        ]
        for s, e, rh, ra, rc, uh, ua, uc, winner in spec:
            m_rel = _mr(
                1, "rel:ont", "On tha linë", "On tha linë\n(on tha line)", "Released", "Album Track", rh, ra, conf=rc
            )
            m_unr = _mr(
                2, "unr:ont", "on tha line [V1]", "on tha line [V1]\n(On tha linë)", "Unreleased", "OG", uh, ua, conf=uc
            )
            cands = [m_rel, m_unr] if winner == "rel" else [m_unr, m_rel]
            win_results.append((s, e, cands[0], 1.0, 0.0))
            win_cands.append(cands)
        nvr = _mr(3, "rel:nvr", "Nvr again", "Nvr again", "Released", "Album Track", 40, 55.0, conf=True)
        win_results.append((60.0, 78.0, nvr, 1.0, 0.0))
        win_cands.append([nvr])

        fixed = _consolidate_sibling_timeline_windows(win_results, win_cands, 25.0)
        self.assertTrue(all(w[2].source_key == "rel:ont" for w in fixed[:6]))
        self.assertEqual(fixed[6][2].source_key, "rel:nvr")

        # 2) Genuine Unreleased OG dominating all windows must NOT be hijacked by Released
        og_results = []
        og_cands = []
        for idx in range(4):
            s, e = idx * 10.0, idx * 10.0 + 18.0
            m_unr = _mr(
                2, "unr:ont", "on tha line [V1]", "on tha line [V1]\n(On tha linë)", "Unreleased", "OG", 260, 96.0, conf=True
            )
            m_rel = _mr(
                1, "rel:ont", "On tha linë", "On tha linë\n(on tha line)", "Released", "Album Track", 150, 58.0, conf=(idx == 0)
            )
            og_results.append((s, e, m_unr, 1.0, 0.0))
            og_cands.append([m_unr, m_rel])
        fixed_og = _consolidate_sibling_timeline_windows(og_results, og_cands, 25.0)
        self.assertTrue(all(w[2].source_key == "unr:ont" for w in fixed_og))

        # 3) Distinct A -> B -> A mashup stays 3 separate segments
        a1 = _mr(10, "unr:aint", "Aint worried", "Aint worried", "Unreleased", "Throwaway", 120, 94.0)
        b1 = _mr(11, "unr:not", "not worried", "not worried", "Unreleased", "Throwaway", 140, 98.0)
        a2 = _mr(10, "unr:aint", "Aint worried", "Aint worried", "Unreleased", "Throwaway", 118, 94.0)
        mash_res = [(0.0, 18.0, a1, 1.0, 0.0), (15.0, 33.0, b1, 1.0, 0.0), (30.0, 48.0, a2, 1.0, 0.0)]
        mash_cands = [[a1], [b1], [a2]]
        fixed_mash = _consolidate_sibling_timeline_windows(mash_res, mash_cands, 25.0)
        self.assertEqual([w[2].source_key for w in fixed_mash], ["unr:aint", "unr:not", "unr:aint"])


if __name__ == "__main__":
    unittest.main()
