"""SQLite storage (WITHOUT ROWID B-tree) and fast offset-histogram matching."""

from __future__ import annotations

import gc
import json
import lzma
import math
import re
import shutil
import sqlite3
import tempfile
import threading
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .config import (
    DEFAULT_SHEET_GID,
    DEFAULT_SHEET_ID,
    DSP_VERSION,
    HOP_LENGTH,
    SAMPLE_RATE,
    SQLITE_MMAP_BYTES,
)
from .fast_index import (
    FastMmapIndex,
    build_mmap_index_from_conn,
    csr_paths_for,
    index_paths_for,
)
from .sheet import (
    TrackEntry,
    _clean_plain_text,
    _extract_version_num,
    is_released_file_export,
    match_export_to_released,
    released_song_key,
)


def build_sheet_row_url(
    sheet_id: str,
    sheet_gid: str,
    sheet_row: int,
    sheet_tab: str = "Unreleased",
) -> str:
    """Build a direct Google Sheets link jumping to the track's Name cell."""
    if sheet_row <= 0:
        return ""
    col = "C" if sheet_tab.lower() == "released" else "B"
    return (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/edit?gid={sheet_gid}#gid={sheet_gid}&range={col}{sheet_row}"
    )


_NORM_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_NORM_CREDIT_RE = re.compile(r"\((?:prod\.?|feat\.?|ft\.?|with\b)[^)]*\)", re.I)
_KEEP_UNRELEASED_TYPES = frozenset({"og", "demo", "remix", "ref track"})


def _norm_clean_title(text: str) -> str:
    s = unicodedata.normalize("NFKD", text)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = _NORM_BRACKET_RE.sub("", s)
    s = _NORM_CREDIT_RE.sub("", s)
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"['\"]", "", s)
    return re.sub(r"[^a-zA-Z0-9]+", " ", s).strip().lower()


def _norm_name_tokens(full_name_cell: str) -> set[str]:
    """Extract normalized primary title and alt-title variants from a Name cell."""
    tokens: set[str] = set()
    lines = [line.strip() for line in full_name_cell.splitlines() if line.strip()]
    if not lines:
        return tokens
    first = _norm_clean_title(lines[0])
    if first:
        tokens.add(first)
    for line in lines[1:]:
        if line.startswith("(") and line.endswith(")") and not _NORM_CREDIT_RE.match(line):
            for part in line[1:-1].split(","):
                t = _norm_clean_title(part)
                if t:
                    tokens.add(t)
    return tokens


def _shares_song_identity(meta_a: sqlite3.Row, meta_b: sqlite3.Row) -> bool:
    """Return True if two tracks share normalized song/alt-title tokens."""
    toks_a = _norm_name_tokens(meta_a["full_name_cell"] or meta_a["name"])
    toks_b = _norm_name_tokens(meta_b["full_name_cell"] or meta_b["name"])
    return bool(toks_a & toks_b)


def _is_same_released_version(meta_a: sqlite3.Row, meta_b: sqlite3.Row) -> bool:
    """Return True only when two Released rows represent the same song and version."""
    va = _extract_version_num(meta_a["name"] or "")
    vb = _extract_version_num(meta_b["name"] or "")
    if va is not None and vb is not None and va != vb:
        return False
    na = _clean_plain_text(meta_a["name"] or "")
    nb = _clean_plain_text(meta_b["name"] or "")
    if na and na == nb:
        return True
    return _shares_song_identity(meta_a, meta_b)


def _is_cross_tab_duplicate(
    kept_meta: sqlite3.Row,
    cand_meta: sqlite3.Row,
    kept_hits: int,
    cand_hits: int,
    noise_floor: float,
) -> bool:
    """Return True if a Unreleased/Released pair represents the same release."""
    kept_tab = (kept_meta["sheet_tab"] or "Unreleased").strip()
    cand_tab = (cand_meta["sheet_tab"] or "Unreleased").strip()
    if kept_tab == cand_tab or cand_hits <= noise_floor:
        return False

    unrel_meta = cand_meta if cand_tab == "Unreleased" else kept_meta
    rel_meta = kept_meta if cand_tab == "Unreleased" else cand_meta
    utype = (unrel_meta["track_type"] or "").strip().lower()
    if utype in _KEEP_UNRELEASED_TYPES:
        return False

    if _shares_song_identity(rel_meta, unrel_meta):
        # Require acoustic agreement so different-era songs with identical titles never merge.
        return cand_hits >= max(12, int(0.35 * max(1, kept_hits)))
    if utype == "og file" and cand_hits >= 0.55 * max(1, kept_hits):
        return True
    return False


@dataclass(slots=True)
class MatchResult:
    """Single ranked song match returned by FingerprintDB.identify."""

    track_id: int
    source_key: str
    sheet_row: int
    name: str
    era: str
    available_length: str
    quality: str
    track_type: str
    track_length: str
    leak_date: str
    og_file_leak_date: str
    notes: str
    primary_url: str
    sheet_url: str
    aligned_hits: int
    exact_hits: int
    total_hits: int
    match_time_sec: float
    accuracy_pct: float
    confidence: str
    is_confident: bool
    group_key: str = ""
    link_index: int = 1
    link_count: int = 1
    matched_links: int = 1
    all_urls: list[str] = field(default_factory=list)
    sheet_tab: str = "Unreleased"
    raw_offset_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize match details to a plain dictionary."""
        return {
            "track_id": self.track_id,
            "source_key": self.source_key,
            "group_key": self.group_key,
            "link_index": self.link_index,
            "link_count": self.link_count,
            "matched_links": self.matched_links,
            "sheet_tab": self.sheet_tab,
            "sheet_row": self.sheet_row,
            "name": self.name,
            "era": self.era,
            "available_length": self.available_length,
            "quality": self.quality,
            "track_type": self.track_type,
            "track_length": self.track_length,
            "leak_date": self.leak_date,
            "og_file_leak_date": self.og_file_leak_date,
            "notes": self.notes,
            "primary_url": self.primary_url,
            "all_urls": self.all_urls,
            "sheet_url": self.sheet_url,
            "aligned_hits": self.aligned_hits,
            "exact_hits": self.exact_hits,
            "total_hits": self.total_hits,
            "match_time_sec": round(self.match_time_sec, 2),
            "accuracy_pct": round(self.accuracy_pct, 1),
            "confidence": self.confidence,
            "is_confident": self.is_confident,
        }


class FingerprintDB:
    """SQLite fingerprint database supporting incremental sync and fast lookup."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.db_path), timeout=30.0, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        self._fast_index: FastMmapIndex | None = None
        self._fast_index_checked: bool = False
        self._fast_index_sig: tuple[int, int] | None = None
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA cache_size=-64000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.execute("PRAGMA foreign_keys=ON")
        try:
            self.conn.execute(f"PRAGMA mmap_size={SQLITE_MMAP_BYTES}")
        except sqlite3.Error:
            pass

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_key TEXT UNIQUE NOT NULL,
                sheet_row INTEGER,
                era TEXT,
                name TEXT NOT NULL,
                full_name_cell TEXT,
                notes TEXT,
                track_length TEXT,
                file_date TEXT,
                first_preview TEXT,
                leak_date TEXT,
                og_file_leak_date TEXT,
                track_type TEXT,
                available_length TEXT,
                quality TEXT,
                primary_url TEXT,
                all_urls_json TEXT,
                group_key TEXT,
                link_index INTEGER DEFAULT 1,
                link_count INTEGER DEFAULT 1,
                sheet_tab TEXT DEFAULT 'Unreleased',
                sheet_gid TEXT,
                download_source TEXT,
                duration_sec REAL,
                fingerprint_count INTEGER DEFAULT 0,
                status TEXT NOT NULL,
                error_message TEXT,
                indexed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS fingerprints (
                hash INTEGER NOT NULL,
                track_t INTEGER NOT NULL,
                PRIMARY KEY (hash, track_t)
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        # Non-destructive migration for pre-grouping / single-tab databases
        existing_cols = {
            r["name"]
            for r in self.conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        if "group_key" not in existing_cols:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN group_key TEXT")
        if "link_index" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN link_index INTEGER DEFAULT 1"
            )
        if "link_count" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN link_count INTEGER DEFAULT 1"
            )
        if "sheet_tab" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN sheet_tab TEXT DEFAULT 'Unreleased'"
            )
        if "sheet_gid" not in existing_cols:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN sheet_gid TEXT")
        self.conn.execute(
            "UPDATE tracks SET group_key = source_key "
            "WHERE group_key IS NULL OR group_key = ''"
        )
        self.conn.execute(
            "UPDATE tracks SET sheet_tab = 'Unreleased' "
            "WHERE sheet_tab IS NULL OR sheet_tab = ''"
        )
        self.conn.execute(
            "UPDATE tracks SET sheet_gid = ? "
            "WHERE sheet_gid IS NULL OR sheet_gid = ''",
            (DEFAULT_SHEET_GID,),
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_group_key ON tracks(group_key)"
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
            ("dsp_version", str(DSP_VERSION)),
        )
        self.conn.commit()

    def _release_fast_index(self) -> None:
        if self._fast_index is not None:
            self._fast_index.close()
        self._fast_index = None
        self._fast_index_checked = False
        self._fast_index_sig = None
        gc.collect()

    def _get_fast_index(self) -> FastMmapIndex | None:
        with self._lock:
            meta_p = csr_paths_for(self.db_path)[3]
            sig: tuple[int, int] | None = None
            if meta_p.is_file():
                try:
                    st = meta_p.stat()
                    sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    sig = None
            if self._fast_index_checked and sig == self._fast_index_sig:
                return self._fast_index

            self._release_fast_index()
            row = self.conn.execute(
                "SELECT COALESCE(SUM(fingerprint_count), 0) AS total_fp FROM tracks WHERE status = 'indexed'"
            ).fetchone()
            expected = int(row["total_fp"]) if row else 0
            self._fast_index = FastMmapIndex.load_if_fresh(self.db_path, expected)
            self._fast_index_sig = sig
            self._fast_index_checked = True
            return self._fast_index

    def build_fast_index(self) -> dict[str, Any]:
        """Build or rebuild the CSR v2 memory-mapped NumPy sidecar index."""
        with self._lock:
            self._release_fast_index()
            self.conn.commit()
            meta = build_mmap_index_from_conn(self.conn, self.db_path)
            self._get_fast_index()
            return meta

    def close(self) -> None:
        with self._lock:
            self._release_fast_index()
            self.conn.close()

    def __enter__(self) -> FingerprintDB:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def get_existing_statuses(self) -> dict[str, str]:
        """Return mapping of source_key -> status for all rows in tracks."""
        with self._lock:
            rows = self.conn.execute("SELECT source_key, status FROM tracks").fetchall()
        return {r["source_key"]: r["status"] for r in rows}

    def get_indexed_sheet_rows(self, sheet_tab: str) -> set[int]:
        """Return sheet_row numbers already indexed for a given sheet tab."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT sheet_row FROM tracks WHERE status = 'indexed' AND sheet_tab = ? AND sheet_row > 0",
                (sheet_tab,),
            ).fetchall()
        return {int(r["sheet_row"]) for r in rows}

    def get_indexed_released_sources(self) -> dict[int, str]:
        """Return best download_source per indexed Released sheet_row."""
        src_rank = {
            "local_rip": 6,
            "pillows_download": 5,
            "pillows_get": 4,
            "imgur_gg": 3,
            "ytdlp_yt_fallback": 2,
            "ytdlp": 1,
        }
        with self._lock:
            rows = self.conn.execute(
                "SELECT sheet_row, download_source FROM tracks "
                "WHERE status = 'indexed' AND sheet_tab = 'Released' AND sheet_row > 0"
            ).fetchall()
        out: dict[int, str] = {}
        for r in rows:
            srow = int(r["sheet_row"])
            src = r["download_source"] or ""
            prev = out.get(srow)
            if prev is None or src_rank.get(src, 0) > src_rank.get(prev, 0):
                out[srow] = src
        return out

    def set_sync_meta(self, key: str, value: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                (key, value),
            )

    def upsert_indexed_track(
        self,
        entry: TrackEntry,
        download_source: str,
        duration_sec: float,
        landmarks: list[tuple[int, int]],
    ) -> int:
        """Atomically save track metadata and its deduplicated landmark rows."""
        now = datetime.now(timezone.utc).isoformat()
        all_urls_json = json.dumps(entry.all_urls, ensure_ascii=False)
        group_key = entry.group_key or entry.source_key
        sheet_tab = entry.sheet_tab or "Unreleased"
        sheet_gid = entry.sheet_gid or DEFAULT_SHEET_GID
        self._release_fast_index()
        with self._lock, self.conn:
            existing = self.conn.execute(
                "SELECT id FROM tracks WHERE source_key = ?", (entry.source_key,)
            ).fetchone()

            if existing is None:
                cur = self.conn.execute(
                    """
                    INSERT INTO tracks (
                        source_key, sheet_row, era, name, full_name_cell, notes,
                        track_length, file_date, first_preview, leak_date,
                        og_file_leak_date, track_type, available_length, quality,
                        primary_url, all_urls_json, group_key, link_index, link_count,
                        sheet_tab, sheet_gid, download_source, duration_sec,
                        fingerprint_count, status, error_message, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'indexed', NULL, ?)
                    """,
                    (
                        entry.source_key,
                        entry.sheet_row,
                        entry.era,
                        entry.name,
                        entry.full_name_cell,
                        entry.notes,
                        entry.track_length,
                        entry.file_date,
                        entry.first_preview,
                        entry.leak_date,
                        entry.og_file_leak_date,
                        entry.track_type,
                        entry.available_length,
                        entry.quality,
                        entry.primary_url,
                        all_urls_json,
                        group_key,
                        entry.link_index,
                        entry.link_count,
                        sheet_tab,
                        sheet_gid,
                        download_source,
                        duration_sec,
                        0,
                        now,
                    ),
                )
                track_id = int(cur.lastrowid)
            else:
                track_id = int(existing["id"])
                # Remove old fingerprints for this track before re-inserting.
                lo = track_id << 16
                hi = ((track_id + 1) << 16) - 1
                self.conn.execute(
                    "DELETE FROM fingerprints WHERE track_t BETWEEN ? AND ?",
                    (lo, hi),
                )
                self.conn.execute(
                    """
                    UPDATE tracks SET
                        sheet_row = ?, era = ?, name = ?, full_name_cell = ?, notes = ?,
                        track_length = ?, file_date = ?, first_preview = ?, leak_date = ?,
                        og_file_leak_date = ?, track_type = ?, available_length = ?, quality = ?,
                        primary_url = ?, all_urls_json = ?, group_key = ?, link_index = ?,
                        link_count = ?, sheet_tab = ?, sheet_gid = ?, download_source = ?,
                        duration_sec = ?, status = 'indexed', error_message = NULL, indexed_at = ?
                    WHERE id = ?
                    """,
                    (
                        entry.sheet_row,
                        entry.era,
                        entry.name,
                        entry.full_name_cell,
                        entry.notes,
                        entry.track_length,
                        entry.file_date,
                        entry.first_preview,
                        entry.leak_date,
                        entry.og_file_leak_date,
                        entry.track_type,
                        entry.available_length,
                        entry.quality,
                        entry.primary_url,
                        all_urls_json,
                        group_key,
                        entry.link_index,
                        entry.link_count,
                        sheet_tab,
                        sheet_gid,
                        download_source,
                        duration_sec,
                        now,
                        track_id,
                    ),
                )

            packed_rows = list(
                {
                    (h, (track_id << 16) | (t & 0xFFFF))
                    for h, t in landmarks
                }
            )
            if packed_rows:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO fingerprints (hash, track_t) VALUES (?, ?)",
                    packed_rows,
                )
            self.conn.execute(
                "UPDATE tracks SET fingerprint_count = ? WHERE id = ?",
                (len(packed_rows), track_id),
            )
        return len(packed_rows)

    def upsert_track_metadata_only(self, entry: TrackEntry) -> None:
        """Refresh sheet metadata on an already-indexed track without touching hashes."""
        all_urls_json = json.dumps(entry.all_urls, ensure_ascii=False)
        group_key = entry.group_key or entry.source_key
        sheet_tab = entry.sheet_tab or "Unreleased"
        sheet_gid = entry.sheet_gid or DEFAULT_SHEET_GID
        with self._lock, self.conn:
            self.conn.execute(
                """
                UPDATE tracks SET
                    sheet_row = ?, era = ?, name = ?, full_name_cell = ?, notes = ?,
                    track_length = ?, file_date = ?, first_preview = ?, leak_date = ?,
                    og_file_leak_date = ?, track_type = ?, available_length = ?, quality = ?,
                    primary_url = ?, all_urls_json = ?, group_key = ?, link_index = ?,
                    link_count = ?, sheet_tab = ?, sheet_gid = ?
                WHERE source_key = ?
                """,
                (
                    entry.sheet_row,
                    entry.era,
                    entry.name,
                    entry.full_name_cell,
                    entry.notes,
                    entry.track_length,
                    entry.file_date,
                    entry.first_preview,
                    entry.leak_date,
                    entry.og_file_leak_date,
                    entry.track_type,
                    entry.available_length,
                    entry.quality,
                    entry.primary_url,
                    all_urls_json,
                    group_key,
                    entry.link_index,
                    entry.link_count,
                    sheet_tab,
                    sheet_gid,
                    entry.source_key,
                ),
            )

    def mark_track_failed(self, entry: TrackEntry, error_message: str) -> None:
        """Record a failed track download/decode so sync can skip or retry it later."""
        now = datetime.now(timezone.utc).isoformat()
        all_urls_json = json.dumps(entry.all_urls, ensure_ascii=False)
        group_key = entry.group_key or entry.source_key
        sheet_tab = entry.sheet_tab or "Unreleased"
        sheet_gid = entry.sheet_gid or DEFAULT_SHEET_GID
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO tracks (
                    source_key, sheet_row, era, name, full_name_cell, notes,
                    track_length, file_date, first_preview, leak_date,
                    og_file_leak_date, track_type, available_length, quality,
                    primary_url, all_urls_json, group_key, link_index, link_count,
                    sheet_tab, sheet_gid, status, error_message, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'failed', ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    sheet_row = excluded.sheet_row,
                    era = excluded.era,
                    name = excluded.name,
                    full_name_cell = excluded.full_name_cell,
                    notes = excluded.notes,
                    primary_url = excluded.primary_url,
                    all_urls_json = excluded.all_urls_json,
                    group_key = excluded.group_key,
                    link_index = excluded.link_index,
                    link_count = excluded.link_count,
                    sheet_tab = excluded.sheet_tab,
                    sheet_gid = excluded.sheet_gid,
                    status = CASE WHEN tracks.status = 'indexed' THEN 'indexed' ELSE 'failed' END,
                    error_message = CASE WHEN tracks.status = 'indexed' THEN tracks.error_message ELSE excluded.error_message END,
                    indexed_at = excluded.indexed_at
                """,
                (
                    entry.source_key,
                    entry.sheet_row,
                    entry.era,
                    entry.name,
                    entry.full_name_cell,
                    entry.notes,
                    entry.track_length,
                    entry.file_date,
                    entry.first_preview,
                    entry.leak_date,
                    entry.og_file_leak_date,
                    entry.track_type,
                    entry.available_length,
                    entry.quality,
                    entry.primary_url,
                    all_urls_json,
                    group_key,
                    entry.link_index,
                    entry.link_count,
                    sheet_tab,
                    sheet_gid,
                    error_message[:500],
                    now,
                ),
            )

    def identify(
        self, query_landmarks: list[tuple[int, int]], top_k: int = 5
    ) -> list[MatchResult]:
        """Match query landmarks against the DB using ±1 frame smoothed delta-t voting."""
        if not query_landmarks:
            return []

        seen_pairs: set[tuple[int, int]] = set()
        for h, qt in query_landmarks:
            pair = (h, qt)
            if pair not in seen_pairs:
                seen_pairs.add(pair)

        raw_limit = max(top_k * 5, 25)
        fast_idx = self._get_fast_index()
        if fast_idx is not None:
            raw_top = fast_idx.query_top_tracks(list(seen_pairs), raw_limit=raw_limit)
        else:
            hash_to_qtimes: dict[int, list[int]] = defaultdict(list)
            for h, qt in seen_pairs:
                hash_to_qtimes[h].append(qt)

            unique_hashes = list(hash_to_qtimes.keys())
            offsets: dict[int, Counter[int]] = defaultdict(Counter)
            batch_size = 900

            with self._lock:
                for start in range(0, len(unique_hashes), batch_size):
                    chunk = unique_hashes[start : start + batch_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self.conn.execute(
                        f"SELECT hash, track_t FROM fingerprints WHERE hash IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        h = row[0]
                        track_t = row[1]
                        track_id = track_t >> 16
                        db_t = track_t & 0xFFFF
                        track_offsets = offsets[track_id]
                        for qt in hash_to_qtimes[h]:
                            track_offsets[db_t - qt] += 1

            if not offsets:
                return []

            scored: list[tuple[int, int, int, int, int]] = []
            for track_id, counter in offsets.items():
                best_dt = 0
                best_smoothed = 0
                best_exact = 0
                for dt, exact in counter.items():
                    smoothed = exact + counter.get(dt - 1, 0) + counter.get(dt + 1, 0)
                    if smoothed > best_smoothed or (
                        smoothed == best_smoothed and exact > best_exact
                    ):
                        best_smoothed = smoothed
                        best_exact = exact
                        best_dt = dt
                total_hits = sum(counter.values())
                scored.append((best_smoothed, best_exact, total_hits, best_dt, track_id))

            scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            raw_top = scored[: min(len(scored), raw_limit)]

        if not raw_top:
            return []

        track_ids = [item[4] for item in raw_top]
        placeholders = ",".join("?" for _ in track_ids)
        with self._lock:
            meta_rows = self.conn.execute(
                f"SELECT * FROM tracks WHERE id IN ({placeholders})", track_ids
            ).fetchall()
            sync_rows = self.conn.execute(
                "SELECT key, value FROM sync_meta WHERE key IN ('sheet_id', 'sheet_gid')"
            ).fetchall()
        meta_by_id = {int(r["id"]): r for r in meta_rows}
        sync_info = {r["key"]: r["value"] for r in sync_rows}
        sheet_id = sync_info.get("sheet_id") or DEFAULT_SHEET_ID
        sheet_gid = sync_info.get("sheet_gid") or DEFAULT_SHEET_GID

        q = max(1, len(seen_pairs))
        noise_floor = max(4.0, 0.0022 * q)

        # Group multiple snippet/audio links of the same sheet row into one song entry
        pre_limit = max(top_k * 3, 15)
        pre_grouped: list[tuple[int, int, int, int, int, sqlite3.Row, str]] = []
        group_matched_counts: dict[str, int] = {}
        for aligned_hits, exact_hits, total_hits, best_dt, track_id in raw_top:
            meta = meta_by_id.get(track_id)
            if meta is None:
                continue
            gkey = meta["group_key"] or meta["source_key"]
            if gkey not in group_matched_counts:
                group_matched_counts[gkey] = 1
                if len(pre_grouped) < pre_limit:
                    pre_grouped.append(
                        (aligned_hits, exact_hits, total_hits, best_dt, track_id, meta, gkey)
                    )
            elif aligned_hits > noise_floor:
                group_matched_counts[gkey] += 1

        def _calc_accuracy_pct(aligned_hits: int, exact_hits: int) -> float:
            effective_hits = max(0.0, aligned_hits - noise_floor)
            effective_ratio = min(1.0, effective_hits / float(q))
            if effective_hits <= 0.0:
                pct = min(4.0, (aligned_hits / noise_floor) * 2.5)
            elif exact_hits / float(q) >= 0.90:
                pct = 100.0
            else:
                density = 1.0 - math.exp(-effective_ratio / 0.05)
                volume = 1.0 - math.exp(-effective_hits / 15.0)
                pct = min(99.9, max(0.5, 100.0 * density * volume))
            return round(pct, 1)

        # Collapse cross-tab duplicates (Released <-> Unreleased non-OG/Demo/Remix)
        grouped_reps: list[tuple[int, int, int, int, int, sqlite3.Row, str, list[str]]] = []
        for aligned_hits, exact_hits, total_hits, best_dt, track_id, meta, gkey in pre_grouped:
            try:
                cand_urls = json.loads(meta["all_urls_json"] or "[]")
            except json.JSONDecodeError:
                cand_urls = []
            if not isinstance(cand_urls, list):
                cand_urls = []

            merged_idx: int | None = None
            for i, kept in enumerate(grouped_reps):
                if _is_cross_tab_duplicate(kept[5], meta, kept[0], aligned_hits, noise_floor):
                    merged_idx = i
                    break

            if merged_idx is not None:
                k_aligned, k_exact, k_total, k_dt, k_tid, k_meta, k_gkey, k_urls = grouped_reps[merged_idx]
                merged_urls = list(dict.fromkeys([*k_urls, *cand_urls]))
                kept_tab = (k_meta["sheet_tab"] or "Unreleased").strip()
                cand_tab = (meta["sheet_tab"] or "Unreleased").strip()
                if (
                    kept_tab == "Unreleased"
                    and cand_tab == "Released"
                    and (
                        aligned_hits >= max(15, int(0.50 * max(1, k_aligned)))
                        or _calc_accuracy_pct(aligned_hits, exact_hits) >= 60.0
                    )
                ):
                    grouped_reps[merged_idx] = (
                        k_aligned,
                        k_exact,
                        k_total,
                        best_dt,
                        track_id,
                        meta,
                        gkey,
                        merged_urls,
                    )
                else:
                    grouped_reps[merged_idx] = (
                        k_aligned,
                        k_exact,
                        k_total,
                        k_dt,
                        k_tid,
                        k_meta,
                        k_gkey,
                        merged_urls,
                    )
                continue

            grouped_reps.append(
                (aligned_hits, exact_hits, total_hits, best_dt, track_id, meta, gkey, cand_urls)
            )

        # Prefer Released over a sibling Unreleased OG/Demo/Remix/Ref Track when
        # the Released track is also a strong match (>=75% confidence or >=70% of top1 hits).
        if len(grouped_reps) >= 2:
            top_meta = grouped_reps[0][5]
            top_tab = (top_meta["sheet_tab"] or "Unreleased").strip()
            top_type = (top_meta["track_type"] or "").strip().lower()
            if top_tab == "Unreleased" and top_type in _KEEP_UNRELEASED_TYPES:
                top_hits = grouped_reps[0][0]
                for j in range(1, len(grouped_reps)):
                    c_hits = grouped_reps[j][0]
                    c_exact = grouped_reps[j][1]
                    c_meta = grouped_reps[j][5]
                    if (
                        (c_meta["sheet_tab"] or "Unreleased").strip() == "Released"
                        and _shares_song_identity(top_meta, c_meta)
                        and c_hits > noise_floor * 2.5
                        and (
                            _calc_accuracy_pct(c_hits, c_exact) >= 75.0
                            or c_hits >= max(15, int(0.70 * top_hits))
                        )
                    ):
                        grouped_reps.insert(0, grouped_reps.pop(j))
                        break

        grouped_reps = grouped_reps[:top_k]
        if not grouped_reps:
            return []

        top1_hits = grouped_reps[0][0]
        top1_meta = grouped_reps[0][5]
        top2_hits = 0
        for cand in grouped_reps[1:]:
            if not _shares_song_identity(top1_meta, cand[5]):
                top2_hits = cand[0]
                break
        ratio = top1_hits / max(top2_hits, 1)

        results: list[MatchResult] = []
        for idx, (
            aligned_hits,
            exact_hits,
            total_hits,
            best_dt,
            track_id,
            meta,
            gkey,
            parsed_urls,
        ) in enumerate(grouped_reps):
            accuracy_pct = _calc_accuracy_pct(aligned_hits, exact_hits)
            effective_hits = max(0.0, aligned_hits - noise_floor)
            if idx == 0 and effective_hits >= 15.0 and ratio >= 3.0:
                sep_boost = (1.0 - math.exp(-effective_hits / 30.0)) * (
                    1.0 - math.exp(-(ratio - 1.5) / 4.0)
                )
                accuracy_pct = round(
                    max(
                        accuracy_pct,
                        min(
                            98.5,
                            accuracy_pct + (98.5 - accuracy_pct) * 0.65 * sep_boost,
                        ),
                    ),
                    1,
                )

            if idx == 0:
                is_confident = (accuracy_pct >= 35.0) or (
                    effective_hits >= 10.0 and ratio >= 1.8 and aligned_hits >= 10
                )
            else:
                is_confident = accuracy_pct >= 35.0

            if accuracy_pct >= 75.0:
                confidence = "high"
            elif is_confident:
                confidence = "medium"
            else:
                confidence = "low"

            sheet_row = int(meta["sheet_row"] or 0)
            row_tab = (meta["sheet_tab"] if "sheet_tab" in meta.keys() else None) or "Unreleased"
            row_gid = (meta["sheet_gid"] if "sheet_gid" in meta.keys() else None) or sheet_gid
            sheet_url = build_sheet_row_url(
                sheet_id, row_gid, sheet_row, sheet_tab=row_tab
            )
            raw_offset_sec = float(best_dt) * HOP_LENGTH / SAMPLE_RATE
            match_time_sec = max(0.0, raw_offset_sec)
            link_index = int(meta["link_index"] or 1)
            link_count = int(meta["link_count"] or 1)
            matched_links = min(link_count, group_matched_counts.get(gkey, 1))

            results.append(
                MatchResult(
                    track_id=track_id,
                    source_key=meta["source_key"],
                    sheet_row=sheet_row,
                    name=meta["name"],
                    era=meta["era"] or "",
                    available_length=meta["available_length"] or "",
                    quality=meta["quality"] or "",
                    track_type=meta["track_type"] or "",
                    track_length=meta["track_length"] or "",
                    leak_date=meta["leak_date"] or "",
                    og_file_leak_date=meta["og_file_leak_date"] or "",
                    notes=meta["notes"] or "",
                    primary_url=meta["primary_url"] or "",
                    sheet_url=sheet_url,
                    aligned_hits=aligned_hits,
                    exact_hits=exact_hits,
                    total_hits=total_hits,
                    match_time_sec=match_time_sec,
                    accuracy_pct=accuracy_pct,
                    confidence=confidence,
                    is_confident=is_confident,
                    group_key=gkey,
                    link_index=link_index,
                    link_count=link_count,
                    matched_links=matched_links,
                    all_urls=parsed_urls if isinstance(parsed_urls, list) else [],
                    sheet_tab=row_tab,
                    raw_offset_sec=raw_offset_sec,
                )
            )
        return results

    def list_failed_tracks(self, limit: int = 25) -> list[dict[str, str]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT source_key, name, primary_url, error_message FROM tracks "
                "WHERE status = 'failed' ORDER BY sheet_row LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_track(self, track_id: int) -> None:
        """Delete a track and all of its packed fingerprints atomically."""
        lo = track_id << 16
        hi = ((track_id + 1) << 16) - 1
        with self._lock, self.conn:
            self._release_fast_index()
            self.conn.execute(
                "DELETE FROM fingerprints WHERE track_t BETWEEN ? AND ?",
                (lo, hi),
            )
            self.conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))

    def delete_fingerprints_bulk(self, track_ids: set[int]) -> None:
        """Delete fingerprints for many track IDs in one table scan, keeping tracks rows."""
        if not track_ids:
            return
        with self._lock, self.conn:
            self._release_fast_index()
            self.conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _del_fp_ids (id INTEGER PRIMARY KEY)"
            )
            self.conn.execute("DELETE FROM _del_fp_ids")
            self.conn.executemany(
                "INSERT OR IGNORE INTO _del_fp_ids (id) VALUES (?)",
                [(int(tid),) for tid in track_ids],
            )
            self.conn.execute(
                "DELETE FROM fingerprints WHERE (track_t >> 16) IN (SELECT id FROM _del_fp_ids)"
            )
            self.conn.execute("DROP TABLE IF EXISTS _del_fp_ids")

    def delete_tracks_bulk(self, track_ids: set[int]) -> None:
        """Delete multiple tracks and their fingerprints in a single table scan."""
        if not track_ids:
            return
        with self._lock, self.conn:
            self._release_fast_index()
            self.conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _del_track_ids (id INTEGER PRIMARY KEY)"
            )
            self.conn.execute("DELETE FROM _del_track_ids")
            self.conn.executemany(
                "INSERT OR IGNORE INTO _del_track_ids (id) VALUES (?)",
                [(int(tid),) for tid in track_ids],
            )
            self.conn.execute(
                "DELETE FROM fingerprints WHERE (track_t >> 16) IN (SELECT id FROM _del_track_ids)"
            )
            self.conn.execute(
                "DELETE FROM tracks WHERE id IN (SELECT id FROM _del_track_ids)"
            )
            self.conn.execute("DROP TABLE IF EXISTS _del_track_ids")

    def dedupe_released_rows(self) -> int:
        """Keep only the single best indexed track per Released song (identity-safe)."""
        src_rank = {
            "local_rip": 6,
            "pillows_download": 5,
            "pillows_get": 4,
            "imgur_gg": 3,
            "ytdlp_yt_fallback": 2,
            "ytdlp": 1,
        }
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, sheet_row, era, name, full_name_cell, track_type, group_key, "
                "download_source, duration_sec, fingerprint_count, all_urls_json "
                "FROM tracks WHERE status = 'indexed' AND sheet_tab = 'Released'"
            ).fetchall()
            if len(rows) < 2:
                return 0

            # Group candidates that share a sheet_row OR share a stable Released group_key,
            # then sub-cluster by actual song+version identity so unrelated songs (or [V1] vs [V2])
            # colliding on a drifted sheet_row are never deleted.
            buckets: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for r in rows:
                srow = int(r["sheet_row"] or 0)
                gk = (r["group_key"] or "").strip()
                if gk.startswith("song:released:") and not gk.startswith("song:released:row:"):
                    buckets[f"gk:{gk}"].append(r)
                elif srow > 0:
                    buckets[f"row:{srow}"].append(r)

            # Also check any rows that share a sheet_row across different group_keys
            by_srow: dict[int, list[sqlite3.Row]] = defaultdict(list)
            for r in rows:
                srow = int(r["sheet_row"] or 0)
                if srow > 0:
                    by_srow[srow].append(r)
            for srow, grp in by_srow.items():
                if len(grp) > 1:
                    key = f"srow:{srow}"
                    buckets[key] = grp

            dup_ids: set[int] = set()
            winner_updates: dict[int, tuple[str, str, int]] = {}
            processed_pairs: set[frozenset[int]] = set()

            for grp in buckets.values():
                live = [r for r in grp if int(r["id"]) not in dup_ids]
                if len(live) < 2:
                    continue
                # Partition live rows into identity-verified clusters
                clusters: list[list[sqlite3.Row]] = []
                for item in live:
                    placed = False
                    for cl in clusters:
                        if _is_same_released_version(cl[0], item):
                            cl.append(item)
                            placed = True
                            break
                    if not placed:
                        clusters.append([item])

                for cl in clusters:
                    if len(cl) < 2:
                        continue
                    pair_sig = frozenset(int(x["id"]) for x in cl)
                    if pair_sig in processed_pairs:
                        continue
                    processed_pairs.add(pair_sig)

                    ranked = sorted(
                        cl,
                        key=lambda r: (
                            1 if (r["download_source"] or "") == "local_rip" else 0,
                            1 if float(r["duration_sec"] or 0.0) > 45.0 else 0,
                            src_rank.get(r["download_source"] or "", 0),
                            float(r["duration_sec"] or 0.0),
                            int(r["fingerprint_count"] or 0),
                            -int(r["id"]),
                        ),
                        reverse=True,
                    )
                    winner = ranked[0]
                    merged_urls: list[str] = []
                    for item in ranked:
                        try:
                            u = json.loads(item["all_urls_json"] or "[]")
                            if isinstance(u, list):
                                merged_urls.extend(u)
                        except json.JSONDecodeError:
                            pass
                    merged_urls = list(dict.fromkeys(merged_urls))
                    stable_gk = released_song_key(
                        winner["era"] or "",
                        winner["name"] or "",
                        winner["track_type"] or "",
                    )
                    wid = int(winner["id"])
                    winner_updates[wid] = (
                        stable_gk,
                        json.dumps(merged_urls, ensure_ascii=False),
                        wid,
                    )
                    for loser in ranked[1:]:
                        dup_ids.add(int(loser["id"]))

            if winner_updates:
                with self.conn:
                    self.conn.executemany(
                        "UPDATE tracks SET group_key = ?, link_index = 1, link_count = 1, all_urls_json = ? WHERE id = ?",
                        list(winner_updates.values()),
                    )
            if dup_ids:
                self.delete_tracks_bulk(dup_ids)
            return len(dup_ids)

    def optimize(self) -> dict[str, Any]:
        """Deduplicate Released mirrors, VACUUM SQLite, checkpoint WAL, and rebuild CSR v2."""
        def _db_bytes() -> int:
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.db_path}{suffix}")
                if p.exists():
                    total += p.stat().st_size
            return total

        def _index_bytes() -> int:
            legacy_h, _, _ = index_paths_for(self.db_path)
            uniq_p, off_p, tt_p, _ = csr_paths_for(self.db_path)
            seen_paths = {legacy_h, uniq_p, off_p, tt_p}
            return sum(p.stat().st_size for p in seen_paths if p.exists())

        with self._lock:
            db_before_mb = round(_db_bytes() / (1024 * 1024), 2)
            idx_before_mb = round(_index_bytes() / (1024 * 1024), 2)
            deduped_released = self.dedupe_released_rows()
            self._release_fast_index()
            self.conn.commit()
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.execute("PRAGMA optimize")
            idx_meta = self.build_fast_index()
            db_after_mb = round(_db_bytes() / (1024 * 1024), 2)
            return {
                "db_size_before_mb": db_before_mb,
                "db_size_after_mb": db_after_mb,
                "index_size_before_mb": idx_before_mb,
                "index_size_after_mb": idx_meta["size_mb"],
                "rows_written": idx_meta["rows_written"],
                "unique_hashes": idx_meta.get("unique_hashes", 0),
                "deduped_released": deduped_released,
            }

    def promote_released_og_files(
        self, released_rows: list[TrackEntry]
    ) -> dict[str, int]:
        """Promote Unreleased OG File / Master / Pre-mp3cut rows into Released rows."""
        from .sheet import _parse_mmss_sec

        with self._lock:
            unrel_rows = self.conn.execute(
                "SELECT * FROM tracks WHERE status = 'indexed' AND sheet_tab = 'Unreleased'"
            ).fetchall()
            # Prefer full Masters before OG Files / OGs so the highest-quality export wins.
            unrel_rows = sorted(
                unrel_rows,
                key=lambda r: (
                    2 if (r["track_type"] or "").strip().lower() == "master" else 1,
                    1 if (r["available_length"] or "").strip().lower() in {"og file", "full"} else 0,
                    float(r["duration_sec"] or 0.0),
                ),
                reverse=True,
            )

            promoted = 0
            replaced_previews = 0
            pruned_duplicates = 0
            unmatched_kept = 0
            ids_to_delete: set[int] = set()
            native_direct_sources = {"local_rip", "pillows_download", "pillows_get", "imgur_gg"}

            for u in unrel_rows:
                utype = u["track_type"] or ""
                notes = u["notes"] or ""
                if not is_released_file_export(utype, notes):
                    continue

                matched = match_export_to_released(
                    u["full_name_cell"] or u["name"],
                    notes,
                    u["era"] or "",
                    released_rows,
                    entry_track_length=u["track_length"] or "",
                )
                if matched is None:
                    unmatched_kept += 1
                    continue

                uid = int(u["id"])
                udur = float(u["duration_sec"] or 0.0)
                exp_dur = _parse_mmss_sec(matched.track_length or "")
                u_avail = (u["available_length"] or "").strip().lower()
                # Never promote a short/partial export onto a full Released song.
                if u_avail in {"partial", "snippet"} or (
                    exp_dur is not None and exp_dur >= 90.0 and udur < max(45.0, exp_dur - 45.0)
                ):
                    ids_to_delete.add(uid)
                    pruned_duplicates += 1
                    continue

                existing_rel = [
                    r
                    for r in self.conn.execute(
                        "SELECT id, status, download_source, duration_sec FROM tracks "
                        "WHERE sheet_tab = 'Released' AND sheet_row = ?",
                        (matched.sheet_row,),
                    ).fetchall()
                    if int(r["id"]) not in ids_to_delete
                ]

                keep_existing = False
                replaced_ytdlp = False
                for r in existing_rel:
                    rstat = r["status"]
                    rsrc = r["download_source"] or ""
                    rdur = float(r["duration_sec"] or 0.0)
                    if rstat == "indexed":
                        # Protect user local rips and native Released direct files (e.g. physical CDs).
                        if rsrc in native_direct_sources and rdur > 45.0:
                            keep_existing = True
                            break
                        if rsrc in {"ytdlp", "ytdlp_yt_fallback"}:
                            if rdur <= 35.0 and udur > 45.0:
                                replaced_ytdlp = True
                                continue
                            if udur > 45.0 and (
                                exp_dur is None or abs(udur - exp_dur) <= 25.0
                            ):
                                replaced_ytdlp = True
                                continue
                        if rdur >= udur - 15.0:
                            keep_existing = True
                            break

                if keep_existing:
                    ids_to_delete.add(uid)
                    pruned_duplicates += 1
                    continue

                for r in existing_rel:
                    ids_to_delete.add(int(r["id"]))

                try:
                    u_urls = json.loads(u["all_urls_json"] or "[]")
                except json.JSONDecodeError:
                    u_urls = []
                merged_urls = list(
                    dict.fromkeys([*(u_urls if isinstance(u_urls, list) else []), *matched.all_urls])
                )

                self._release_fast_index()
                with self.conn:
                    self.conn.execute(
                        """
                        UPDATE tracks SET
                            sheet_tab = 'Released',
                            sheet_gid = ?,
                            sheet_row = ?,
                            name = ?,
                            full_name_cell = ?,
                            era = ?,
                            notes = ?,
                            track_length = ?,
                            leak_date = ?,
                            og_file_leak_date = 'N/A',
                            track_type = ?,
                            available_length = 'Released',
                            quality = ?,
                            group_key = ?,
                            link_index = 1,
                            link_count = 1,
                            all_urls_json = ?
                        WHERE id = ?
                        """,
                        (
                            matched.sheet_gid,
                            matched.sheet_row,
                            matched.name,
                            matched.full_name_cell,
                            matched.era,
                            matched.notes,
                            matched.track_length,
                            matched.leak_date,
                            matched.track_type,
                            matched.quality,
                            released_song_key(matched.era, matched.name, matched.track_type),
                            json.dumps(merged_urls, ensure_ascii=False),
                            uid,
                        ),
                    )
                promoted += 1
                if replaced_ytdlp:
                    replaced_previews += 1

            if ids_to_delete:
                self.delete_tracks_bulk(ids_to_delete)

            if promoted > 0 or pruned_duplicates > 0:
                self.build_fast_index()

            return {
                "promoted": promoted,
                "replaced_previews": replaced_previews,
                "pruned_duplicates": pruned_duplicates,
                "unmatched_kept": unmatched_kept,
            }

    def stats(self) -> dict[str, Any]:
        """Return database summary counts, size on disk, and metadata breakdowns."""
        with self._lock:
            status_rows = self.conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tracks GROUP BY status"
            ).fetchall()
            by_status = {r["status"]: int(r["cnt"]) for r in status_rows}

            fp_row = self.conn.execute(
                "SELECT COALESCE(SUM(fingerprint_count), 0) AS total_fp FROM tracks WHERE status = 'indexed'"
            ).fetchone()
            total_fingerprints = int(fp_row["total_fp"]) if fp_row else 0

            uniq_row = self.conn.execute(
                "SELECT COUNT(DISTINCT COALESCE(NULLIF(group_key, ''), source_key)) AS uniq "
                "FROM tracks WHERE status = 'indexed'"
            ).fetchone()
            unique_songs = int(uniq_row["uniq"]) if uniq_row else 0

            avail_rows = self.conn.execute(
                "SELECT available_length, COUNT(*) AS cnt FROM tracks WHERE status = 'indexed' GROUP BY available_length"
            ).fetchall()
            by_available_length = {r["available_length"]: int(r["cnt"]) for r in avail_rows}

            qual_rows = self.conn.execute(
                "SELECT quality, COUNT(*) AS cnt FROM tracks WHERE status = 'indexed' GROUP BY quality"
            ).fetchall()
            by_quality = {r["quality"]: int(r["cnt"]) for r in qual_rows}

            src_rows = self.conn.execute(
                "SELECT download_source, COUNT(*) AS cnt FROM tracks WHERE status = 'indexed' GROUP BY download_source"
            ).fetchall()
            by_download_source = {
                (r["download_source"] or "unknown"): int(r["cnt"]) for r in src_rows
            }

            tab_rows = self.conn.execute(
                "SELECT COALESCE(NULLIF(sheet_tab, ''), 'Unreleased') AS tab, COUNT(*) AS cnt "
                "FROM tracks WHERE status = 'indexed' GROUP BY tab"
            ).fetchall()
            by_sheet_tab = {r["tab"]: int(r["cnt"]) for r in tab_rows}

            meta_rows = self.conn.execute("SELECT key, value FROM sync_meta").fetchall()
            meta = {r["key"]: r["value"] for r in meta_rows}

            size_bytes = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.db_path}{suffix}")
                if p.exists():
                    size_bytes += p.stat().st_size

            fast_idx = self._get_fast_index()
        return {
            "db_path": str(self.db_path),
            "db_size_mb": round(size_bytes / (1024 * 1024), 2),
            "unique_songs": unique_songs,
            "indexed_tracks": by_status.get("indexed", 0),
            "failed_tracks": by_status.get("failed", 0),
            "total_fingerprints": total_fingerprints,
            "fast_index_ready": fast_idx is not None,
            "fast_index_version": fast_idx.index_version if fast_idx is not None else None,
            "fast_index_size_mb": fast_idx.size_mb if fast_idx is not None else 0.0,
            "fast_index_unique_hashes": len(fast_idx.uniq_hashes) if fast_idx is not None else 0,
            "by_sheet_tab": by_sheet_tab,
            "by_available_length": by_available_length,
            "by_quality": by_quality,
            "by_download_source": by_download_source,
            "sync_meta": meta,
        }

    def export_snapshot(self, out_path: Path | str) -> dict[str, Any]:
        """Export a vacuumed SQLite snapshot (compressed .db.xz or raw .db)."""
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_raw = tempfile.mkstemp(prefix="yeatfp_snap_", suffix=".db")
        import os

        os.close(fd)
        tmp_db = Path(tmp_raw)
        tmp_db.unlink(missing_ok=True)
        try:
            with self._lock:
                self.conn.commit()
                escaped = str(tmp_db).replace("'", "''")
                self.conn.execute(f"VACUUM INTO '{escaped}'")
            if out.suffix.lower() == ".xz":
                with tmp_db.open("rb") as src, lzma.open(
                    out, "wb", preset=6
                ) as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            else:
                shutil.copy2(tmp_db, out)
            return {
                "out_path": str(out),
                "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
            }
        finally:
            tmp_db.unlink(missing_ok=True)


def import_snapshot(
    source: str | Path, dest_db_path: Path | str
) -> dict[str, Any]:
    """Import a .db or .db.xz snapshot (local path or URL) and build mmap index."""
    dest = Path(dest_db_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    src_str = str(source)
    downloaded_tmp: Path | None = None
    try:
        if src_str.lower().startswith(("http://", "https://")):
            suffix = ".db.xz" if ".xz" in src_str.lower() else ".db"
            fd, raw = tempfile.mkstemp(prefix="yeatfp_imp_", suffix=suffix)
            import os

            os.close(fd)
            downloaded_tmp = Path(raw)
            with httpx.Client(follow_redirects=True, timeout=120.0) as client:
                with client.stream("GET", src_str) as resp:
                    resp.raise_for_status()
                    with downloaded_tmp.open("wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)
            src_path = downloaded_tmp
        else:
            src_path = Path(source)
            if not src_path.is_file():
                raise FileNotFoundError(f"Snapshot not found: {src_path}")

        tmp_dest = dest.with_suffix(".import.tmp")
        if src_path.suffix.lower() == ".xz" or src_str.lower().endswith(".xz"):
            with lzma.open(src_path, "rb") as src, tmp_dest.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
        else:
            shutil.copy2(src_path, tmp_dest)

        for suf in ("-wal", "-shm"):
            Path(f"{dest}{suf}").unlink(missing_ok=True)
        tmp_dest.replace(dest)

        with FingerprintDB(dest) as db:
            idx_meta = db.build_fast_index()
            st = db.stats()
        return {
            "db_path": str(dest),
            "db_size_mb": st["db_size_mb"],
            "unique_songs": st["unique_songs"],
            "indexed_tracks": st["indexed_tracks"],
            "total_fingerprints": st["total_fingerprints"],
            "fast_index_size_mb": idx_meta["size_mb"],
        }
    finally:
        if downloaded_tmp is not None:
            downloaded_tmp.unlink(missing_ok=True)
