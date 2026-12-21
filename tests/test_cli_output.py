"""CLI output must survive being piped on Windows."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from tests.sync_helpers import released_entry
from yeat_fp.db import FingerprintDB


def test_piped_json_is_utf8(tmp_path):
    title = "Lyf\u00eb \u266b"
    db_path = tmp_path / "t.db"
    with FingerprintDB(db_path) as db:
        db.upsert_indexed_track(released_entry(title, "pillows:a", 2), "pillows_get", 90.0, [(1, 1)])
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONUTF8", "PYTHONIOENCODING"}}
    proc = subprocess.run(
        [sys.executable, "-m", "yeat_fp", "search", "lyf", "--json", "--db", str(db_path)],
        capture_output=True, env=env, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert title in json.dumps(json.loads(proc.stdout.decode("utf-8")), ensure_ascii=False)
