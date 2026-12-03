"""Memory-mapped sorted NumPy binary index for sub-50ms fingerprint queries."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .config import DSP_VERSION


def index_paths_for(db_path: Path) -> tuple[Path, Path, Path]:
    """Return (hashes.npy, track_t.npy, index.json) sidecar paths for a DB."""
    base = db_path.with_suffix("")
    return (
        Path(f"{base}.hashes.npy"),
        Path(f"{base}.track_t.npy"),
        Path(f"{base}.index.json"),
    )


class FastMmapIndex:
    """Read-only memory-mapped (hash, track_t) index backed by NumPy searchsorted."""

    def __init__(
        self, hashes_path: Path, track_t_path: Path, total_fingerprints: int
    ) -> None:
        self.hashes = np.load(str(hashes_path), mmap_mode="r")
        self.track_t = np.load(str(track_t_path), mmap_mode="r")
        self.total_fingerprints = total_fingerprints

    @classmethod
    def load_if_fresh(
        cls, db_path: Path, expected_count: int
    ) -> FastMmapIndex | None:
        """Load sidecar mmap arrays if they exist and match the DB's landmark count."""
        hashes_p, track_t_p, meta_p = index_paths_for(db_path)
        if not (hashes_p.is_file() and track_t_p.is_file() and meta_p.is_file()):
            return None
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if meta.get("dsp_version") != DSP_VERSION:
            return None
        if int(meta.get("total_fingerprints", -1)) != expected_count:
            return None
        if expected_count == 0:
            return None
        try:
            return cls(hashes_p, track_t_p, expected_count)
        except Exception:
            return None

    def query_offsets(
        self, query_pairs: list[tuple[int, int]]
    ) -> dict[int, Counter[int]]:
        """Vectorized binary search and delta-t offset histogramming in C/NumPy."""
        if not query_pairs or len(self.hashes) == 0:
            return {}

        q_arr = np.asarray(query_pairs, dtype=np.int64)
        q_hashes = q_arr[:, 0].astype(np.uint32)
        q_times = q_arr[:, 1]

        left = np.searchsorted(self.hashes, q_hashes, side="left")
        right = np.searchsorted(self.hashes, q_hashes, side="right")
        hit_idx = np.flatnonzero(right > left)
        if hit_idx.size == 0:
            return {}

        counts = right[hit_idx] - left[hit_idx]
        matched_track_t = np.concatenate(
            [
                self.track_t[int(l) : int(r)]
                for l, r in zip(left[hit_idx].tolist(), right[hit_idx].tolist())
            ]
        ).astype(np.int64)
        matched_qt = np.repeat(q_times[hit_idx], counts)

        track_ids = matched_track_t >> 16
        db_t = matched_track_t & 0xFFFF
        delta_shifted = db_t - matched_qt + 65536
        valid = (delta_shifted >= 0) & (delta_shifted < 131072)
        if not np.all(valid):
            track_ids = track_ids[valid]
            delta_shifted = delta_shifted[valid]
        if track_ids.size == 0:
            return {}

        keys = (track_ids << 18) | delta_shifted
        uniq_keys, hit_counts = np.unique(keys, return_counts=True)

        offsets: dict[int, Counter[int]] = defaultdict(Counter)
        for k, cnt in zip(uniq_keys.tolist(), hit_counts.tolist()):
            tid = k >> 18
            dt = (k & 0x3FFFF) - 65536
            offsets[tid][dt] = cnt
        return offsets


def build_mmap_index_from_conn(
    conn: sqlite3.Connection, db_path: Path
) -> dict[str, Any]:
    """Stream sorted fingerprints from SQLite into memory-mapped .npy files."""
    hashes_p, track_t_p, meta_p = index_paths_for(db_path)
    row = conn.execute("SELECT COUNT(*) AS cnt FROM fingerprints").fetchone()
    count = int(row["cnt"] if isinstance(row, sqlite3.Row) else row[0])

    row_sum = conn.execute(
        "SELECT COALESCE(SUM(fingerprint_count), 0) AS s FROM tracks WHERE status = 'indexed'"
    ).fetchone()
    indexed_sum = int(
        row_sum["s"] if isinstance(row_sum, sqlite3.Row) else row_sum[0]
    )

    tmp_hashes = Path(f"{hashes_p}.tmp.npy")
    tmp_track_t = Path(f"{track_t_p}.tmp.npy")

    if count == 0:
        np.save(str(tmp_hashes), np.empty((0,), dtype=np.uint32))
        np.save(str(tmp_track_t), np.empty((0,), dtype=np.uint32))
    else:
        mm_h = np.lib.format.open_memmap(
            str(tmp_hashes), mode="w+", dtype=np.uint32, shape=(count,)
        )
        mm_t = np.lib.format.open_memmap(
            str(tmp_track_t), mode="w+", dtype=np.uint32, shape=(count,)
        )
        cur = conn.execute("SELECT hash, track_t FROM fingerprints")
        pos = 0
        batch_size = 500_000
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            arr = np.asarray(rows, dtype=np.uint32)
            n = len(arr)
            mm_h[pos : pos + n] = arr[:, 0]
            mm_t[pos : pos + n] = arr[:, 1]
            pos += n
        mm_h.flush()
        mm_t.flush()
        del mm_h, mm_t

    tmp_hashes.replace(hashes_p)
    tmp_track_t.replace(track_t_p)

    meta = {
        "total_fingerprints": indexed_sum if indexed_sum > 0 else count,
        "rows_written": count,
        "dsp_version": DSP_VERSION,
    }
    meta_p.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    size_mb = round((hashes_p.stat().st_size + track_t_p.stat().st_size) / (1024 * 1024), 2)
    meta["size_mb"] = size_mb
    return meta
