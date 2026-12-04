"""Memory-mapped CSR v2 NumPy index and vectorized delta-t voting."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .config import DSP_VERSION

INDEX_VERSION = 2


def index_paths_for(db_path: Path) -> tuple[Path, Path, Path]:
    """Return legacy v1 sidecar paths (hashes.npy, track_t.npy, index.json)."""
    base = db_path.with_suffix("")
    return (
        Path(f"{base}.hashes.npy"),
        Path(f"{base}.track_t.npy"),
        Path(f"{base}.index.json"),
    )


def csr_paths_for(db_path: Path) -> tuple[Path, Path, Path, Path]:
    """Return active CSR v2 sidecar paths (uniq_hashes, offsets, track_t, index.json)."""
    base = db_path.with_suffix("")
    meta_p = Path(f"{base}.index.json")
    default = (
        Path(f"{base}.uniq_hashes.npy"),
        Path(f"{base}.offsets.npy"),
        Path(f"{base}.track_t.npy"),
        meta_p,
    )
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            files = meta.get("files")
            if isinstance(files, dict):
                return (
                    db_path.parent / files["uniq_hashes"],
                    db_path.parent / files["offsets"],
                    db_path.parent / files["track_t"],
                    meta_p,
                )
        except Exception:
            pass
    return default


def _close_mmap_array(arr: np.ndarray | None) -> None:
    """Close underlying mmap object on Windows so files can be replaced safely."""
    if arr is None:
        return
    mm = getattr(arr, "_mmap", None)
    if mm is not None:
        try:
            mm.close()
        except Exception:
            pass


class FastMmapIndex:
    """Read-only memory-mapped CSR (uniq_hashes, offsets, track_t) fingerprint index."""

    def __init__(
        self,
        uniq_hashes_path: Path,
        offsets_path: Path,
        track_t_path: Path,
        total_fingerprints: int,
        *,
        meta_mtime_ns: int = 0,
        meta_size: int = 0,
        size_mb: float = 0.0,
    ) -> None:
        self.uniq_hashes: np.ndarray = np.load(str(uniq_hashes_path), mmap_mode="r")
        self.offsets: np.ndarray = np.load(str(offsets_path), mmap_mode="r")
        self.track_t: np.ndarray = np.load(str(track_t_path), mmap_mode="r")
        self.total_fingerprints = total_fingerprints
        self.meta_mtime_ns = meta_mtime_ns
        self.meta_size = meta_size
        self.index_version = INDEX_VERSION
        self.size_mb = size_mb

    def close(self) -> None:
        """Release all memory-mapped file handles."""
        _close_mmap_array(self.uniq_hashes)
        _close_mmap_array(self.offsets)
        _close_mmap_array(self.track_t)
        self.uniq_hashes = np.empty((0,), dtype=np.uint32)
        self.offsets = np.zeros((1,), dtype=np.uint32)
        self.track_t = np.empty((0,), dtype=np.uint32)

    @classmethod
    def load_if_fresh(
        cls, db_path: Path, expected_count: int
    ) -> FastMmapIndex | None:
        """Load CSR v2 mmap arrays if they exist and match the DB landmark count."""
        if expected_count <= 0:
            return None
        uniq_p, off_p, tt_p, meta_p = csr_paths_for(db_path)
        if not (
            uniq_p.is_file() and off_p.is_file() and tt_p.is_file() and meta_p.is_file()
        ):
            return None
        try:
            st = meta_p.stat()
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if meta.get("dsp_version") != DSP_VERSION:
            return None
        if int(meta.get("index_version", 1)) != INDEX_VERSION:
            return None
        if int(meta.get("total_fingerprints", -1)) != expected_count:
            return None
        try:
            size_mb = round(
                (uniq_p.stat().st_size + off_p.stat().st_size + tt_p.stat().st_size)
                / (1024 * 1024),
                2,
            )
            return cls(
                uniq_p,
                off_p,
                tt_p,
                expected_count,
                meta_mtime_ns=st.st_mtime_ns,
                meta_size=st.st_size,
                size_mb=size_mb,
            )
        except Exception:
            return None

    def _gather_hits(
        self, query_pairs: list[tuple[int, int]]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Binary-search unique hashes and return (track_ids, shifted_delta_t)."""
        out_tt, delta_shifted = self._gather_valid_deltas(query_pairs)
        if out_tt.size == 0:
            empty = np.empty((0,), dtype=np.int64)
            return empty, empty
        return (out_tt.astype(np.int64) >> 16), delta_shifted.astype(np.int64)

    def _gather_valid_deltas(
        self, query_pairs: list[tuple[int, int]]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Binary-search unique hashes and return (packed_track_t_uint32, delta_shifted_int32)."""
        if not query_pairs or len(self.uniq_hashes) == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)

        q_arr = np.asarray(query_pairs, dtype=np.int64)
        q_h = q_arr[:, 0].astype(np.uint32)
        q_t = q_arr[:, 1].astype(np.int32)

        idx = np.searchsorted(self.uniq_hashes, q_h, side="left")
        valid = idx < len(self.uniq_hashes)
        if np.any(valid):
            valid[valid] &= self.uniq_hashes[idx[valid]] == q_h[valid]
        idx = idx[valid]
        if idx.size == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)
        qt_v = q_t[valid]

        l_bounds = self.offsets[idx].astype(np.int64)
        r_bounds = self.offsets[idx + 1].astype(np.int64)
        counts = r_bounds - l_bounds
        non_empty = counts > 0
        if not np.all(non_empty):
            l_bounds = l_bounds[non_empty]
            r_bounds = r_bounds[non_empty]
            counts = counts[non_empty]
            qt_v = qt_v[non_empty]
        total_hits = int(counts.sum())
        if total_hits == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)

        # Pure-NumPy GIL-free gather via cumsum index generation.
        idx_out = np.ones(total_hits, dtype=np.int64)
        idx_out[0] = l_bounds[0]
        if l_bounds.size > 1:
            starts = np.cumsum(counts[:-1])
            idx_out[starts] = l_bounds[1:] - r_bounds[:-1] + 1
        np.cumsum(idx_out, out=idx_out)
        out_tt = self.track_t[idx_out]

        matched_qt = np.repeat(qt_v, counts)
        db_t = (out_tt & np.uint32(0xFFFF)).astype(np.int32)
        delta_shifted = db_t - matched_qt + 65536
        ok = (delta_shifted >= 0) & (delta_shifted < 131072)
        if not np.all(ok):
            out_tt = out_tt[ok]
            delta_shifted = delta_shifted[ok]
        return out_tt, delta_shifted

    def query_top_tracks(
        self, query_pairs: list[tuple[int, int]], raw_limit: int = 25
    ) -> list[tuple[int, int, int, int, int]]:
        """Vectorized C/NumPy lookup + ±1 frame smoothed offset voting.

        Returns sorted list of (best_smoothed, best_exact, total_hits, best_dt, track_id).
        """
        out_tt, delta_shifted = self._gather_valid_deltas(query_pairs)
        if out_tt.size == 0:
            return []

        tids_u32 = out_tt >> np.uint32(16)
        if int(tids_u32.max()) < 32768:
            shift = 17
            mask = 0x1FFFF
            keys = (tids_u32 << np.uint32(shift)) | delta_shifted.astype(np.uint32)
            one = np.uint32(1)
            mask_val = np.uint32(mask)
            max_delta = np.uint32(131071)
        else:
            shift = 18
            mask = 0x3FFFF
            keys = (tids_u32.astype(np.int64) << shift) | delta_shifted.astype(np.int64)
            one = np.int64(1)
            mask_val = np.int64(mask)
            max_delta = np.int64(131071)

        keys.sort()
        diff = np.empty(keys.size, dtype=np.bool_)
        diff[0] = True
        if keys.size > 1:
            diff[1:] = keys[1:] != keys[:-1]
        starts = np.flatnonzero(diff)
        uk = keys[starts]
        uc = np.empty(starts.size, dtype=np.int32)
        if starts.size > 1:
            uc[:-1] = starts[1:] - starts[:-1]
        uc[-1] = keys.size - starts[-1]

        # Sparse ±1 frame smoothing directly on sorted (track_id << shift) | delta_shifted keys.
        # Since delta_shifted < 131072, uk[i] + 1 never crosses into the next track_id.
        sm = uc.copy()
        if uk.size > 1:
            adj_idx = np.flatnonzero(
                (uk[1:] == uk[:-1] + one) & ((uk[:-1] & mask_val) < max_delta)
            )
            if adj_idx.size:
                sm[adj_idx + 1] += uc[adj_idx]
                sm[adj_idx] += uc[adj_idx + 1]

        u_tids = uk >> shift
        t_change = np.empty(uk.size, dtype=np.bool_)
        t_change[0] = True
        if uk.size > 1:
            t_change[1:] = u_tids[1:] != u_tids[:-1]

        grp_starts = np.flatnonzero(t_change)
        grp_ends = np.empty_like(grp_starts)
        grp_ends[:-1] = grp_starts[1:]
        grp_ends[-1] = uk.size

        grp_tids = u_tids[grp_starts]
        grp_totals = np.add.reduceat(uc, grp_starts)
        grp_max_sm = np.maximum.reduceat(sm, grp_starts)

        pool_k = min(len(grp_tids), max(raw_limit * 3, 64))
        if pool_k < len(grp_tids):
            cand_idx = np.argpartition(grp_max_sm, -pool_k)[-pool_k:]
        else:
            cand_idx = np.arange(len(grp_tids))

        results: list[tuple[int, int, int, int, int]] = []
        for gi in cand_idx.tolist():
            s0 = int(grp_starts[gi])
            s1 = int(grp_ends[gi])
            sub_sm = sm[s0:s1]
            sub_uc = uc[s0:s1]
            best_local = int(np.lexsort((sub_uc, sub_sm))[-1])
            results.append(
                (
                    int(sub_sm[best_local]),
                    int(sub_uc[best_local]),
                    int(grp_totals[gi]),
                    int((int(uk[s0 + best_local]) & mask) - 65536),
                    int(grp_tids[gi]),
                )
            )
        results.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return results[:raw_limit]

    def query_offsets(
        self, query_pairs: list[tuple[int, int]]
    ) -> dict[int, Counter[int]]:
        """Compatibility helper returning per-track delta-t histograms."""
        track_ids, delta_shifted = self._gather_hits(query_pairs)
        if track_ids.size == 0:
            return {}
        keys = (track_ids << 18) | delta_shifted
        uniq_keys, hit_counts = np.unique(keys, return_counts=True)
        offsets: dict[int, Counter[int]] = defaultdict(Counter)
        for k, cnt in zip(uniq_keys.tolist(), hit_counts.tolist()):
            offsets[k >> 18][(k & 0x3FFFF) - 65536] = cnt
        return offsets


def build_mmap_index_from_conn(
    conn: sqlite3.Connection, db_path: Path
) -> dict[str, Any]:
    """Stream sorted fingerprints from SQLite into compact CSR v2 .npy sidecars."""
    base = db_path.with_suffix("")
    stem = db_path.stem
    meta_p = Path(f"{base}.index.json")
    gen = time.time_ns()

    uniq_p = db_path.parent / f"{stem}.g{gen}.uniq_hashes.npy"
    off_p = db_path.parent / f"{stem}.g{gen}.offsets.npy"
    tt_p = db_path.parent / f"{stem}.g{gen}.track_t.npy"

    row = conn.execute("SELECT COUNT(*) AS cnt FROM fingerprints").fetchone()
    count = int(row["cnt"] if isinstance(row, sqlite3.Row) else row[0])

    row_sum = conn.execute(
        "SELECT COALESCE(SUM(fingerprint_count), 0) AS s FROM tracks WHERE status = 'indexed'"
    ).fetchone()
    indexed_sum = int(
        row_sum["s"] if isinstance(row_sum, sqlite3.Row) else row_sum[0]
    )

    tmp_uniq = Path(f"{uniq_p}.tmp.npy")
    tmp_off = Path(f"{off_p}.tmp.npy")
    tmp_tt = Path(f"{tt_p}.tmp.npy")

    uniq_count = 0
    if count == 0:
        np.save(str(tmp_uniq), np.empty((0,), dtype=np.uint32))
        np.save(str(tmp_off), np.zeros((1,), dtype=np.uint32))
        np.save(str(tmp_tt), np.empty((0,), dtype=np.uint32))
    else:
        mm_t = np.lib.format.open_memmap(
            str(tmp_tt), mode="w+", dtype=np.uint32, shape=(count,)
        )
        uniq_chunks: list[np.ndarray] = []
        off_chunks: list[np.ndarray] = []
        prev_hash: int | None = None

        cur = conn.execute("SELECT hash, track_t FROM fingerprints")
        pos = 0
        batch_size = 500_000
        try:
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                arr = np.asarray(rows, dtype=np.uint32)
                n = len(arr)
                h_col = arr[:, 0]
                mm_t[pos : pos + n] = arr[:, 1]

                change_pos: list[np.ndarray] = []
                if prev_hash is None or int(h_col[0]) != prev_hash:
                    change_pos.append(np.asarray([0], dtype=np.int64))
                if n > 1:
                    inner = np.flatnonzero(h_col[1:] != h_col[:-1]) + 1
                    if inner.size:
                        change_pos.append(inner)
                if change_pos:
                    idx_arr = (
                        change_pos[0]
                        if len(change_pos) == 1
                        else np.concatenate(change_pos)
                    )
                    uniq_chunks.append(h_col[idx_arr].astype(np.uint32))
                    off_chunks.append((idx_arr + pos).astype(np.uint32))

                prev_hash = int(h_col[-1])
                pos += n
            mm_t.flush()
        finally:
            _close_mmap_array(mm_t)
            del mm_t

        uniq_arr = np.concatenate(uniq_chunks) if uniq_chunks else np.empty((0,), dtype=np.uint32)
        off_arr = (
            np.concatenate([*off_chunks, np.asarray([pos], dtype=np.uint32)])
            if off_chunks
            else np.zeros((1,), dtype=np.uint32)
        )
        uniq_count = int(uniq_arr.size)
        np.save(str(tmp_uniq), uniq_arr)
        np.save(str(tmp_off), off_arr)

    tmp_uniq.replace(uniq_p)
    tmp_off.replace(off_p)
    tmp_tt.replace(tt_p)

    size_mb = round(
        (uniq_p.stat().st_size + off_p.stat().st_size + tt_p.stat().st_size)
        / (1024 * 1024),
        2,
    )
    meta = {
        "index_version": INDEX_VERSION,
        "total_fingerprints": indexed_sum if indexed_sum > 0 else count,
        "rows_written": count,
        "unique_hashes": uniq_count,
        "dsp_version": DSP_VERSION,
        "size_mb": size_mb,
        "files": {
            "uniq_hashes": uniq_p.name,
            "offsets": off_p.name,
            "track_t": tt_p.name,
        },
    }
    tmp_meta = Path(f"{meta_p}.tmp")
    tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    tmp_meta.replace(meta_p)

    # Best-effort cleanup of older index generations and legacy hashes.npy
    active_names = {uniq_p.name, off_p.name, tt_p.name}
    for old_p in db_path.parent.glob(f"{stem}.*.npy"):
        if old_p.name not in active_names:
            try:
                old_p.unlink(missing_ok=True)
            except OSError:
                pass
    return meta
