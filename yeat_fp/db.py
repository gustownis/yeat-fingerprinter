"""SQLite storage (WITHOUT ROWID B-tree) and fast offset-histogram matching."""

from __future__ import annotations

import json
import logging
import lzma
import math
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

import httpx

from .config import (
    DEFAULT_SHEET_GID,
    DEFAULT_SHEET_ID,
    DSP_VERSION,
    HOP_LENGTH,
    IDENTIFY_MAX_POSTING,
    LARGE_INDEX_MIN_UNIQUE_HASHES,
    MAX_SNAPSHOT_UNPACKED_BYTES,
    PRESCREEN_MAX_POSTING,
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
    PreparedReleasedIndex,
    TrackEntry,
    _clean_plain_text,
    _extract_version_num,
    extract_imgur_code,
    extract_pillows_id,
    is_released_file_export,
    match_export_to_released,
    match_promoted_export_key,
    released_song_key,
)
from .text_utils import (
    clean_plain_text,
    matches_ignoring_spaces,
    norm_clean_title,
    norm_name_tokens,
    shares_song_identity_text,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_SCHEMA_VERSION = 4
_SWAP_BUSY_TIMEOUT_SEC = 5.0

# Verified 1:1 (unreleased_master_source_key, redundant_released_local_rip_source_key) pairs
_PROMOTED_PAIR_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("imgur:gVkEGaC", "local:song:released:0dddd4661bcf84f3"),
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


_KEEP_UNRELEASED_TYPES = frozenset({"og", "demo", "remix", "ref track"})
_TIEBREAK_UNRELEASED_TYPES = frozenset({"demo", "remix", "ref track"})


def _norm_clean_title(text: str) -> str:
    return norm_clean_title(text)


def _norm_name_tokens(full_name_cell: str) -> set[str]:
    """Extract normalized primary title and alt-title variants from a Name cell."""
    return norm_name_tokens(full_name_cell)


def _shares_song_identity(meta_a: Any, meta_b: Any) -> bool:
    """Return True if two tracks share normalized song/alt-title tokens."""
    return shares_song_identity_text(
        meta_a["name"],
        meta_a["full_name_cell"] or "",
        meta_b["name"],
        meta_b["full_name_cell"] or "",
    )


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
    unrel_notes = str(unrel_meta["notes"] or "") if "notes" in unrel_meta.keys() else ""
    unrel_sk = str(unrel_meta["source_key"] or "") if "source_key" in unrel_meta.keys() else ""
    unrel_urls: list[str] = []
    if "all_urls_json" in unrel_meta.keys() and unrel_meta["all_urls_json"]:
        try:
            parsed_urls = json.loads(str(unrel_meta["all_urls_json"]))
            if isinstance(parsed_urls, list):
                unrel_urls = [str(u) for u in parsed_urls if u]
        except Exception:
            unrel_urls = []
    promoted_sk = match_promoted_export_key(unrel_sk, unrel_urls)
    if "pre-mp3cut.net export" in unrel_notes.lower():
        return False
    if utype == "master" and not is_released_file_export(
        utype, unrel_notes, source_key=promoted_sk
    ):
        return False
    if (
        not is_released_file_export(utype, unrel_notes, source_key=promoted_sk)
        and _extract_version_num(unrel_meta["name"] or "") is not None
    ):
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
    recording_era: str = ""
    raw_offset_sec: float = 0.0
    quality_note: str = ""
    file_date_note: str = ""
    full_name_cell: str = ""
    file_date: str = ""
    first_preview: str = ""
    duration_sec: float | None = None
    download_source: str = ""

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
            "full_name_cell": self.full_name_cell,
            "era": self.era,
            "recording_era": self.recording_era,
            "available_length": self.available_length,
            "quality": self.quality,
            "quality_note": self.quality_note,
            "file_date_note": self.file_date_note,
            "track_type": self.track_type,
            "track_length": self.track_length,
            "file_date": self.file_date,
            "first_preview": self.first_preview,
            "leak_date": self.leak_date,
            "og_file_leak_date": self.og_file_leak_date,
            "notes": self.notes,
            "primary_url": self.primary_url,
            "all_urls": self.all_urls,
            "sheet_url": self.sheet_url,
            "duration_sec": round(self.duration_sec, 2) if self.duration_sec is not None else None,
            "download_source": self.download_source,
            "aligned_hits": self.aligned_hits,
            "exact_hits": self.exact_hits,
            "total_hits": self.total_hits,
            "match_time_sec": round(self.match_time_sec, 2),
            "accuracy_pct": round(self.accuracy_pct, 1),
            "confidence": self.confidence,
            "is_confident": self.is_confident,
        }


class DatabaseInUseError(RuntimeError):
    """The database file can't be replaced because another program is using it."""

    def __init__(self, db_file: Path) -> None:
        super().__init__(
            f"{db_file.name} is in use, so it was not replaced. "
            "Close other Yeat Fingerprinter windows and bots, then try again."
        )


class DspVersionMismatchError(RuntimeError):
    """The database holds fingerprints that this version of the fingerprinter can't match."""

    def __init__(self, db_file: Path, stored: str) -> None:
        super().__init__(
            f"{db_file} was built with an incompatible DSP version ({stored}, this app uses "
            f"{DSP_VERSION}) and needs to be re-indexed. Rename the file and run "
            "'python -m yeat_fp sync --tab all', or import a newer snapshot with "
            "'python -m yeat_fp import-db'."
        )


def _other_dsp_version(conn: sqlite3.Connection) -> str | None:
    """Return the DSP version the stored fingerprints were made with, if it isn't DSP_VERSION."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "fingerprints" not in tables:
        return None
    if conn.execute("SELECT 1 FROM fingerprints LIMIT 1").fetchone() is None:
        return None
    row = None
    if "sync_meta" in tables:
        row = conn.execute("SELECT value FROM sync_meta WHERE key = 'dsp_version'").fetchone()
    # Only version 1 ever existed without being recorded.
    stored = str(row[0]) if row is not None else "1"
    return stored if stored != str(DSP_VERSION) else None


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
        self._write_gen: int = 0
        self._meta_cache_key: tuple[int, int] | None = None
        self._meta_cache_tracks: dict[int, dict[str, Any]] = {}
        self._meta_cache_tokens: dict[int, set[str]] = {}
        self._meta_cache_urls: dict[int, list[str]] = {}
        self._meta_cache_sheet_id: str = DEFAULT_SHEET_ID
        self._meta_cache_sheet_gid: str = DEFAULT_SHEET_GID
        try:
            self._configure_pragmas()
            self._init_schema()
        except BaseException:
            self.conn.close()  # an open handle would block a rollback on Windows
            raise

    def _configure_pragmas(self) -> None:
        self.conn.execute("PRAGMA busy_timeout=30000")
        jm = self.conn.execute("PRAGMA journal_mode").fetchone()
        if jm is None or str(jm[0]).lower() != "wal":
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
        other_version = _other_dsp_version(self.conn)
        if other_version is not None:
            raise DspVersionMismatchError(self.db_path, other_version)
        uv_row = self.conn.execute("PRAGMA user_version").fetchone()
        uv = int(uv_row[0]) if uv_row else 0
        if uv >= _SCHEMA_VERSION:
            try:
                dsp_row = self.conn.execute(
                    "SELECT value FROM sync_meta WHERE key = 'dsp_version'"
                ).fetchone()
                if dsp_row is not None and str(dsp_row[0]) == str(DSP_VERSION):
                    self.migrate_promoted_pairs(vacuum=True, rebuild_index=True)
                    return
            except sqlite3.Error:
                pass

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_key TEXT UNIQUE NOT NULL,
                sheet_row INTEGER,
                era TEXT,
                recording_era TEXT DEFAULT '',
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
                quality_note TEXT DEFAULT '',
                file_date_note TEXT DEFAULT '',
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
        added_col = False
        if "group_key" not in existing_cols:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN group_key TEXT")
            added_col = True
        if "link_index" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN link_index INTEGER DEFAULT 1"
            )
            added_col = True
        if "link_count" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN link_count INTEGER DEFAULT 1"
            )
            added_col = True
        if "sheet_tab" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN sheet_tab TEXT DEFAULT 'Unreleased'"
            )
            added_col = True
        if "sheet_gid" not in existing_cols:
            self.conn.execute("ALTER TABLE tracks ADD COLUMN sheet_gid TEXT")
            added_col = True
        if "recording_era" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN recording_era TEXT DEFAULT ''"
            )
            added_col = True
        if "quality_note" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN quality_note TEXT DEFAULT ''"
            )
        if "file_date_note" not in existing_cols:
            self.conn.execute(
                "ALTER TABLE tracks ADD COLUMN file_date_note TEXT DEFAULT ''"
            )
        if added_col or uv == 0:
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
            "CREATE INDEX IF NOT EXISTS idx_tracks_tab_status_row "
            "ON tracks(sheet_tab, status, sheet_row)"
        )
        # Never relabel existing fingerprints: the stored version says how they were made.
        if self.conn.execute("SELECT 1 FROM fingerprints LIMIT 1").fetchone() is None:
            self.conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                ("dsp_version", str(DSP_VERSION)),
            )
        self.conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        self.conn.commit()
        self.migrate_promoted_pairs(vacuum=True, rebuild_index=True)

    def migrate_promoted_pairs(
        self, *, vacuum: bool = True, rebuild_index: bool = True
    ) -> int:
        """Promote verified master exports onto duplicate Released local_rip rows once."""
        all_keys = [k for pair in _PROMOTED_PAIR_MIGRATIONS for k in pair]
        if not all_keys:
            return 0
        placeholders = ",".join("?" for _ in all_keys)
        migrated = 0
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM tracks WHERE source_key IN ({placeholders}) AND status = 'indexed'",
                all_keys,
            ).fetchall()
            if len(rows) < 2:
                return 0
            by_sk = {str(r["source_key"]): r for r in rows}

            for master_sk, rip_sk in _PROMOTED_PAIR_MIGRATIONS:
                master_row = by_sk.get(master_sk)
                rip_row = by_sk.get(rip_sk)
                if master_row is None or rip_row is None:
                    continue
                if (rip_row["sheet_tab"] or "") != "Released":
                    continue
                if (rip_row["download_source"] or "") != "local_rip":
                    continue

                def _parse_urls(raw: Any) -> list[str]:
                    if not raw:
                        return []
                    try:
                        data = json.loads(str(raw))
                        return [str(u) for u in data if u] if isinstance(data, list) else []
                    except Exception:
                        return []

                merged_urls = list(
                    dict.fromkeys(
                        [
                            u
                            for u in [
                                str(master_row["primary_url"] or ""),
                                *_parse_urls(master_row["all_urls_json"]),
                                *_parse_urls(rip_row["all_urls_json"]),
                            ]
                            if u
                        ]
                    )
                )
                merged_urls_json = json.dumps(merged_urls, ensure_ascii=False)
                master_id = int(master_row["id"])
                rip_id = int(rip_row["id"])

                with self.conn:
                    self._release_fast_index()
                    if (master_row["sheet_tab"] or "Unreleased") != "Released":
                        self.conn.execute(
                            """
                            UPDATE tracks SET
                                sheet_row = ?, sheet_tab = 'Released', sheet_gid = ?,
                                era = ?, recording_era = ?, name = ?, full_name_cell = ?,
                                notes = ?, track_length = ?, file_date = ?, first_preview = ?,
                                leak_date = ?, og_file_leak_date = ?, track_type = ?,
                                available_length = ?, quality = ?, quality_note = ?,
                                file_date_note = ?, group_key = ?, all_urls_json = ?
                            WHERE id = ?
                            """,
                            (
                                rip_row["sheet_row"],
                                rip_row["sheet_gid"],
                                rip_row["era"],
                                rip_row["recording_era"],
                                rip_row["name"],
                                rip_row["full_name_cell"],
                                rip_row["notes"],
                                rip_row["track_length"],
                                rip_row["file_date"],
                                rip_row["first_preview"],
                                rip_row["leak_date"],
                                rip_row["og_file_leak_date"],
                                rip_row["track_type"],
                                rip_row["available_length"],
                                rip_row["quality"],
                                rip_row["quality_note"],
                                rip_row["file_date_note"],
                                rip_row["group_key"],
                                merged_urls_json,
                                master_id,
                            ),
                        )
                    else:
                        self.conn.execute(
                            "UPDATE tracks SET all_urls_json = ? WHERE id = ?",
                            (merged_urls_json, master_id),
                        )
                    lo = rip_id << 16
                    hi = ((rip_id + 1) << 16) - 1
                    self.conn.execute(
                        "DELETE FROM fingerprints WHERE track_t BETWEEN ? AND ?",
                        (lo, hi),
                    )
                    self.conn.execute("DELETE FROM tracks WHERE id = ?", (rip_id,))
                    self._write_gen += 1
                migrated += 1

            if migrated == 0:
                return 0

            if vacuum:
                self._release_fast_index()
                self.conn.commit()
                self.conn.execute("VACUUM")
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if rebuild_index and self.has_fast_index():
                self.build_fast_index()
            logger.info(
                "Promoted %d verified master pair(s) and removed duplicate local rip(s).",
                migrated,
            )
            return migrated

    def _release_fast_index(self) -> None:
        if self._fast_index is not None:
            self._fast_index.retire()
        self._fast_index = None
        self._fast_index_checked = False
        self._fast_index_sig = None

    def _get_fast_index_locked(self) -> FastMmapIndex | None:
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

    def _get_fast_index(self) -> FastMmapIndex | None:
        with self._lock:
            return self._get_fast_index_locked()

    def _acquire_fast_index(self) -> FastMmapIndex | None:
        with self._lock:
            fast_idx = self._get_fast_index_locked()
            if fast_idx is not None and fast_idx.try_acquire():
                return fast_idx
            return None

    def has_fast_index(self) -> bool:
        """Return True if a fresh CSR v2 memory-mapped index is loaded."""
        return self._get_fast_index() is not None

    def _get_meta_cache_locked(
        self,
    ) -> tuple[
        dict[int, dict[str, Any]],
        dict[int, set[str]],
        dict[int, list[str]],
        str,
        str,
    ]:
        dv_row = self.conn.execute("PRAGMA data_version").fetchone()
        dv = int(dv_row[0]) if dv_row else 0
        key = (dv, self._write_gen)
        if self._meta_cache_key == key:
            return (
                self._meta_cache_tracks,
                self._meta_cache_tokens,
                self._meta_cache_urls,
                self._meta_cache_sheet_id,
                self._meta_cache_sheet_gid,
            )

        rows = self.conn.execute("SELECT * FROM tracks").fetchall()
        sync_rows = self.conn.execute(
            "SELECT key, value FROM sync_meta WHERE key IN ('sheet_id', 'sheet_gid')"
        ).fetchall()
        tracks_map: dict[int, dict[str, Any]] = {}
        tokens_map: dict[int, set[str]] = {}
        urls_map: dict[int, list[str]] = {}
        for r in rows:
            d = dict(r)
            tid = int(d["id"])
            tracks_map[tid] = d
            tokens_map[tid] = norm_name_tokens(d.get("full_name_cell") or d["name"])
            try:
                parsed = json.loads(d.get("all_urls_json") or "[]")
                urls_map[tid] = parsed if isinstance(parsed, list) else []
            except json.JSONDecodeError:
                urls_map[tid] = []
        sync_info = {r["key"]: r["value"] for r in sync_rows}
        self._meta_cache_tracks = tracks_map
        self._meta_cache_tokens = tokens_map
        self._meta_cache_urls = urls_map
        self._meta_cache_sheet_id = sync_info.get("sheet_id") or DEFAULT_SHEET_ID
        self._meta_cache_sheet_gid = sync_info.get("sheet_gid") or DEFAULT_SHEET_GID
        self._meta_cache_key = key
        return (
            self._meta_cache_tracks,
            self._meta_cache_tokens,
            self._meta_cache_urls,
            self._meta_cache_sheet_id,
            self._meta_cache_sheet_gid,
        )

    def screen_landmarks(
        self,
        query_landmarks: list[tuple[int, int]],
        *,
        max_posting: int = PRESCREEN_MAX_POSTING,
        raw_limit: int = 6,
    ) -> tuple[int, int, int, int]:
        """Fast GIL-free screening returning (top1_hits, top2_other_song_hits, unique_q, top1_tid).

        Returns (-1, 0, 0, 0) when the fast mmap index is unavailable.
        """
        fast_idx = self._acquire_fast_index()
        if fast_idx is None:
            return (-1, 0, 0, 0)
        if not query_landmarks:
            fast_idx.release()
            return (0, 0, 0, 0)
        uniq_pairs = list(set(query_landmarks))
        q = len(uniq_pairs)
        try:
            raw = fast_idx.screen_top_tracks(
                uniq_pairs, raw_limit=raw_limit, max_posting=max_posting
            )
        finally:
            fast_idx.release()
        if not raw:
            return (0, 0, q, 0)

        h1 = int(raw[0][0])
        top1_tid = int(raw[0][1])
        if len(raw) < 2:
            return (h1, 0, q, top1_tid)

        with self._lock:
            tracks_map, tokens_map, _, _, _ = self._get_meta_cache_locked()
            m1 = tracks_map.get(top1_tid)
            g1 = (m1.get("group_key") or m1.get("source_key")) if m1 else None
            t1 = tokens_map.get(top1_tid, set())
            h2 = 0
            for item in raw[1:]:
                cid = int(item[1])
                if cid == top1_tid:
                    continue
                mc = tracks_map.get(cid)
                if mc is not None:
                    gc = mc.get("group_key") or mc.get("source_key")
                    if g1 and gc == g1:
                        continue
                    tc = tokens_map.get(cid, set())
                    if t1 and tc and (t1 & tc):
                        continue
                h2 = int(item[0])
                break
        return (h1, h2, q, top1_tid)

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

    def get_indexed_released_source_keys(self) -> dict[int, set[str]]:
        """Return indexed Released source_key values grouped by sheet_row."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT sheet_row, source_key FROM tracks "
                "WHERE status = 'indexed' AND sheet_tab = 'Released' AND sheet_row > 0"
            ).fetchall()
        out: dict[int, set[str]] = {}
        for r in rows:
            srow = int(r["sheet_row"])
            skey = str(r["source_key"] or "")
            if skey:
                out.setdefault(srow, set()).add(skey)
        return out

    def get_local_rips(self, group_key: str, sheet_row: int) -> list[sqlite3.Row]:
        """Return the local rips indexed for one Released song."""
        with self._lock:
            return self.conn.execute(
                "SELECT id, source_key, name, era, duration_sec FROM tracks "
                "WHERE status = 'indexed' AND sheet_tab = 'Released' AND download_source = 'local_rip' "
                "AND (group_key = ? OR (sheet_row > 0 AND sheet_row = ?))",
                (group_key, sheet_row),
            ).fetchall()

    def list_indexed_row_keys(self) -> set[tuple[str, int]]:
        """Return (sheet_tab, sheet_row) tuples for all indexed rows."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT COALESCE(NULLIF(sheet_tab, ''), 'Unreleased') AS tab, sheet_row "
                "FROM tracks WHERE status = 'indexed' AND sheet_row > 0"
            ).fetchall()
        return {(str(r["tab"]), int(r["sheet_row"])) for r in rows}

    def list_indexed_lookup(
        self,
    ) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[str, dict[str, Any]]]:
        """Return in-memory indexed track lookups keyed by (sheet_tab, sheet_row) and source_key."""
        by_row: dict[tuple[str, int], dict[str, Any]] = {}
        by_source_key: dict[str, dict[str, Any]] = {}
        with self._lock:
            tracks_map, _, _, _, _ = self._get_meta_cache_locked()
            for d in tracks_map.values():
                if str(d.get("status") or "").lower() != "indexed":
                    continue
                tid = int(d["id"])
                tab = str(d.get("sheet_tab") or "Unreleased")
                srow = int(d.get("sheet_row") or 0)
                skey = str(d.get("source_key") or "")
                link_idx = int(d.get("link_index") or 1)
                info = {
                    "track_id": tid,
                    "source_key": skey,
                    "sheet_tab": tab,
                    "sheet_row": srow,
                    "name": str(d.get("name") or ""),
                    "era": str(d.get("era") or ""),
                    "download_source": str(d.get("download_source") or ""),
                    "primary_url": str(d.get("primary_url") or ""),
                    "link_index": link_idx,
                }
                if skey:
                    by_source_key[skey] = info
                if srow > 0:
                    rk = (tab, srow)
                    prev = by_row.get(rk)
                    if prev is None or (link_idx, tid) < (
                        int(prev["link_index"]),
                        int(prev["track_id"]),
                    ):
                        by_row[rk] = info
        return by_row, by_source_key

    def set_sync_meta(self, key: str, value: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
            self._write_gen += 1

    def _get_meta_source_keys(self, meta_key: str) -> set[str]:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (meta_key,)
            ).fetchone()
        try:
            keys = json.loads(row[0]) if row is not None else []
        except (TypeError, json.JSONDecodeError):
            keys = []
        return {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else set()

    def get_missing_once(self, sheet_tab: str) -> set[str]:
        """Return source keys that the last complete sync of this tab didn't find on the tracker."""
        return self._get_meta_source_keys(f"missing_once:{sheet_tab}")

    def get_tagged_keys(self) -> set[str]:
        """Return source keys of files the tracker has listed as Tagged, even if relabelled since."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT source_key FROM tracks WHERE sheet_tab = 'Unreleased' "
                "AND available_length = 'Tagged'"
            ).fetchall()
        return self._get_meta_source_keys("tagged_keys") | {str(r[0]) for r in rows}

    def set_tagged_keys(self, source_keys: set[str]) -> None:
        self.set_sync_meta("tagged_keys", json.dumps(sorted(source_keys)))

    def set_missing_once(self, sheet_tab: str, source_keys: set[str]) -> None:
        self.set_sync_meta(f"missing_once:{sheet_tab}", json.dumps(sorted(source_keys)))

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
        with self._lock, self.conn:
            self._release_fast_index()
            existing = self.conn.execute(
                "SELECT id FROM tracks WHERE source_key = ?", (entry.source_key,)
            ).fetchone()

            if existing is None:
                cur = self.conn.execute(
                    """
                    INSERT INTO tracks (
                        source_key, sheet_row, era, recording_era, name, full_name_cell, notes,
                        track_length, file_date, first_preview, leak_date,
                        og_file_leak_date, track_type, available_length, quality,
                        quality_note, file_date_note,
                        primary_url, all_urls_json, group_key, link_index, link_count,
                        sheet_tab, sheet_gid, download_source, duration_sec,
                        fingerprint_count, status, error_message, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'indexed', NULL, ?)
                    """,
                    (
                        entry.source_key,
                        entry.sheet_row,
                        entry.era,
                        entry.recording_era,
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
                        entry.quality_note,
                        entry.file_date_note,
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
                if track_id > 0xFFFF:
                    raise OverflowError(
                        f"track_id {track_id} exceeds 16-bit packed limit (65535)"
                    )
            else:
                track_id = int(existing["id"])
                if track_id > 0xFFFF:
                    raise OverflowError(
                        f"track_id {track_id} exceeds 16-bit packed limit (65535)"
                    )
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
                        sheet_row = ?, era = ?, recording_era = ?, name = ?, full_name_cell = ?, notes = ?,
                        track_length = ?, file_date = ?, first_preview = ?, leak_date = ?,
                        og_file_leak_date = ?, track_type = ?, available_length = ?, quality = ?,
                        quality_note = CASE WHEN ? != '' THEN ? ELSE quality_note END,
                        file_date_note = CASE WHEN ? != '' THEN ? ELSE file_date_note END,
                        primary_url = ?, all_urls_json = ?, group_key = ?, link_index = ?,
                        link_count = ?, sheet_tab = ?, sheet_gid = ?, download_source = ?,
                        duration_sec = ?, status = 'indexed', error_message = NULL, indexed_at = ?
                    WHERE id = ?
                    """,
                    (
                        entry.sheet_row,
                        entry.era,
                        entry.recording_era,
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
                        entry.quality_note,
                        entry.quality_note,
                        entry.file_date_note,
                        entry.file_date_note,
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
            self._write_gen += 1
        return len(packed_rows)

    def upsert_track_metadata_only(self, entry: TrackEntry) -> None:
        """Refresh sheet metadata on an already-indexed track without touching hashes."""
        self.upsert_tracks_metadata_bulk([entry])

    def upsert_tracks_metadata_bulk(self, entries: list[TrackEntry]) -> int:
        """Refresh sheet metadata on many already-indexed tracks in one transaction."""
        if not entries:
            return 0
        params = [
            (
                entry.sheet_row,
                entry.era,
                entry.recording_era,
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
                entry.quality_note,
                entry.quality_note,
                entry.file_date_note,
                entry.file_date_note,
                entry.primary_url,
                json.dumps(entry.all_urls, ensure_ascii=False),
                entry.group_key or entry.source_key,
                entry.link_index,
                entry.link_count,
                entry.sheet_tab or "Unreleased",
                entry.sheet_gid or DEFAULT_SHEET_GID,
                entry.source_key,
            )
            for entry in entries
        ]
        with self._lock, self.conn:
            self.conn.executemany(
                """
                UPDATE tracks SET
                    sheet_row = ?, era = ?, recording_era = ?, name = ?, full_name_cell = ?, notes = ?,
                    track_length = ?, file_date = ?, first_preview = ?, leak_date = ?,
                    og_file_leak_date = ?, track_type = ?, available_length = ?, quality = ?,
                    quality_note = CASE WHEN ? != '' THEN ? ELSE quality_note END,
                    file_date_note = CASE WHEN ? != '' THEN ? ELSE file_date_note END,
                    primary_url = ?, all_urls_json = ?, group_key = ?, link_index = ?,
                    link_count = ?, sheet_tab = ?, sheet_gid = ?
                WHERE source_key = ?
                """,
                params,
            )
            self._write_gen += 1
        return len(params)

    def set_unreleased_cell_notes(self, notes_by_col: dict[str, dict[int, str]]) -> int:
        """Persist Unreleased Col K/E cell notes in sync_meta and apply them to Unreleased tracks."""
        k_map = {
            int(r): str(v).strip()
            for r, v in (notes_by_col.get("K") or {}).items()
            if str(v).strip()
        }
        e_map = {
            int(r): str(v).strip()
            for r, v in (notes_by_col.get("E") or {}).items()
            if str(v).strip()
        }
        blob = json.dumps(
            {
                "K": {str(r): v for r, v in sorted(k_map.items())},
                "E": {str(r): v for r, v in sorted(e_map.items())},
            },
            ensure_ascii=False,
        )
        updated = 0
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                ("unreleased_cell_notes_json", blob),
            )
            rows = self.conn.execute(
                "SELECT id, sheet_row, quality_note, file_date_note FROM tracks WHERE sheet_tab = 'Unreleased'"
            ).fetchall()
            updates: list[tuple[str, str, int]] = []
            for r in rows:
                srow = int(r["sheet_row"] or 0)
                new_q = k_map.get(srow, "") if srow > 0 else ""
                new_fd = e_map.get(srow, "") if srow > 0 else ""
                if new_q != str(r["quality_note"] or "") or new_fd != str(r["file_date_note"] or ""):
                    updates.append((new_q, new_fd, int(r["id"])))
            if updates:
                self.conn.executemany(
                    "UPDATE tracks SET quality_note = ?, file_date_note = ? WHERE id = ?",
                    updates,
                )
                updated = len(updates)
            self._write_gen += 1
        return updated

    def get_unreleased_cell_notes(self) -> dict[str, dict[int, str]]:
        """Return cached Unreleased Col K/E cell notes from sync_meta."""
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM sync_meta WHERE key = 'unreleased_cell_notes_json'"
            ).fetchone()
        if row is None or not row[0]:
            return {"K": {}, "E": {}}
        try:
            raw = json.loads(str(row[0]))
            if not isinstance(raw, dict):
                return {"K": {}, "E": {}}
            out: dict[str, dict[int, str]] = {"K": {}, "E": {}}
            for col in ("K", "E"):
                col_map = raw.get(col)
                if isinstance(col_map, dict):
                    for rk, val in col_map.items():
                        if str(rk).isdigit() and isinstance(val, str) and val.strip():
                            out[col][int(rk)] = val.strip()
            return out
        except json.JSONDecodeError:
            return {"K": {}, "E": {}}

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
            self._write_gen += 1

    def identify(
        self, query_landmarks: list[tuple[int, int]], top_k: int = 5
    ) -> list[MatchResult]:
        """Match query landmarks against the DB using ±1 frame smoothed delta-t voting."""
        if not query_landmarks:
            return []

        seen_pairs = list(set(query_landmarks))
        q = max(1, len(seen_pairs))

        raw_limit = max(top_k * 5, 25)
        fast_idx = self._acquire_fast_index()
        if fast_idx is not None:
            try:
                use_cap = (
                    len(fast_idx.uniq_hashes) >= LARGE_INDEX_MIN_UNIQUE_HASHES
                    and q >= 150
                )
                cap = IDENTIFY_MAX_POSTING if use_cap else 0
                raw_top = fast_idx.query_top_tracks(
                    seen_pairs, raw_limit=raw_limit, max_posting=cap
                )
                if use_cap and raw_top:
                    nf = max(4.0, 0.0022 * q)
                    h1 = raw_top[0][0]
                    h2 = raw_top[1][0] if len(raw_top) > 1 else 0
                    if (
                        h1 < max(22, int(0.006 * q))
                        and h1 >= max(7, int(nf * 1.4))
                        and (h1 / max(1, h2)) >= 1.35
                    ):
                        raw_top = fast_idx.query_top_tracks(
                            seen_pairs, raw_limit=raw_limit, max_posting=0
                        )
            finally:
                fast_idx.release()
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

        with self._lock:
            meta_by_id, _, urls_by_id, sheet_id, sheet_gid = (
                self._get_meta_cache_locked()
            )

        noise_floor = max(4.0, 0.0022 * q)

        # Group multiple snippet/audio links of the same sheet row into one song entry
        pre_limit = max(top_k * 3, 15)
        pre_grouped: list[tuple[int, int, int, int, int, dict[str, Any], str]] = []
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
        grouped_reps: list[tuple[int, int, int, int, int, dict[str, Any], str, list[str]]] = []
        for aligned_hits, exact_hits, total_hits, best_dt, track_id, meta, gkey in pre_grouped:
            cand_urls = list(urls_by_id.get(track_id, ()))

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

        # Prefer Released over a sibling Unreleased Demo/Remix/Ref Track only when
        # raw aligned hits are genuinely close (never jumping OG-type or verbatim matches).
        if len(grouped_reps) >= 2:
            top_meta = grouped_reps[0][5]
            top_tab = (top_meta["sheet_tab"] or "Unreleased").strip()
            top_type = (top_meta["track_type"] or "").strip().lower()
            if top_tab == "Unreleased" and top_type in _TIEBREAK_UNRELEASED_TYPES:
                top_hits = grouped_reps[0][0]
                top_exact = grouped_reps[0][1]
                for j in range(1, len(grouped_reps)):
                    c_hits = grouped_reps[j][0]
                    c_exact = grouped_reps[j][1]
                    c_meta = grouped_reps[j][5]
                    if (
                        (c_meta["sheet_tab"] or "Unreleased").strip() == "Released"
                        and _shares_song_identity(top_meta, c_meta)
                        and c_hits > noise_floor * 2.5
                        and c_hits >= max(15, int(0.70 * top_hits))
                        and (
                            top_exact / float(q) < 0.90
                            or c_exact >= int(0.85 * top_exact)
                        )
                    ):
                        grouped_reps.insert(0, grouped_reps.pop(j))
                        break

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
        # Trim only after finding the rival, so top_k can't change the verdict.
        grouped_reps = grouped_reps[:top_k]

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
            row_tab = meta.get("sheet_tab") or "Unreleased"
            row_gid = meta.get("sheet_gid") or sheet_gid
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
                    recording_era=str(meta.get("recording_era") or ""),
                    raw_offset_sec=raw_offset_sec,
                    quality_note=str(meta.get("quality_note") or ""),
                    file_date_note=str(meta.get("file_date_note") or ""),
                    full_name_cell=meta.get("full_name_cell") or meta["name"],
                    file_date=meta.get("file_date") or "",
                    first_preview=meta.get("first_preview") or "",
                    duration_sec=meta.get("duration_sec"),
                    download_source=meta.get("download_source") or "",
                )
            )
        return results

    def _serialize_cached_track(
        self,
        d: dict[str, Any],
        urls: list[str],
        sheet_id: str,
        default_sheet_gid: str,
    ) -> dict[str, Any]:
        sheet_row = int(d.get("sheet_row") or 0)
        row_tab = str(d.get("sheet_tab") or "Unreleased")
        row_gid = str(d.get("sheet_gid") or default_sheet_gid)
        dur = d.get("duration_sec")
        tid = int(d["id"])
        return {
            "track_id": tid,
            "id": tid,
            "source_key": str(d.get("source_key") or ""),
            "group_key": str(d.get("group_key") or d.get("source_key") or ""),
            "link_index": int(d.get("link_index") or 1),
            "link_count": int(d.get("link_count") or 1),
            "sheet_tab": row_tab,
            "sheet_row": sheet_row,
            "name": str(d.get("name") or ""),
            "full_name_cell": str(d.get("full_name_cell") or d.get("name") or ""),
            "era": str(d.get("era") or ""),
            "recording_era": str(d.get("recording_era") or ""),
            "available_length": str(d.get("available_length") or ""),
            "quality": str(d.get("quality") or ""),
            "quality_note": str(d.get("quality_note") or ""),
            "file_date_note": str(d.get("file_date_note") or ""),
            "track_type": str(d.get("track_type") or ""),
            "track_length": str(d.get("track_length") or ""),
            "file_date": str(d.get("file_date") or ""),
            "first_preview": str(d.get("first_preview") or ""),
            "leak_date": str(d.get("leak_date") or ""),
            "og_file_leak_date": str(d.get("og_file_leak_date") or ""),
            "notes": str(d.get("notes") or ""),
            "primary_url": str(d.get("primary_url") or ""),
            "all_urls": list(urls),
            "sheet_url": build_sheet_row_url(
                sheet_id, row_gid, sheet_row, sheet_tab=row_tab
            ),
            "duration_sec": round(float(dur), 2) if dur is not None else None,
            "download_source": str(d.get("download_source") or ""),
            "status": str(d.get("status") or ""),
            "error_message": str(d.get("error_message") or ""),
        }

    def get_track_by_id(self, track_id: int) -> dict[str, Any] | None:
        """Return full cached track metadata by numeric track ID, or None if missing."""
        with self._lock:
            tracks_map, _, urls_map, sheet_id, sheet_gid = self._get_meta_cache_locked()
            d = tracks_map.get(int(track_id))
            if d is None:
                return None
            return self._serialize_cached_track(
                d, urls_map.get(int(track_id), []), sheet_id, sheet_gid
            )

    def get_group_clips(self, group_key: str) -> list[dict[str, Any]]:
        """Return all indexed clips sharing the given group_key, sorted by link_index."""
        clean_gk = (group_key or "").strip()
        if not clean_gk:
            return []
        with self._lock:
            tracks_map, _, urls_map, sheet_id, sheet_gid = self._get_meta_cache_locked()
            matched: list[dict[str, Any]] = []
            for tid, d in tracks_map.items():
                if str(d.get("status") or "").lower() != "indexed":
                    continue
                gk = str(d.get("group_key") or d.get("source_key") or "")
                if gk == clean_gk:
                    matched.append(
                        self._serialize_cached_track(
                            d, urls_map.get(tid, []), sheet_id, sheet_gid
                        )
                    )
        matched.sort(key=lambda item: (int(item["link_index"]), int(item["track_id"])))
        return matched

    def list_indexed_released_entries(
        self, *, include_with_direct_links: bool = False
    ) -> list[tuple[int, TrackEntry]]:
        """Return (track_id, TrackEntry) for indexed Released rows (optionally including direct-linked rows)."""
        out: list[tuple[int, TrackEntry]] = []
        with self._lock:
            tracks_map, _, urls_map, _, default_gid = self._get_meta_cache_locked()
            for tid, d in tracks_map.items():
                if str(d.get("status") or "").lower() != "indexed":
                    continue
                if str(d.get("sheet_tab") or "Unreleased").strip() != "Released":
                    continue
                primary_url = str(d.get("primary_url") or "")
                all_urls = list(urls_map.get(tid, []))
                combined = [u for u in (primary_url, *all_urls) if u]
                if not include_with_direct_links and any(
                    extract_pillows_id(u) is not None or extract_imgur_code(u) is not None
                    for u in combined
                ):
                    continue
                entry = TrackEntry(
                    source_key=str(d.get("source_key") or ""),
                    sheet_row=int(d.get("sheet_row") or 0),
                    era=str(d.get("era") or ""),
                    name=str(d.get("name") or ""),
                    full_name_cell=str(d.get("full_name_cell") or d.get("name") or ""),
                    notes=str(d.get("notes") or ""),
                    track_length=str(d.get("track_length") or ""),
                    file_date=str(d.get("file_date") or ""),
                    first_preview=str(d.get("first_preview") or ""),
                    leak_date=str(d.get("leak_date") or ""),
                    og_file_leak_date=str(d.get("og_file_leak_date") or ""),
                    track_type=str(d.get("track_type") or ""),
                    available_length=str(d.get("available_length") or ""),
                    quality=str(d.get("quality") or ""),
                    primary_url=primary_url,
                    sheet_tab="Released",
                    sheet_gid=str(d.get("sheet_gid") or default_gid),
                    recording_era=str(d.get("recording_era") or ""),
                    group_key=str(d.get("group_key") or ""),
                    link_index=int(d.get("link_index") or 1),
                    link_count=int(d.get("link_count") or 1),
                    all_urls=all_urls,
                )
                out.append((tid, entry))
        return out

    def search_tracks(
        self,
        query: str,
        *,
        tab: str | None = None,
        status: str = "indexed",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Search indexed/failed tracks with accent-insensitive title, alt-name, era, and URL matching."""
        q_raw = (query or "").strip().lower()
        q_norm = clean_plain_text(query or "")
        if not q_raw and not q_norm:
            return []

        norm_status = (status or "indexed").strip().lower()
        norm_tab = tab.strip().lower() if tab and tab.strip() else None

        with self._lock:
            tracks_map, _, urls_map, sheet_id, sheet_gid = self._get_meta_cache_locked()
            candidates: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
            for d in tracks_map.values():
                row_status = str(d.get("status") or "").lower()
                if norm_status != "all" and row_status != norm_status:
                    continue
                row_tab = str(d.get("sheet_tab") or "Unreleased")
                if norm_tab and row_tab.lower() != norm_tab:
                    continue

                name = str(d.get("name") or "")
                full_name = str(d.get("full_name_cell") or "")
                era = str(d.get("era") or "")
                recording_era = str(d.get("recording_era") or "")
                notes = str(d.get("notes") or "")
                name_norm = clean_plain_text(name)
                prio: int | None = None

                if q_norm:
                    if name_norm == q_norm:
                        prio = 0
                    elif name_norm.startswith(q_norm):
                        prio = 1
                    elif q_norm in name_norm:
                        prio = 2
                    elif q_norm in clean_plain_text(full_name) or matches_ignoring_spaces(
                        q_norm, clean_plain_text(full_name or name)
                    ):
                        prio = 3
                    elif (
                        q_norm in clean_plain_text(era)
                        or q_norm in clean_plain_text(recording_era)
                        or q_norm in clean_plain_text(notes)
                    ):
                        prio = 4

                if prio is None and q_raw:
                    if q_raw in name.lower():
                        prio = 2
                    elif q_raw in full_name.lower():
                        prio = 3
                    elif (
                        q_raw in str(d.get("source_key") or "").lower()
                        or q_raw in str(d.get("primary_url") or "").lower()
                    ):
                        prio = 4

                if prio is None:
                    continue

                sheet_row = int(d.get("sheet_row") or 0)
                row_gid = str(d.get("sheet_gid") or sheet_gid)
                tid = int(d["id"])
                item = {
                    "id": tid,
                    "track_id": tid,
                    "source_key": str(d.get("source_key") or ""),
                    "group_key": str(d.get("group_key") or d.get("source_key") or ""),
                    "link_index": int(d.get("link_index") or 1),
                    "link_count": int(d.get("link_count") or 1),
                    "sheet_tab": row_tab,
                    "sheet_row": sheet_row,
                    "name": name,
                    "full_name_cell": full_name or name,
                    "era": era,
                    "recording_era": recording_era,
                    "available_length": str(d.get("available_length") or ""),
                    "quality": str(d.get("quality") or ""),
                    "quality_note": str(d.get("quality_note") or ""),
                    "file_date_note": str(d.get("file_date_note") or ""),
                    "track_type": str(d.get("track_type") or ""),
                    "track_length": str(d.get("track_length") or ""),
                    "file_date": str(d.get("file_date") or ""),
                    "first_preview": str(d.get("first_preview") or ""),
                    "leak_date": str(d.get("leak_date") or ""),
                    "og_file_leak_date": str(d.get("og_file_leak_date") or ""),
                    "notes": notes,
                    "duration_sec": d.get("duration_sec"),
                    "download_source": str(d.get("download_source") or ""),
                    "status": str(d.get("status") or ""),
                    "error_message": str(d.get("error_message") or ""),
                    "primary_url": str(d.get("primary_url") or ""),
                    "all_urls": list(urls_map.get(tid, [])),
                    "sheet_url": build_sheet_row_url(
                        sheet_id, row_gid, sheet_row, sheet_tab=row_tab
                    ),
                }
                sort_key = (
                    prio,
                    0 if row_tab.lower() == "released" else 1,
                    sheet_row,
                    name.lower(),
                )
                candidates.append((sort_key, item))

        candidates.sort(key=lambda pair: pair[0])
        return [item for _, item in candidates[: max(1, limit)]]

    def list_failed_tracks(
        self, limit: int = 25, *, tab: str | None = None
    ) -> list[dict[str, Any]]:
        norm_tab = tab.strip().lower() if tab and tab.strip() else None
        with self._lock:
            sync_rows = self.conn.execute(
                "SELECT key, value FROM sync_meta WHERE key IN ('sheet_id', 'sheet_gid')"
            ).fetchall()
            sync_info = {r["key"]: r["value"] for r in sync_rows}
            sheet_id = sync_info.get("sheet_id") or DEFAULT_SHEET_ID
            default_gid = sync_info.get("sheet_gid") or DEFAULT_SHEET_GID

            if norm_tab:
                rows = self.conn.execute(
                    "SELECT source_key, sheet_tab, sheet_gid, sheet_row, era, name, "
                    "primary_url, error_message FROM tracks "
                    "WHERE status = 'failed' AND LOWER(COALESCE(NULLIF(sheet_tab, ''), 'Unreleased')) = ? "
                    "ORDER BY sheet_row LIMIT ?",
                    (norm_tab, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT source_key, sheet_tab, sheet_gid, sheet_row, era, name, "
                    "primary_url, error_message FROM tracks "
                    "WHERE status = 'failed' ORDER BY sheet_tab, sheet_row LIMIT ?",
                    (limit,),
                ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            row_tab = str(r["sheet_tab"] or "Unreleased")
            row_gid = str(r["sheet_gid"] or default_gid)
            srow = int(r["sheet_row"] or 0)
            out.append(
                {
                    "source_key": str(r["source_key"] or ""),
                    "sheet_tab": row_tab,
                    "sheet_row": srow,
                    "era": str(r["era"] or ""),
                    "name": str(r["name"] or ""),
                    "primary_url": str(r["primary_url"] or ""),
                    "error_message": str(r["error_message"] or ""),
                    "sheet_url": build_sheet_row_url(
                        sheet_id, row_gid, srow, sheet_tab=row_tab
                    ),
                }
            )
        return out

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
            self._write_gen += 1

    def delete_fingerprints_bulk(self, track_ids: set[int]) -> None:
        """Delete fingerprints for many track IDs in one table scan, keeping tracks rows."""
        if not track_ids:
            return
        with self._lock, self.conn:
            self._delete_fingerprints_in_tx(track_ids)

    def _delete_fingerprints_in_tx(self, track_ids: set[int]) -> None:
        """Body of delete_fingerprints_bulk for callers that already hold the lock and transaction."""
        if track_ids:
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
            self._write_gen += 1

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
            self._write_gen += 1

    def dedupe_released_rows(self, active_source_keys: set[str] | None = None) -> int:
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
                "SELECT id, source_key, sheet_row, era, name, full_name_cell, track_type, group_key, "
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
                            2
                            if (r["download_source"] or "")
                            in {"pillows_download", "pillows_get", "imgur_gg"}
                            else (
                                1
                                if (r["download_source"] or "")
                                in {"ytdlp_yt_fallback", "ytdlp"}
                                else 0
                            ),
                            1
                            if (
                                active_source_keys is not None
                                and (r["source_key"] or "") in active_source_keys
                            )
                            else 0,
                            src_rank.get(r["download_source"] or "", 0),
                            float(r["duration_sec"] or 0.0),
                            int(r["fingerprint_count"] or 0),
                            -int(r["id"]),
                        ),
                        reverse=True,
                    )
                    winner = ranked[0]
                    winner_is_active = (
                        active_source_keys is not None
                        and (winner["source_key"] or "") in active_source_keys
                    )
                    merged_urls: list[str] = []
                    for item in ranked:
                        item_key = str(item["source_key"] or "")
                        skip_dead_direct = (
                            item is not winner
                            and winner_is_active
                            and item_key.startswith(("pillows:", "imgur:"))
                            and active_source_keys is not None
                            and item_key not in active_source_keys
                        )
                        try:
                            u = json.loads(item["all_urls_json"] or "[]")
                            if isinstance(u, list):
                                for url in u:
                                    if skip_dead_direct and isinstance(url, str) and (
                                        extract_pillows_id(url) is not None
                                        or extract_imgur_code(url) is not None
                                    ):
                                        continue
                                    merged_urls.append(url)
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
                    self._write_gen += 1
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
            prepared_rel = PreparedReleasedIndex(released_rows)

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
                    prepared=prepared_rel,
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
                    has_released_audio = self.conn.execute(
                        "SELECT 1 FROM tracks WHERE status = 'indexed' AND sheet_tab = 'Released' "
                        "AND group_key = ? LIMIT 1",
                        (released_song_key(matched.era, matched.name, matched.track_type),),
                    ).fetchone()
                    if has_released_audio is None:
                        unmatched_kept += 1
                        continue
                    ids_to_delete.add(uid)
                    pruned_duplicates += 1
                    continue

                existing_rel = [
                    r
                    for r in self.conn.execute(
                        "SELECT id, status, download_source, duration_sec, all_urls_json FROM tracks "
                        "WHERE sheet_tab = 'Released' AND sheet_row = ?",
                        (matched.sheet_row,),
                    ).fetchall()
                    if int(r["id"]) not in ids_to_delete
                ]

                keep_existing = False
                kept_row: sqlite3.Row | None = None
                replaced_ytdlp = False
                for r in existing_rel:
                    rstat = r["status"]
                    rsrc = r["download_source"] or ""
                    rdur = float(r["duration_sec"] or 0.0)
                    if rstat == "indexed":
                        # Protect user local rips and native Released direct files (e.g. physical CDs).
                        if rsrc in native_direct_sources and rdur > 45.0:
                            keep_existing = True
                            kept_row = r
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
                            kept_row = r
                            break

                if keep_existing:
                    if kept_row is not None:
                        try:
                            u_urls = json.loads(u["all_urls_json"] or "[]")
                        except json.JSONDecodeError:
                            u_urls = []
                        direct_u = [
                            url
                            for url in (u_urls if isinstance(u_urls, list) else [])
                            if isinstance(url, str)
                            and (
                                extract_pillows_id(url) is not None
                                or extract_imgur_code(url) is not None
                            )
                        ]
                        if direct_u:
                            try:
                                k_urls = json.loads(kept_row["all_urls_json"] or "[]")
                            except json.JSONDecodeError:
                                k_urls = []
                            base_k = k_urls if isinstance(k_urls, list) else []
                            merged_k = list(dict.fromkeys([*base_k, *direct_u]))
                            if len(merged_k) != len(base_k):
                                with self.conn:
                                    self.conn.execute(
                                        "UPDATE tracks SET all_urls_json = ? WHERE id = ?",
                                        (
                                            json.dumps(merged_k, ensure_ascii=False),
                                            int(kept_row["id"]),
                                        ),
                                    )
                                    self._write_gen += 1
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
                    self._write_gen += 1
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

    def export_snapshot(
        self, out_path: Path | str, *, zip_compression: str = "deflated"
    ) -> dict[str, Any]:
        """Export a vacuumed SQLite snapshot (.db.xz, .zip, or raw .db)."""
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
            suffix = out.suffix.lower()
            if suffix == ".xz":
                with tmp_db.open("rb") as src, lzma.open(
                    out, "wb", preset=6
                ) as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            elif suffix == ".zip":
                comp = (
                    zipfile.ZIP_LZMA
                    if zip_compression.strip().lower() == "lzma"
                    else zipfile.ZIP_DEFLATED
                )
                kwargs: dict[str, Any] = {"compression": comp}
                if comp == zipfile.ZIP_DEFLATED:
                    kwargs["compresslevel"] = 6
                with zipfile.ZipFile(out, "w", **kwargs) as zf:
                    zf.write(tmp_db, arcname="fingerprints.db")
            else:
                shutil.copy2(tmp_db, out)
            return {
                "out_path": str(out),
                "size_mb": round(out.stat().st_size / (1024 * 1024), 2),
            }
        finally:
            tmp_db.unlink(missing_ok=True)


def _validate_sqlite_snapshot(db_file: Path) -> None:
    """Verify db_file is a valid SQLite database containing tracks and fingerprints."""
    if not db_file.is_file() or db_file.stat().st_size < 100:
        raise ValueError("Invalid yeat_fp database snapshot (file is empty or corrupted).")
    with db_file.open("rb") as fh:
        header = fh.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("Invalid yeat_fp database snapshot (not a SQLite 3 database).")
    conn = sqlite3.connect(f"file:{db_file.resolve()}?mode=ro", uri=True)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not {"tracks", "fingerprints"}.issubset(tables):
            raise ValueError(
                "Invalid yeat_fp database snapshot (missing tracks/fingerprints tables)."
            )
        # The caller replaces the live database next, so prove this one is usable first.
        # Only columns that _init_schema cannot add to an older snapshot are required.
        conn.execute("SELECT id, source_key, sheet_row, name, all_urls_json FROM tracks LIMIT 1")
        conn.execute("SELECT hash, track_t FROM fingerprints LIMIT 1")
        damage = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        if damage != "ok":
            raise ValueError(f"Damaged yeat_fp database snapshot ({damage}).")
        if not conn.execute("SELECT 1 FROM tracks WHERE status = 'indexed' LIMIT 1").fetchone():
            raise ValueError("This yeat_fp database snapshot has no indexed songs.")
        other_version = _other_dsp_version(conn)
        if other_version is not None:
            raise ValueError(
                f"This snapshot was built with an incompatible DSP version ({other_version}, "
                f"this app uses {DSP_VERSION}). Use a snapshot made with the same app version."
            )
    except sqlite3.Error as exc:
        raise ValueError(f"Invalid yeat_fp database snapshot ({exc}).") from exc
    finally:
        conn.close()


def _is_safe_zip_member(name: str) -> bool:
    norm = name.replace("\\", "/")
    if not norm or norm.startswith("/"):
        return False
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        return False
    parts = norm.split("/")
    return ".." not in parts


def _copy_unpacked(src: BinaryIO, dst: BinaryIO) -> None:
    """Copy decompressed data in chunks, refusing more than MAX_SNAPSHOT_UNPACKED_BYTES."""
    total = 0
    while chunk := src.read(1024 * 1024):
        total += len(chunk)
        if total > MAX_SNAPSHOT_UNPACKED_BYTES:
            limit_gb = MAX_SNAPSHOT_UNPACKED_BYTES / 1024**3
            raise ValueError(f"Snapshot unpacks to more than the {limit_gb:g} GB limit.")
        dst.write(chunk)


def extract_snapshot_to_path(
    source_path: Path,
    dest_tmp_path: Path,
    *,
    original_name: str = "",
) -> None:
    """Extract and validate a .db.xz, .zip, or .db snapshot into dest_tmp_path."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Snapshot not found: {source_path}")
    label = (original_name or source_path.name).lower()
    with source_path.open("rb") as fh:
        magic = fh.read(16)

    dest_tmp_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if magic.startswith(b"Rar!\x1a\x07") or label.endswith(".rar"):
            raise ValueError(
                "RAR archives are not supported directly. Extract the .db file or use a .zip or .db.xz snapshot instead."
            )
        if magic.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")) or label.endswith(".zip"):
            try:
                with zipfile.ZipFile(source_path, "r") as zf:
                    infos = zf.infolist()
                    for info in infos:
                        if not _is_safe_zip_member(info.filename):
                            raise ValueError(
                                f"ZIP archive contains an unsafe path: {info.filename}"
                            )
                    db_members = [
                        i
                        for i in infos
                        if not i.is_dir()
                        and i.filename.lower().endswith((".db", ".sqlite", ".sqlite3"))
                    ]
                    xz_members = [
                        i
                        for i in infos
                        if not i.is_dir() and i.filename.lower().endswith(".db.xz")
                    ]
                    if db_members:
                        chosen = max(db_members, key=lambda i: i.file_size)
                        with zf.open(chosen, "r") as src, dest_tmp_path.open("wb") as dst:
                            _copy_unpacked(src, dst)
                    elif xz_members:
                        chosen = max(xz_members, key=lambda i: i.file_size)
                        with zf.open(chosen, "r") as zsrc, lzma.open(
                            zsrc, "rb"
                        ) as src, dest_tmp_path.open("wb") as dst:
                            _copy_unpacked(src, dst)
                    else:
                        raise ValueError(
                            "ZIP archive does not contain a .db or .db.xz database file."
                        )
            except (zipfile.BadZipFile, lzma.LZMAError, EOFError) as exc:
                raise ValueError(f"Corrupted or invalid ZIP archive: {exc}") from exc
        elif magic.startswith(b"\xfd7zXZ\x00") or label.endswith(".xz"):
            try:
                with lzma.open(source_path, "rb") as src, dest_tmp_path.open("wb") as dst:
                    _copy_unpacked(src, dst)
            except (lzma.LZMAError, EOFError) as exc:
                raise ValueError(f"Corrupted or invalid .xz snapshot: {exc}") from exc
        elif magic == b"SQLite format 3\x00":
            shutil.copy2(source_path, dest_tmp_path)
        else:
            raise ValueError(
                "Unsupported snapshot format. Provide a .db.xz, .zip, or .db file."
            )

        _validate_sqlite_snapshot(dest_tmp_path)
    except Exception:
        dest_tmp_path.unlink(missing_ok=True)
        raise


def _replace_file(src: Path, dst: Path) -> None:
    """Rename src over dst, retrying while Windows still holds a just-closed file."""
    for attempt in range(6):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def _move_wal(src: Path, dst: Path) -> None:
    """Make src's WAL, if any, the WAL of dst. A WAL must never meet another database."""
    src_wal, dst_wal = Path(f"{src}-wal"), Path(f"{dst}-wal")
    dst_wal.unlink(missing_ok=True)
    if src_wal.exists():
        _replace_file(src_wal, dst_wal)
    Path(f"{src}-shm").unlink(missing_ok=True)
    Path(f"{dst}-shm").unlink(missing_ok=True)


def _flush_wal(db_file: Path) -> None:
    """Write recent changes from the WAL into db_file, so that moving it loses nothing."""
    conn = sqlite3.connect(str(db_file), timeout=_SWAP_BUSY_TIMEOUT_SEC)
    try:
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.OperationalError as exc:
        raise DatabaseInUseError(db_file) from exc
    except sqlite3.DatabaseError as exc:
        # Importing a snapshot is how to recover from this, so don't stop here.
        logger.warning("%s is damaged (%s); backing it up as it is", db_file, exc)
        return
    finally:
        conn.close()
    if busy:
        raise DatabaseInUseError(db_file)


def replace_database(staged: Path, dest: Path, open_new: Callable[[], _T]) -> _T:
    """Replace dest with staged, keeping the old database as the only <dest>.bak.

    Close your own connection to dest first. open_new opens the new database and rebuilds its
    index, and must close it again if that fails. After any failure the old database is put back.
    """
    backup = Path(f"{dest}.bak")
    had_db = dest.exists()
    if had_db:
        _flush_wal(dest)
        try:
            _replace_file(dest, backup)
        except PermissionError as exc:
            raise DatabaseInUseError(dest) from exc
    try:
        if had_db:
            _move_wal(dest, backup)
        for suffix in ("-wal", "-shm"):
            Path(f"{dest}{suffix}").unlink(missing_ok=True)
        _replace_file(staged, dest)
        return open_new()
    except BaseException:
        try:
            if had_db:
                _replace_file(backup, dest)
                _move_wal(backup, dest)
            else:
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{dest}{suffix}").unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not restore %s. The old database is %s", dest, backup)
        raise


def import_snapshot(
    source: str | Path,
    dest_db_path: Path | str,
    *,
    validate_public_url: bool = False,
) -> dict[str, Any]:
    """Import a .db, .db.xz, or .zip snapshot (local path or URL) and build mmap index."""
    dest = Path(dest_db_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    src_str = str(source)
    downloaded_tmp: Path | None = None
    tmp_dest = dest.with_suffix(".import.tmp")
    original_name = ""
    try:
        if src_str.lower().startswith(("http://", "https://")):
            event_hooks: dict[str, Any] = {}
            if validate_public_url:
                from .downloader import validate_public_http_url

                validate_public_http_url(src_str)

                def _guard_req(req: httpx.Request) -> None:
                    validate_public_http_url(str(req.url))

                event_hooks["request"] = [_guard_req]

            low_url = src_str.lower().split("?", 1)[0]
            if low_url.endswith(".zip"):
                suffix = ".zip"
            elif low_url.endswith(".xz"):
                suffix = ".db.xz"
            elif low_url.endswith(".rar"):
                suffix = ".rar"
            else:
                suffix = ".db"
            original_name = Path(low_url).name or f"snapshot{suffix}"
            fd, raw = tempfile.mkstemp(prefix="yeatfp_imp_", suffix=suffix)
            import os

            os.close(fd)
            downloaded_tmp = Path(raw)
            with httpx.Client(
                follow_redirects=True,
                timeout=120.0,
                event_hooks=event_hooks,
            ) as client:
                with client.stream("GET", src_str) as resp:
                    resp.raise_for_status()
                    with downloaded_tmp.open("wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)
            src_path = downloaded_tmp
        else:
            src_path = Path(source)
            original_name = src_path.name
            if not src_path.is_file():
                raise FileNotFoundError(f"Snapshot not found: {src_path}")

        extract_snapshot_to_path(src_path, tmp_dest, original_name=original_name)

        def _open_new() -> tuple[dict[str, Any], dict[str, Any]]:
            with FingerprintDB(dest) as db:
                return db.build_fast_index(), db.stats()

        had_db = dest.exists()
        idx_meta, st = replace_database(tmp_dest, dest, _open_new)
        return {
            "db_path": str(dest),
            "backup_path": f"{dest}.bak" if had_db else "",
            "db_size_mb": st["db_size_mb"],
            "unique_songs": st["unique_songs"],
            "indexed_tracks": st["indexed_tracks"],
            "total_fingerprints": st["total_fingerprints"],
            "fast_index_size_mb": idx_meta["size_mb"],
        }
    finally:
        if downloaded_tmp is not None:
            downloaded_tmp.unlink(missing_ok=True)
        tmp_dest.unlink(missing_ok=True)
