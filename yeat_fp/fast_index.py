"""Memory-mapped CSR v2 NumPy index and vectorized delta-t voting."""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
import struct
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .config import DSP_VERSION, LARGE_INDEX_MIN_UNIQUE_HASHES

INDEX_VERSION = 2
_NPY_HEADER_SIZE = 128


def _make_npy_u32_1d_header(length: int, header_size: int = _NPY_HEADER_SIZE) -> bytes:
    """Build a 64-byte-aligned NumPy v1.0 header for a 1D little-endian uint32 array."""
    if header_size % 64 != 0 or header_size < 64:
        raise ValueError("header_size must be a positive multiple of 64")
    header_len = header_size - 10
    dict_bytes = f"{{'descr': '<u4', 'fortran_order': False, 'shape': ({length},), }}".encode(
        "ascii"
    )
    pad_len = header_len - len(dict_bytes) - 1
    if pad_len < 0:
        raise ValueError(f"Array length {length} overflows {header_size}-byte .npy header")
    header = (
        b"\x93NUMPY\x01\x00"
        + struct.pack("<H", header_len)
        + dict_bytes
        + (b" " * pad_len)
        + b"\n"
    )
    assert len(header) == header_size
    return header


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
        self._ref_lock = threading.Lock()
        self._active_readers = 0
        self._retired = False
        self._closed = False

    def _close_handles(self) -> None:
        _close_mmap_array(self.uniq_hashes)
        _close_mmap_array(self.offsets)
        _close_mmap_array(self.track_t)
        self.uniq_hashes = np.empty((0,), dtype=np.uint32)
        self.offsets = np.zeros((1,), dtype=np.uint32)
        self.track_t = np.empty((0,), dtype=np.uint32)

    def try_acquire(self) -> bool:
        """Increment active reader count if this generation has not been retired/closed."""
        with self._ref_lock:
            if self._retired or self._closed:
                return False
            self._active_readers += 1
            return True

    def release(self) -> None:
        """Decrement active reader count and close mmap handles once retired and idle."""
        should_close = False
        with self._ref_lock:
            if self._active_readers > 0:
                self._active_readers -= 1
            if self._retired and self._active_readers == 0 and not self._closed:
                self._closed = True
                should_close = True
        if should_close:
            self._close_handles()

    def retire(self) -> None:
        """Mark this generation retired; close immediately if idle, else on last release."""
        should_close = False
        with self._ref_lock:
            self._retired = True
            if self._active_readers == 0 and not self._closed:
                self._closed = True
                should_close = True
        if should_close:
            self._close_handles()

    def close(self) -> None:
        """Release memory-mapped file handles safely once any active readers finish."""
        self.retire()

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
        self,
        query_pairs: list[tuple[int, int]] | np.ndarray,
        *,
        max_posting: int = 0,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Binary-search unique hashes and return (packed_track_t_uint32, delta_shifted_int32)."""
        if isinstance(query_pairs, np.ndarray):
            if query_pairs.size == 0 or len(self.uniq_hashes) == 0:
                return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)
            q_arr = query_pairs
        else:
            if not query_pairs or len(self.uniq_hashes) == 0:
                return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)
            q_arr = np.asarray(query_pairs, dtype=np.int64)

        q_h = q_arr[:, 0].astype(np.uint32, copy=False)
        q_t = q_arr[:, 1].astype(np.int32, copy=False)

        # Sort by hash so binary search and posting-list mmap reads stay monotonic.
        order = np.argsort(q_h)
        q_h = q_h[order]
        q_t = q_t[order]

        idx = np.searchsorted(self.uniq_hashes, q_h, side="left")
        valid = idx < len(self.uniq_hashes)
        if np.any(valid):
            valid[valid] &= self.uniq_hashes[idx[valid]] == q_h[valid]
        idx = idx[valid]
        if idx.size == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)
        qt_v = q_t[valid]

        idx_dtype = np.int32 if len(self.track_t) < 2_147_483_647 else np.int64
        l_bounds = self.offsets[idx].astype(idx_dtype)
        r_bounds = self.offsets[idx + 1].astype(idx_dtype)
        counts = r_bounds - l_bounds

        non_empty = counts > 0
        if max_posting > 0 and len(self.uniq_hashes) >= LARGE_INDEX_MIN_UNIQUE_HASHES:
            keep = non_empty & (counts <= max_posting)
            if int(np.count_nonzero(keep)) < min(64, int(np.count_nonzero(non_empty))):
                keep = non_empty
        else:
            keep = non_empty

        if not np.all(keep):
            l_bounds = l_bounds[keep]
            r_bounds = r_bounds[keep]
            counts = counts[keep]
            qt_v = qt_v[keep]
        if counts.size == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)

        total_hits = int(counts.sum(dtype=np.int64))
        if total_hits == 0:
            return np.empty((0,), dtype=np.uint32), np.empty((0,), dtype=np.int32)

        gather_dtype = idx_dtype if total_hits < 2_147_483_647 else np.int64
        if gather_dtype != idx_dtype:
            l_bounds = l_bounds.astype(gather_dtype, copy=False)
            r_bounds = r_bounds.astype(gather_dtype, copy=False)
            counts = counts.astype(gather_dtype, copy=False)

        # Pure-NumPy GIL-free gather via cumsum index generation.
        idx_out = np.ones(total_hits, dtype=gather_dtype)
        idx_out[0] = l_bounds[0]
        if l_bounds.size > 1:
            starts = np.cumsum(counts[:-1], dtype=gather_dtype)
            idx_out[starts] = l_bounds[1:] - r_bounds[:-1] + 1
        np.cumsum(idx_out, out=idx_out)
        out_tt = self.track_t[idx_out]

        matched_qt = np.repeat(qt_v, counts)
        db_t = (out_tt & np.uint32(0xFFFF)).astype(np.int32)
        delta_shifted = db_t - matched_qt + 65536
        if int(qt_v.min()) < 0 or int(qt_v.max()) > 65535:
            ok = (delta_shifted >= 0) & (delta_shifted < 131072)
            if not np.all(ok):
                out_tt = out_tt[ok]
                delta_shifted = delta_shifted[ok]
        return out_tt, delta_shifted

    def query_top_tracks(
        self,
        query_pairs: list[tuple[int, int]] | np.ndarray,
        raw_limit: int = 25,
        *,
        max_posting: int = 0,
    ) -> list[tuple[int, int, int, int, int]]:
        """Vectorized C/NumPy lookup + ±1 frame smoothed offset voting.

        Returns sorted list of (best_smoothed, best_exact, total_hits, best_dt, track_id).
        """
        out_tt, delta_shifted = self._gather_valid_deltas(
            query_pairs, max_posting=max_posting
        )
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

    def screen_top_tracks(
        self,
        query_pairs: list[tuple[int, int]] | np.ndarray,
        raw_limit: int = 6,
        *,
        max_posting: int = 0,
    ) -> list[tuple[int, int]]:
        """Fast screening returning top (best_smoothed, track_id) without per-track lexsort."""
        out_tt, delta_shifted = self._gather_valid_deltas(
            query_pairs, max_posting=max_posting
        )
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
        grp_tids = u_tids[grp_starts]
        grp_max_sm = np.maximum.reduceat(sm, grp_starts)

        k = min(len(grp_tids), max(1, raw_limit))
        if k < len(grp_tids):
            top_idx = np.argpartition(grp_max_sm, -k)[-k:]
        else:
            top_idx = np.arange(len(grp_tids))
        pairs = [(int(grp_max_sm[gi]), int(grp_tids[gi])) for gi in top_idx.tolist()]
        pairs.sort(key=lambda item: item[0], reverse=True)
        return pairs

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

    row_sum = conn.execute(
        "SELECT COALESCE(SUM(fingerprint_count), 0) AS s FROM tracks WHERE status = 'indexed'"
    ).fetchone()
    indexed_sum = int(
        row_sum["s"] if isinstance(row_sum, sqlite3.Row) else row_sum[0]
    )

    tmp_uniq = Path(f"{uniq_p}.tmp.npy")
    tmp_off = Path(f"{off_p}.tmp.npy")
    tmp_tt = Path(f"{tt_p}.tmp.npy")

    uniq_chunks: list[np.ndarray] = []
    off_chunks: list[np.ndarray] = []
    prev_hash: int | None = None
    pos = 0
    batch_size = 500_000

    # Single-pass streaming write with a reserved 128-byte .npy v1.0 header,
    # avoiding a redundant SELECT COUNT(*) full-table scan over fingerprints.
    cur = conn.cursor()
    cur.row_factory = None
    try:
        with tmp_tt.open("wb") as f_tt:
            f_tt.write(b"\x00" * _NPY_HEADER_SIZE)
            cur.execute("SELECT hash, track_t FROM fingerprints")
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                n = len(rows)
                arr = np.fromiter(
                    itertools.chain.from_iterable(rows),
                    dtype=np.uint32,
                    count=n * 2,
                ).reshape(n, 2)
                h_col = arr[:, 0]
                f_tt.write(arr[:, 1].astype("<u4", copy=False).tobytes())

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
            f_tt.seek(0)
            f_tt.write(_make_npy_u32_1d_header(pos, _NPY_HEADER_SIZE))
            f_tt.flush()
    finally:
        cur.close()

    count = pos
    if count == 0:
        uniq_arr = np.empty((0,), dtype=np.uint32)
        off_arr = np.zeros((1,), dtype=np.uint32)
    else:
        uniq_arr = (
            np.concatenate(uniq_chunks)
            if uniq_chunks
            else np.empty((0,), dtype=np.uint32)
        )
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
    for attempt in range(6):
        try:
            tmp_meta.replace(meta_p)
            break
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.015 * (attempt + 1))

    # Best-effort cleanup of older index generations and legacy hashes.npy
    active_names = {uniq_p.name, off_p.name, tt_p.name}
    # Match only this database's files: "fingerprints.*" would also hit fingerprints.backup's.
    own_file = re.compile(
        rf"{re.escape(stem)}\.(g\d+\.)?(hashes|uniq_hashes|offsets|track_t)\.npy"
    )
    for old_p in db_path.parent.glob("*.npy"):
        if own_file.fullmatch(old_p.name) and old_p.name not in active_names:
            try:
                old_p.unlink(missing_ok=True)
            except OSError:
                pass
    return meta
