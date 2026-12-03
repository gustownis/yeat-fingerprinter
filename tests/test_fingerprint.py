"""Unit tests for constellation fingerprinting and SQLite DB matching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from yeat_fp.api import YeatFingerprinter
from yeat_fp.config import SAMPLE_RATE
from yeat_fp.db import FingerprintDB, import_snapshot
from yeat_fp.fingerprint import (
    extract_peaks,
    fingerprint_pcm,
    generate_landmarks,
    resample_for_speed,
)
from yeat_fp.sheet import TrackEntry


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
                e_unrel.notes = 'Pre-mp3cut.net export of track 8 on 4L, "Off Tha Lot."'
                e_unrel.sheet_tab = "Unreleased"
                e_unrel.sheet_row = 1075
                e_unrel.track_type = "OG"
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


if __name__ == "__main__":
    unittest.main()
