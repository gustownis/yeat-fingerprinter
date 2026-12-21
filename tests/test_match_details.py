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
