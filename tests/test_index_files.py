"""Index cleanup and .env loading on files a user may have made by hand."""

from __future__ import annotations

import os

from tests.sync_helpers import released_entry
from yeat_fp.config import load_env
from yeat_fp.db import FingerprintDB


def test_rebuild_keeps_the_index_of_a_backup_database(tmp_path):
    for name in ("fingerprints.backup.db", "fingerprints.db", "fingerprints.db"):
        with FingerprintDB(tmp_path / name) as db:
            db.upsert_indexed_track(released_entry("A", "pillows:a", 2), "pillows_get", 90.0, [(1, 1)])
            db.build_fast_index()
    with FingerprintDB(tmp_path / "fingerprints.backup.db") as db:
        assert db.has_fast_index()
    assert len(list(tmp_path.glob("fingerprints.g*.npy"))) == 3  # old generation still removed


def test_env_file_saved_with_bom_keeps_its_first_key(tmp_path, monkeypatch):
    monkeypatch.delenv("YEAT_FP_BOM_TEST", raising=False)
    env = tmp_path / ".env"
    env.write_text("YEAT_FP_BOM_TEST=1\n", encoding="utf-8-sig")
    load_env(env)
    assert os.environ.pop("YEAT_FP_BOM_TEST", None) == "1"
