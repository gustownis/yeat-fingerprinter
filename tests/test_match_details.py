"""Verdict and timestamps reported for a match."""

from __future__ import annotations

import numpy as np
import pytest

from tests.sync_helpers import released_entry
from tests.test_fingerprint import _make_song
from yeat_fp.api import YeatFingerprinter
from yeat_fp.config import SAMPLE_RATE
from yeat_fp.db import FingerprintDB
from yeat_fp.fingerprint import fingerprint_pcm


def test_verdict_does_not_depend_on_top_k(tmp_path):
    shared = [(h, h) for h in range(1, 37)]  # the same beat in two different songs
    with FingerprintDB(tmp_path / "t.db") as db:
        for i, name in enumerate(("Alpha", "Bravo")):
            own = [(10_000 * (i + 1) + n, n) for n in range(400)]
            db.upsert_indexed_track(
                released_entry(name, f"pillows:{i}", i + 2), "pillows_get", 150.0, shared + own
            )
        query = shared + [(90_000 + n, n) for n in range(300)]
        one, five = db.identify(query, top_k=1), db.identify(query, top_k=5)
    assert len(one) == 1
    assert (one[0].is_confident, one[0].accuracy_pct) == (five[0].is_confident, five[0].accuracy_pct)


@pytest.fixture
def song_fp(tmp_path):
    song = _make_song(seed=11, duration_sec=90.0)
    with FingerprintDB(tmp_path / "t.db") as db:
        for i, pcm in enumerate((song, _make_song(seed=12, duration_sec=60.0))):
            db.upsert_indexed_track(
                released_entry(f"Song {i}", f"pillows:{i}", i + 2), "pillows_get", 90.0, fingerprint_pcm(pcm)
            )
        db.build_fast_index()
    fp = YeatFingerprinter(tmp_path / "t.db")
    yield fp, song
    fp.close()


def _noise(sec, level):
    return np.random.default_rng(3).normal(0, level, int(sec * SAMPLE_RATE)).astype(np.float32)


def test_timeline_song_position_belongs_to_the_segment_start(song_fp):
    fp, song = song_fp
    clip = song[20 * SAMPLE_RATE : 80 * SAMPLE_RATE].copy()
    clip[: 15 * SAMPLE_RATE] += _noise(15, 0.05)  # later windows match better than the first
    (seg,) = fp.identify_timeline_pcm(clip, 60.0).segments
    assert seg.start_sec == 0.0
    assert seg.match.match_time_sec == pytest.approx(20.0, abs=0.3)


def test_clip_start_points_at_the_song_not_the_intro(song_fp):
    fp, song = song_fp
    clip = np.concatenate([_noise(8, 0.02), song[: 12 * SAMPLE_RATE]])
    res = fp._identify_pcm(clip, 20.0, 5)
    assert res.matched
    assert res.clip_offset_sec == pytest.approx(8.0, abs=0.3)
    assert res.best.match_time_sec == 0.0


def test_timeline_segment_starts_when_the_song_does(song_fp):
    fp, song = song_fp
    clip = np.concatenate([_noise(14, 0.02), song[: 40 * SAMPLE_RATE]])
    (seg,) = fp.identify_timeline_pcm(clip, 54.0).segments
    assert seg.start_sec == pytest.approx(14.0, abs=0.3)
    assert seg.match.match_time_sec == 0.0
