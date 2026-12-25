"""Resumable async Google Sheet sync and fingerprinting pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from .config import (
    DEFAULT_CONCURRENCY,
    FFMPEG_INDEX_TIMEOUT_SEC,
    RELEASED_SHEET_GID,
    get_db_path,
    get_sheet_gid,
    get_sheet_id,
)
from .db import FingerprintDB, _norm_clean_title
from .downloader import (
    _PILLOWS_META_CACHE,
    decode_audio_to_pcm,
    download_track_audio,
    download_youtube_official_fallback,
    parse_track_length_sec,
    select_best_pillows_urls,
)
from .fingerprint import fingerprint_pcm
from .sheet import (
    PreparedReleasedIndex,
    SheetParseResult,
    TrackEntry,
    _clean_plain_text,
    _extract_version_num,
    _lead_description_sentence,
    extract_imgur_code,
    extract_pillows_id,
    fetch_all_released_yeat_rows,
    fetch_released_tracks,
    fetch_unreleased_cell_notes,
    fetch_unreleased_tracks,
    match_export_to_released,
    released_song_key,
)


logger = logging.getLogger(__name__)

# Below this share of the indexed clips, a tab was probably only read in part.
_PRUNE_SAFETY_FLOOR = 0.9

# "Available Length" labels of a whole song, which replaces its Tagged file and its clips.
_WHOLE_SONG_LABELS = frozenset({"OG File", "Full"})
_CLIP_LABELS = frozenset({"Snippet", "Partial"})

# "Second and final master for track 8 on ...", but not "First master for ...".
_FINAL_MASTER_RE = re.compile(r"\bfinal master\b", re.IGNORECASE)

# A master whose length differs more than this from the local rip isn't the same recording.
_RIP_LENGTH_TOLERANCE_SEC = 15.0


@dataclass(slots=True)
class SyncSummary:
    """Summary counts produced by sync_sheet."""

    total_matching_length: int
    excluded_non_yeat: int
    skipped_no_link: int
    already_indexed: int
    newly_indexed: int
    failed: int
    skipped_previous_failures: int
    total_landmarks_added: int
    pruned_stale: int = 0
    newly_indexed_tracks: list[dict[str, Any]] = field(default_factory=list)
    pruned_stale_tracks: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False


async def _process_one(
    entry: TrackEntry,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    keep_audio_dir: Path | None,
    prefer_raw: bool,
) -> tuple[TrackEntry, str | None, float, list[tuple[int, int]] | None, str | None]:
    async with sem:
        try:
            dl = await download_track_audio(
                entry,
                client,
                keep_audio_dir=keep_audio_dir,
                prefer_raw=prefer_raw,
            )
            try:
                pcm, duration_sec = await asyncio.to_thread(
                    decode_audio_to_pcm,
                    dl.audio_path,
                    None,
                    timeout=FFMPEG_INDEX_TIMEOUT_SEC,
                )
                landmarks = await asyncio.to_thread(fingerprint_pcm, pcm)
                if not landmarks:
                    return entry, None, 0.0, None, "Extracted 0 fingerprint landmarks"
                return entry, dl.source_used, duration_sec, landmarks, None
            finally:
                dl.cleanup()
        except Exception as exc:
            return entry, None, 0.0, None, str(exc)


def _merge_parse_results(parts: list[SheetParseResult]) -> SheetParseResult:
    entries: list[TrackEntry] = []
    key_to_idx: dict[str, int] = {}
    excluded = []
    skipped = []
    total_matching = 0
    for part in parts:
        total_matching += part.total_matching_length
        excluded.extend(part.excluded_non_yeat)
        skipped.extend(part.skipped_no_link)
        for e in part.entries:
            existing_idx = key_to_idx.get(e.source_key)
            if existing_idx is None:
                key_to_idx[e.source_key] = len(entries)
                entries.append(e)
            elif entries[existing_idx].sheet_tab != "Released" and e.sheet_tab == "Released":
                # Released takes precedence when Unreleased and Released share the same audio file.
                entries[existing_idx] = e
    return SheetParseResult(
        entries=entries,
        excluded_non_yeat=excluded,
        skipped_no_link=skipped,
        total_matching_length=total_matching,
    )


_OG_FILENAME_LINE_RE = re.compile(
    r"^\s*og\s+filename(?:\s*\([^)]*\))?\s*:\s*(.+?)\s*$", re.IGNORECASE
)


def _extract_og_filename(notes: str) -> str:
    for line in (notes or "").splitlines():
        m = _OG_FILENAME_LINE_RE.match(line)
        if m:
            return " ".join(m.group(1).strip().lower().split())
    return ""


def _is_final_master(exp: TrackEntry) -> bool:
    """Return True for the master that was released, not an earlier one it replaced."""
    return (exp.track_type or "").strip().lower() == "master" and bool(
        _FINAL_MASTER_RE.search(_lead_description_sentence(exp.notes))
    )


def _is_lossless_final_master(exp: TrackEntry) -> bool:
    """Return True if this export may replace a local rip of its Released song."""
    return (
        _is_final_master(exp)
        and exp.available_length in _WHOLE_SONG_LABELS
        and (exp.quality or "").strip().lower() == "lossless"
    )


def _export_quality_rank(
    exp: TrackEntry, rel: TrackEntry
) -> tuple[int, int, int, int, int, float]:
    """Rank competing Unreleased OG/Master exports targeting the same Released row."""
    is_final = 1 if _is_final_master(exp) else 0
    is_master = 2 if (exp.track_type or "").strip().lower() == "master" else 1
    is_full = 1 if (exp.available_length or "").strip().lower() in {"og file", "full"} else 0
    is_lossless = 1 if (exp.quality or "").strip().lower() == "lossless" else 0
    exp_og = _extract_og_filename(exp.notes)
    rel_og = _extract_og_filename(rel.notes)
    og_match = 1 if (exp_og and rel_og and exp_og == rel_og) else 0
    exp_dur = parse_track_length_sec(exp.track_length or "")
    rel_dur = parse_track_length_sec(rel.track_length or "")
    dur_closeness = -abs(exp_dur - rel_dur) if (exp_dur and rel_dur) else 0.0
    return (is_full, is_master, is_final, is_lossless, og_match, dur_closeness)


def _promote_export_entry(exp: TrackEntry, rel: TrackEntry, rel_gid: str) -> TrackEntry:
    return TrackEntry(
        source_key=exp.source_key,
        sheet_row=rel.sheet_row,
        era=rel.era,
        name=rel.name,
        full_name_cell=rel.full_name_cell,
        notes=rel.notes,
        track_length=rel.track_length,
        file_date=rel.file_date,
        first_preview="",
        leak_date=rel.leak_date,
        og_file_leak_date="N/A",
        track_type=rel.track_type,
        available_length="Released",
        quality=rel.quality,
        primary_url=exp.primary_url,
        sheet_tab="Released",
        sheet_gid=rel_gid,
        recording_era=rel.recording_era,
        group_key=released_song_key(rel.era, rel.name, rel.track_type),
        link_index=1,
        link_count=1,
        fallback_urls=list(exp.fallback_urls),
        all_urls=list(dict.fromkeys([*exp.all_urls, *rel.all_urls])),
    )


def _collect_best_exports_detailed(
    exports: list[TrackEntry],
    all_rel_rows: list[TrackEntry],
    rel_gid: str,
    matched_group_keys: dict[str, str] | None = None,
) -> tuple[dict[int, TrackEntry], list[TrackEntry], set[int]]:
    best_by_row: dict[int, tuple[tuple[int, int, int, int, int, float], TrackEntry]] = {}
    master_rows: set[int] = set()
    unmatched: list[TrackEntry] = []
    prepared = PreparedReleasedIndex(all_rel_rows)
    for exp in exports:
        m = match_export_to_released(
            exp.full_name_cell or exp.name,
            exp.notes,
            exp.era,
            all_rel_rows,
            entry_track_length=exp.track_length or "",
            prepared=prepared,
        )
        if m is None:
            unmatched.append(exp)
            continue
        if matched_group_keys is not None:
            matched_group_keys[exp.source_key] = released_song_key(m.era, m.name, m.track_type)
        avail_low = (exp.available_length or "").strip().lower()
        if avail_low in {"partial", "snippet"}:
            continue
        rank = _export_quality_rank(exp, m)
        prev = best_by_row.get(m.sheet_row)
        if prev is None or rank > prev[0]:
            best_by_row[m.sheet_row] = (rank, _promote_export_entry(exp, m, rel_gid))
            is_full_master = (
                (exp.track_type or "").strip().lower() == "master"
                and avail_low in {"og file", "full"}
            )
            if is_full_master:
                master_rows.add(m.sheet_row)
            else:
                master_rows.discard(m.sheet_row)
    return {row: entry for row, (_, entry) in best_by_row.items()}, unmatched, master_rows


def _collect_best_exports(
    exports: list[TrackEntry],
    all_rel_rows: list[TrackEntry],
    rel_gid: str,
) -> tuple[dict[int, TrackEntry], list[TrackEntry]]:
    best_by_row, unmatched, _ = _collect_best_exports_detailed(exports, all_rel_rows, rel_gid)
    return best_by_row, unmatched


def _update_tagged_keys(tagged_keys: set[str], entries: list[TrackEntry]) -> set[str]:
    """Add files listed as Tagged now, and drop any the tracker relabelled without a new link."""
    keys = tagged_keys | {e.source_key for e in entries if e.available_length == "Tagged"}
    rows_with_new_link = {e.sheet_row for e in entries if e.source_key not in keys}
    return keys - {
        e.source_key
        for e in entries
        if e.available_length != "Tagged" and e.sheet_row not in rows_with_new_link
    }


def _indexed_untagged_rows(
    entries: list[TrackEntry], tagged_keys: set[str], statuses: dict[str, str]
) -> set[int]:
    """Return sheet rows with a whole song indexed that isn't the tagged file."""
    return {
        e.sheet_row
        for e in entries
        if e.available_length in _WHOLE_SONG_LABELS
        and e.source_key not in tagged_keys
        and statuses.get(e.source_key) == "indexed"
    }


def _file_is_replaced(
    source_key: str, name: str, era: str, entries: list[TrackEntry], untagged_rows: set[int]
) -> bool:
    """Return True if the song this file belongs to now has a whole, untagged file indexed."""
    rows = {e.sheet_row for e in entries if e.source_key == source_key}
    if not rows:
        # Its link was swapped out. Untitled "???" songs can't be told apart by name.
        if not _norm_clean_title(name):
            return False
        song = (_clean_plain_text(name), _clean_plain_text(era))
        rows = {
            e.sheet_row
            for e in entries
            if (_clean_plain_text(e.name), _clean_plain_text(e.era)) == song
        }
    return len(rows) == 1 and rows <= untagged_rows


async def sync_sheet(
    *,
    db_path: Path | str | None = None,
    sheet_id: str | None = None,
    gid: str | None = None,
    tab: str = "unreleased",
    categories: frozenset[str] | None = None,
    include_ytdlp: bool = True,
    limit: int | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    retry_failed: bool = False,
    force: bool = False,
    prefer_raw: bool = False,
    keep_audio_dir: Path | None = None,
    prune_stale: bool = True,
    count_missing: bool = True,
    rebuild_index: bool = True,
    show_progress: bool = True,
    console: Console | None = None,
    db: FingerprintDB | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: asyncio.Event | None = None,
    use_cache: bool = True,
) -> SyncSummary:
    """Sync Unreleased and/or Released sheet tabs into SQLite + fast mmap index.

    With count_missing=False, clips the tracker no longer lists are neither removed nor counted
    as missing, so syncs that run close together can't remove a clip during a brief edit.
    """
    resolved_db = get_db_path(db_path)
    resolved_sheet_id = get_sheet_id(sheet_id)
    resolved_gid = get_sheet_gid(gid)
    out_console = console or Console()

    def _emit(payload: dict[str, Any]) -> None:
        if progress_cb is not None:
            try:
                progress_cb(payload)
            except Exception:
                pass

    norm_tab = tab.strip().lower()
    if norm_tab not in {"unreleased", "released", "all"}:
        raise ValueError("tab must be one of: unreleased, released, all")

    _emit({"phase": "fetching", "processed": 0, "total": 0})
    parse_parts: list[SheetParseResult] = []
    unrel_parsed: SheetParseResult | None = None
    rel_parsed: SheetParseResult | None = None
    all_rel_rows: list[TrackEntry] = []
    best_export_by_row: dict[int, TrackEntry] = {}
    best_master_rows: set[int] = set()
    export_released_keys: dict[str, str] = {}
    rip_replacement_keys: set[str] = set()
    rel_gid = RELEASED_SHEET_GID if norm_tab == "all" or gid is None else resolved_gid

    if norm_tab == "all":
        unrel_parsed, rel_parsed = await asyncio.gather(
            fetch_unreleased_tracks(
                resolved_sheet_id,
                resolved_gid,
                allowed_lengths=categories,
                exclude_released_exports=True,
                include_ytdlp=include_ytdlp,
                use_cache=use_cache,
            ),
            fetch_released_tracks(
                resolved_sheet_id,
                rel_gid,
                include_ytdlp=include_ytdlp,
                use_cache=use_cache,
            ),
        )
        all_rel_rows = await fetch_all_released_yeat_rows(
            resolved_sheet_id, rel_gid, use_cache=use_cache
        )
    elif norm_tab == "released":
        rel_parsed, unrel_parsed = await asyncio.gather(
            fetch_released_tracks(
                resolved_sheet_id,
                rel_gid,
                include_ytdlp=include_ytdlp,
                use_cache=use_cache,
            ),
            fetch_unreleased_tracks(
                resolved_sheet_id,
                resolved_gid,
                exclude_released_exports=True,
                include_ytdlp=False,
                use_cache=use_cache,
            ),
        )
        all_rel_rows = await fetch_all_released_yeat_rows(
            resolved_sheet_id, rel_gid, use_cache=use_cache
        )
    else:
        unrel_parsed = await fetch_unreleased_tracks(
            resolved_sheet_id,
            resolved_gid,
            allowed_lengths=categories,
            exclude_released_exports=True,
            include_ytdlp=include_ytdlp,
            use_cache=use_cache,
        )
        if unrel_parsed.released_exports:
            all_rel_rows = await fetch_all_released_yeat_rows(
                resolved_sheet_id, rel_gid, use_cache=use_cache
            )

    if unrel_parsed is not None and unrel_parsed.released_exports:
        best_export_by_row, unmatched_exports, best_master_rows = _collect_best_exports_detailed(
            unrel_parsed.released_exports, all_rel_rows, rel_gid, export_released_keys
        )
        rip_replacement_keys = {
            e.source_key for e in unrel_parsed.released_exports if _is_lossless_final_master(e)
        }
        # Keep unmatched exports in Unreleased so they are never lost or falsely pruned.
        if norm_tab in {"unreleased", "all"} and unmatched_exports:
            unrel_parsed.entries.extend(unmatched_exports)

    if unrel_parsed is not None and norm_tab in {"unreleased", "all"}:
        parse_parts.append(unrel_parsed)

    if rel_parsed is not None and norm_tab in {"released", "all"}:
        if best_export_by_row:
            upgraded_entries: list[TrackEntry] = []
            seen_rel_rows: set[int] = set()
            for e in rel_parsed.entries:
                if e.sheet_row in best_export_by_row and (
                    e.source_key.startswith("ytdlp:") or e.sheet_row in best_master_rows
                ):
                    if e.sheet_row not in seen_rel_rows:
                        upgraded_entries.append(best_export_by_row[e.sheet_row])
                        seen_rel_rows.add(e.sheet_row)
                else:
                    upgraded_entries.append(e)
                    seen_rel_rows.add(e.sheet_row)
            for row_num, exp_entry in best_export_by_row.items():
                if row_num not in seen_rel_rows:
                    upgraded_entries.append(exp_entry)
                    seen_rel_rows.add(row_num)
            rel_parsed.entries = upgraded_entries
        parse_parts.append(rel_parsed)
    parsed = _merge_parse_results(parse_parts)

    # For multi-mirror Released rows (and promoted single-song exports), prefer
    # the lossless / OG Filename pillows.su mirror before indexing or deduping.
    preferred_mirror_rows: set[int] = set()
    multi_mirror_rel: list[TrackEntry] = []
    if norm_tab in {"released", "all"}:
        for e in parsed.entries:
            if e.sheet_tab != "Released":
                continue
            pids = list(
                dict.fromkeys(
                    pid for u in e.all_urls if (pid := extract_pillows_id(u)) is not None
                )
            )
            if len(pids) >= 2:
                multi_mirror_rel.append(e)
    if multi_mirror_rel:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=12.0, http2=False
        ) as probe_client:
            reordered_list = await asyncio.gather(
                *(
                    select_best_pillows_urls(
                        e.all_urls,
                        notes=e.notes,
                        track_length=e.track_length,
                        quality=e.quality,
                        client=probe_client,
                    )
                    for e in multi_mirror_rel
                )
            )
        for e, reordered in zip(multi_mirror_rel, reordered_list):
            rpids = list(
                dict.fromkeys(
                    pid for u in reordered if (pid := extract_pillows_id(u)) is not None
                )
            )
            if not rpids:
                continue
            best_pid = rpids[0]
            imgur_urls = [
                f"https://imgur.gg/f/{code}"
                for u in reordered
                if (code := extract_imgur_code(u)) is not None
            ]
            e.source_key = f"pillows:{best_pid}"
            e.primary_url = f"https://pillows.su/f/{best_pid}"
            e.all_urls = reordered
            e.fallback_urls = [
                *[f"https://pillows.su/f/{pid}" for pid in rpids[1:]],
                *dict.fromkeys(imgur_urls),
            ]
            if best_pid in _PILLOWS_META_CACHE:
                preferred_mirror_rows.add(e.sheet_row)

    active_released_rows: set[int] = (
        {r.sheet_row for r in all_rel_rows}
        if all_rel_rows
        else {e.sheet_row for e in parsed.entries if e.sheet_tab == "Released"}
    )
    active_released_group_keys: set[str] = (
        {released_song_key(r.era, r.name, r.track_type) for r in all_rel_rows}
        if all_rel_rows
        else {
            e.group_key
            for e in parsed.entries
            if e.sheet_tab == "Released" and e.group_key
        }
    )

    owns_db = db is None
    if db is None:
        db = FingerprintDB(resolved_db)
    was_cancelled = False
    orphaned_ids: set[int] = set()
    try:
        # Refresh drifted sheet_row numbers & stable group_keys on existing Released rows
        # using row-independent identity (URLs -> (era, name+ver, type) -> (era, name+ver) -> fallbacks).
        if norm_tab in {"released", "all"} and all_rel_rows:
            def _norm_url(u: str) -> str:
                return (u or "").strip().rstrip("/").lower()

            url_counts: dict[str, int] = {}
            url_entry: dict[str, TrackEntry] = {}
            t2_counts: dict[tuple[str, str, str], int] = {}
            t2_entry: dict[tuple[str, str, str], TrackEntry] = {}
            t3_counts: dict[tuple[str, str], int] = {}
            t3_entry: dict[tuple[str, str], TrackEntry] = {}
            t4_len_counts: dict[tuple[str, str], int] = {}
            t4_len_entry: dict[tuple[str, str], TrackEntry] = {}
            t4_base_counts: dict[tuple[str, str], int] = {}
            t4_base_entry: dict[tuple[str, str], TrackEntry] = {}

            for r in all_rel_rows:
                for u in r.all_urls:
                    nu = _norm_url(u)
                    if nu:
                        url_counts[nu] = url_counts.get(nu, 0) + 1
                        url_entry[nu] = r
                k2 = (_clean_plain_text(r.era), _clean_plain_text(r.name), _clean_plain_text(r.track_type))
                t2_counts[k2] = t2_counts.get(k2, 0) + 1
                t2_entry[k2] = r
                k3 = (_clean_plain_text(r.era), _clean_plain_text(r.name))
                t3_counts[k3] = t3_counts.get(k3, 0) + 1
                t3_entry[k3] = r
                tlen = (r.track_length or "").strip()
                if tlen:
                    k4l = (_clean_plain_text(r.name), tlen)
                    t4_len_counts[k4l] = t4_len_counts.get(k4l, 0) + 1
                    t4_len_entry[k4l] = r
                k4b = (_norm_clean_title(r.era), _norm_clean_title(r.name))
                t4_base_counts[k4b] = t4_base_counts.get(k4b, 0) + 1
                t4_base_entry[k4b] = r

            unique_by_url = {k: v for k, v in url_entry.items() if url_counts.get(k) == 1}
            unique_t2 = {k: v for k, v in t2_entry.items() if t2_counts.get(k) == 1}
            unique_t3 = {k: v for k, v in t3_entry.items() if t3_counts.get(k) == 1}
            unique_t4_len = {k: v for k, v in t4_len_entry.items() if t4_len_counts.get(k) == 1}
            unique_t4_base = {k: v for k, v in t4_base_entry.items() if t4_base_counts.get(k) == 1}

            rel_by_source_key: dict[str, TrackEntry] = {}
            rel_by_row = {r.sheet_row: r for r in all_rel_rows}
            for e in parsed.entries:
                if e.sheet_tab == "Released" and e.sheet_row in rel_by_row:
                    rel_by_source_key[e.source_key] = rel_by_row[e.sheet_row]

            with db._lock:
                rel_db_rows = db.conn.execute(
                    "SELECT id, source_key, sheet_row, era, COALESCE(recording_era, '') AS recording_era, "
                    "name, full_name_cell, notes, track_length, track_type, quality, group_key, all_urls_json "
                    "FROM tracks WHERE status = 'indexed' AND sheet_tab = 'Released'"
                ).fetchall()
                drift_updates: list[tuple[int, str, str, str, str, str, str, str, str, str, str, int]] = []
                db_group_keys = {dr["group_key"] for dr in rel_db_rows}
                for dr in rel_db_rows:
                    cur_srow = int(dr["sheet_row"] or 0)
                    cur_gk = dr["group_key"] or ""
                    try:
                        db_urls = json.loads(dr["all_urls_json"] or "[]")
                        if not isinstance(db_urls, list):
                            db_urls = []
                    except json.JSONDecodeError:
                        db_urls = []

                    target = rel_by_source_key.get(dr["source_key"])
                    if target is None:
                        k2 = (
                            _clean_plain_text(dr["era"] or ""),
                            _clean_plain_text(dr["name"] or ""),
                            _clean_plain_text(dr["track_type"] or ""),
                        )
                        target = unique_t2.get(k2)
                    if target is None and db_urls:
                        for u in db_urls:
                            hit = unique_by_url.get(_norm_url(str(u)))
                            if hit is None:
                                continue
                            # Songs can share a link, so don't take over one with its own audio.
                            hit_gk = released_song_key(hit.era, hit.name, hit.track_type)
                            if hit_gk == cur_gk or hit_gk not in db_group_keys:
                                target = hit
                                break
                    if target is None:
                        k3 = (
                            _clean_plain_text(dr["era"] or ""),
                            _clean_plain_text(dr["name"] or ""),
                        )
                        target = unique_t3.get(k3)
                    if target is None:
                        tlen = (dr["track_length"] or "").strip()
                        if tlen:
                            target = unique_t4_len.get((_clean_plain_text(dr["name"] or ""), tlen))
                    if target is None:
                        k4b = (
                            _norm_clean_title(dr["era"] or ""),
                            _norm_clean_title(dr["name"] or ""),
                        )
                        target = unique_t4_base.get(k4b)
                        if target is not None:
                            old_ver = _extract_version_num(dr["name"] or "")
                            new_ver = _extract_version_num(target.name)
                            if old_ver and new_ver and old_ver != new_ver:
                                target = None

                    if target is None:
                        # The song may be listed twice, which makes every lookup above ambiguous.
                        target = next(
                            (
                                r
                                for r in all_rel_rows
                                if released_song_key(r.era, r.name, r.track_type) == cur_gk
                            ),
                            None,
                        )
                    if target is None:
                        # Its row number now belongs to another song: free it, or that song
                        # is treated as already indexed forever.
                        if cur_srow in rel_by_row:
                            orphaned_ids.add(int(dr["id"]))
                        continue
                    new_gk = released_song_key(target.era, target.name, target.track_type)
                    if (
                        target.sheet_row != cur_srow
                        or new_gk != cur_gk
                        or (dr["name"] or "") != target.name
                        or (dr["era"] or "") != target.era
                        or (dr["recording_era"] or "") != target.recording_era
                        or (dr["full_name_cell"] or "") != target.full_name_cell
                        or (dr["notes"] or "") != target.notes
                        or (dr["track_length"] or "") != target.track_length
                        or (dr["track_type"] or "") != target.track_type
                        or (dr["quality"] or "") != target.quality
                    ):
                        merged_urls = list(dict.fromkeys([*db_urls, *target.all_urls]))
                        drift_updates.append(
                            (
                                target.sheet_row,
                                new_gk,
                                target.era,
                                target.recording_era,
                                target.name,
                                target.full_name_cell,
                                target.notes,
                                target.track_length,
                                target.track_type,
                                target.quality,
                                json.dumps(merged_urls, ensure_ascii=False),
                                int(dr["id"]),
                            )
                        )
                if orphaned_ids:
                    with db.conn:
                        db.conn.executemany(
                            "UPDATE tracks SET sheet_row = 0 WHERE id = ?",
                            [(tid,) for tid in orphaned_ids],
                        )
                        db._write_gen += 1
                if drift_updates:
                    with db.conn:
                        db.conn.executemany(
                            "UPDATE tracks SET sheet_row = ?, group_key = ?, era = ?, recording_era = ?, name = ?, "
                            "full_name_cell = ?, notes = ?, track_length = ?, track_type = ?, "
                            "quality = ?, all_urls_json = ? WHERE id = ?",
                            drift_updates,
                        )
                        db._write_gen += 1

        existing = db.get_existing_statuses()

        # Remember tagged files, since a row that gets an untagged file is relabelled as a whole.
        unreleased_entries = [e for e in parsed.entries if e.sheet_tab == "Unreleased"]
        tagged_keys: set[str] = set()
        if norm_tab in {"unreleased", "all"}:
            tagged_keys = _update_tagged_keys(db.get_tagged_keys(), unreleased_entries)
            db.set_tagged_keys(tagged_keys)
            # Don't download a tagged file again while an untagged one is indexed.
            untagged_rows = _indexed_untagged_rows(unreleased_entries, tagged_keys, existing)
            replaced = {
                e.source_key
                for e in unreleased_entries
                if e.sheet_row in untagged_rows and e.source_key in tagged_keys
            }
            if replaced:
                parsed.entries = [e for e in parsed.entries if e.source_key not in replaced]
                kept_by_row: dict[int, list[TrackEntry]] = {}
                for e in unreleased_entries:
                    if e.sheet_row in untagged_rows and e.source_key not in replaced:
                        kept_by_row.setdefault(e.sheet_row, []).append(e)
                for kept in kept_by_row.values():
                    for idx, e in enumerate(kept, start=1):
                        e.link_index, e.link_count = idx, len(kept)

        indexed_released_sources = (
            db.get_indexed_released_sources()
            if norm_tab in {"released", "all"}
            else {}
        )
        indexed_released_keys = (
            db.get_indexed_released_source_keys()
            if norm_tab in {"released", "all"}
            else {}
        )
        all_live_direct_keys: set[str] = set()
        if norm_tab in {"released", "all"}:
            def _add_direct_keys_from_urls(urls: list[str]) -> None:
                for u in urls:
                    pid = extract_pillows_id(u)
                    if pid:
                        all_live_direct_keys.add(f"pillows:{pid}")
                    code = extract_imgur_code(u)
                    if code:
                        all_live_direct_keys.add(f"imgur:{code}")

            for r in all_rel_rows:
                _add_direct_keys_from_urls(r.all_urls)
            if unrel_parsed is not None:
                for e in unrel_parsed.entries:
                    if e.source_key.startswith(("pillows:", "imgur:")):
                        all_live_direct_keys.add(e.source_key)
                    _add_direct_keys_from_urls(e.all_urls)
                for e in unrel_parsed.released_exports:
                    if e.source_key.startswith(("pillows:", "imgur:")):
                        all_live_direct_keys.add(e.source_key)
                    _add_direct_keys_from_urls(e.all_urls)

        to_process: list[TrackEntry] = []
        metadata_to_refresh: list[TrackEntry] = []
        already_indexed = 0
        skipped_prev_failed = 0
        unready_norm_names: set[str] = set()

        for entry in parsed.entries:
            status = existing.get(entry.source_key)
            if status == "indexed" and not force:
                metadata_to_refresh.append(entry)
                already_indexed += 1
                continue
            if (
                entry.sheet_tab == "Released"
                and entry.sheet_row in indexed_released_sources
                and not force
            ):
                cur_src = indexed_released_sources[entry.sheet_row]
                # Upgrade compressed ytdlp/YT rips or replaced direct audio links when a new OG/Master file appears.
                cur_keys = indexed_released_keys.get(entry.sheet_row, set())
                replaced_direct_link = (
                    cur_src in {"pillows_get", "pillows_download", "imgur_gg"}
                    and bool(cur_keys)
                    and not any(k in all_live_direct_keys for k in cur_keys)
                )
                superseded_by_master = (
                    cur_src in {"pillows_get", "pillows_download", "imgur_gg"}
                    and entry.sheet_row in best_master_rows
                    and entry.source_key == best_export_by_row[entry.sheet_row].source_key
                    and entry.source_key not in cur_keys
                )
                upgraded_preferred_mirror = (
                    cur_src in {"pillows_get", "pillows_download", "imgur_gg"}
                    and entry.sheet_row in preferred_mirror_rows
                    and entry.source_key not in cur_keys
                )
                replaces_local_rip = (
                    cur_src == "local_rip" and entry.source_key in rip_replacement_keys
                )
                can_upgrade_to_direct = (
                    entry.source_key.startswith(("pillows:", "imgur:"))
                    and (
                        cur_src in {"ytdlp", "ytdlp_yt_fallback"}
                        or replaced_direct_link
                        or superseded_by_master
                        or upgraded_preferred_mirror
                        or replaces_local_rip
                    )
                )
                if not can_upgrade_to_direct:
                    already_indexed += 1
                    continue
            if status == "failed" and not retry_failed and not force:
                skipped_prev_failed += 1
                norm_n = _norm_clean_title(entry.name)
                if norm_n:
                    unready_norm_names.add(norm_n)
                continue
            to_process.append(entry)

        if metadata_to_refresh:
            db.upsert_tracks_metadata_bulk(metadata_to_refresh)

        if limit is not None and limit >= 0:
            to_process = to_process[:limit]

        newly_indexed = 0
        failed = 0
        total_landmarks_added = 0
        pruned_stale = 0
        newly_indexed_tracks: list[dict[str, Any]] = []
        pruned_stale_tracks: list[dict[str, Any]] = []

        _emit(
            {
                "phase": "indexing",
                "processed": 0,
                "total": len(to_process),
                "already_indexed": already_indexed,
                "newly_indexed": 0,
                "failed": 0,
                "current_name": "",
            }
        )

        if to_process:
            sem = asyncio.Semaphore(max(1, concurrency))
            limits = httpx.Limits(
                max_connections=max(4, concurrency * 2),
                max_keepalive_connections=max(2, concurrency),
            )
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(60.0, connect=15.0),
                limits=limits,
                http2=False,
            ) as client:
                tasks = [
                    asyncio.create_task(
                        _process_one(entry, client, sem, keep_audio_dir, prefer_raw)
                    )
                    for entry in to_process
                ]

                progress = Progress(
                    SpinnerColumn(),
                    TextColumn("[progress.description]{task.description}"),
                    BarColumn(),
                    MofNCompleteColumn(),
                    TimeElapsedColumn(),
                    console=out_console,
                    disable=not show_progress,
                )
                done_count = 0
                try:
                    with progress:
                        p_task = progress.add_task(
                            f"Indexing ({norm_tab}) tracks", total=len(tasks)
                        )
                        for fut in asyncio.as_completed(tasks):
                            if cancel_event is not None and cancel_event.is_set():
                                was_cancelled = True
                                break
                            entry, src_used, dur_sec, landmarks, err = await fut
                            rips = []
                            if (
                                err is None
                                and entry.sheet_tab == "Released"
                                and entry.source_key in rip_replacement_keys
                            ):
                                rips = db.get_local_rips(entry.group_key, entry.sheet_row)
                                rip_dur = max((r["duration_sec"] or 0.0 for r in rips), default=0.0)
                                if rip_dur and abs(dur_sec - rip_dur) > _RIP_LENGTH_TOLERANCE_SEC:
                                    err = (
                                        f"Kept the local rip: the master is {dur_sec:.0f}s long "
                                        f"and the rip {rip_dur:.0f}s"
                                    )
                            if (
                                err is None
                                and src_used is not None
                                and landmarks is not None
                            ):
                                added = db.upsert_indexed_track(
                                    entry, src_used, dur_sec, landmarks
                                )
                                newly_indexed += 1
                                total_landmarks_added += added
                                if rips:
                                    # Before the dedupe below, which would keep the rip instead.
                                    db.delete_tracks_bulk({int(r["id"]) for r in rips})
                                    pruned_stale += len(rips)
                                    pruned_stale_tracks.extend(
                                        {
                                            "source_key": r["source_key"],
                                            "name": r["name"],
                                            "era": r["era"] or "",
                                            "sheet_tab": "Released",
                                            "available_length": "Released",
                                        }
                                        for r in rips
                                    )
                                newly_indexed_tracks.append(
                                    {
                                        "source_key": entry.source_key,
                                        "name": entry.name,
                                        "era": entry.era,
                                        "sheet_tab": entry.sheet_tab,
                                        "sheet_row": entry.sheet_row,
                                        "available_length": entry.available_length,
                                        "quality": entry.quality,
                                        "primary_url": entry.primary_url,
                                    }
                                )
                            else:
                                db.mark_track_failed(entry, err or "Unknown error")
                                failed += 1
                                norm_n = _norm_clean_title(entry.name)
                                if norm_n:
                                    unready_norm_names.add(norm_n)
                            done_count += 1
                            progress.advance(p_task)
                            _emit(
                                {
                                    "phase": "indexing",
                                    "processed": done_count,
                                    "total": len(to_process),
                                    "already_indexed": already_indexed,
                                    "newly_indexed": newly_indexed,
                                    "failed": failed,
                                    "current_name": entry.name,
                                }
                            )
                        if was_cancelled:
                            for t in tasks:
                                if not t.done():
                                    t.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                except (KeyboardInterrupt, asyncio.CancelledError):
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

        # Deduplicate Released rows if multiple mirrors ever shared one sheet_row
        if not was_cancelled and norm_tab in {"released", "all"}:
            active_rel_keys = {
                e.source_key for e in parsed.entries if e.sheet_tab == "Released"
            }
            pruned_stale += db.dedupe_released_rows(active_source_keys=active_rel_keys)

        # Persist Unreleased Col K/E cell notes (audio properties & file timestamps)
        if not was_cancelled and norm_tab in {"unreleased", "all"}:
            try:
                cell_notes = await fetch_unreleased_cell_notes(
                    resolved_sheet_id, resolved_gid, use_cache=use_cache
                )
                db.set_unreleased_cell_notes(cell_notes)
            except Exception as exc:
                out_console.print(
                    f"[yellow]Warning:[/yellow] Could not refresh Unreleased cell notes: {exc}"
                )

        # Auto-prune stale/replaced clips (e.g. old snippets once full CDQ is indexed). Only a
        # complete sync can tell that a clip is gone, and only two in a row delete it.
        is_complete = (
            prune_stale
            and not was_cancelled
            and limit is None
            and categories is None
            and include_ytdlp
        )
        synced_tabs: list[str] = []
        if norm_tab in {"unreleased", "all"}:
            synced_tabs.append("Unreleased")
        if norm_tab in {"released", "all"}:
            synced_tabs.append("Released")

        # Once the song's OG File or Full file is indexed, its tagged file goes, and so do snippets
        # and partials the tracker dropped. Unlike a clip that is just missing, there is proof they
        # were replaced, so this doesn't wait for a second sync.
        if is_complete and "Unreleased" in synced_tabs:
            listed_keys = {e.source_key for e in unreleased_entries}
            untagged_rows = _indexed_untagged_rows(
                unreleased_entries, tagged_keys, db.get_existing_statuses()
            )
            with db._lock:
                indexed_rows = db.conn.execute(
                    "SELECT id, source_key, name, era, available_length, download_source FROM tracks "
                    "WHERE status = 'indexed' AND sheet_tab = 'Unreleased'"
                ).fetchall()
            replaced_ids: set[int] = set()
            for r in indexed_rows:
                is_tagged = r["source_key"] in tagged_keys
                is_dropped_clip = (
                    r["available_length"] in _CLIP_LABELS and r["source_key"] not in listed_keys
                )
                if (
                    not (is_tagged or is_dropped_clip)
                    or r["source_key"] in export_released_keys
                    or (r["download_source"] or "") in {"local_rip", "ytdlp_yt_fallback"}
                    or not _file_is_replaced(
                        r["source_key"], r["name"], r["era"] or "", unreleased_entries, untagged_rows
                    )
                ):
                    continue
                replaced_ids.add(int(r["id"]))
                pruned_stale_tracks.append(
                    {
                        "source_key": r["source_key"],
                        "name": r["name"],
                        "era": r["era"] or "",
                        "sheet_tab": "Unreleased",
                        "available_length": "Tagged" if is_tagged else r["available_length"],
                    }
                )
            if replaced_ids:
                db.delete_tracks_bulk(replaced_ids)
                pruned_stale += len(replaced_ids)

        with db._lock:
            indexed_released_groups = {
                str(r[0])
                for r in db.conn.execute(
                    "SELECT group_key FROM tracks "
                    "WHERE status = 'indexed' AND sheet_tab = 'Released' AND group_key IS NOT NULL"
                ).fetchall()
            }

        stale_ids: set[int] = set()
        for tab_name in synced_tabs:
            active_keys = {
                e.source_key for e in parsed.entries if e.sheet_tab == tab_name
            }
            with db._lock:
                existing_rows = db.conn.execute(
                    "SELECT id, sheet_row, group_key, source_key, name, era, sheet_tab, available_length, download_source "
                    "FROM tracks WHERE status = 'indexed' AND sheet_tab = ?",
                    (tab_name,),
                ).fetchall()
            missing: dict[str, Any] = {}
            for r in existing_rows:
                if (r["download_source"] or "") in {"local_rip", "ytdlp_yt_fallback"}:
                    continue
                if r["source_key"] in active_keys:
                    continue
                # An export is only redundant once its Released song has audio of its own.
                exp_gk = export_released_keys.get(r["source_key"])
                if exp_gk is not None and exp_gk not in indexed_released_groups:
                    continue
                if tab_name == "Released" and (
                    int(r["sheet_row"] or 0) in active_released_rows
                    or (r["group_key"] or "") in active_released_group_keys
                ):
                    continue
                if _norm_clean_title(r["name"] or "") in unready_norm_names:
                    continue
                missing[r["source_key"]] = r

            # Safety floor against empty/truncated CSV responses
            active_count = (
                max(len(active_keys), len(active_released_rows))
                if tab_name == "Released"
                else len(active_keys)
            )
            below_floor = active_count < max(1, int(_PRUNE_SAFETY_FLOOR * len(existing_rows)))
            can_count = is_complete and count_missing
            if can_count and below_floor and missing:
                logger.warning(
                    "Did not remove %d %s clip(s) missing from the tracker: it only lists %d "
                    "entries for %d indexed clips, below the %.0f%% safety floor.",
                    len(missing),
                    tab_name,
                    active_count,
                    len(existing_rows),
                    _PRUNE_SAFETY_FLOOR * 100,
                )
            missing_before = db.get_missing_once(tab_name)
            missing_again = missing_before & missing.keys()
            if can_count and not below_floor:
                missing_once = missing.keys() - missing_again
            else:
                # Proves nothing about missing clips, but any clip it did find is back.
                missing_once, missing_again = missing_again, set()
            if missing_once != missing_before:
                db.set_missing_once(tab_name, missing_once)
            for key in sorted(missing_again):
                r = missing[key]
                stale_ids.add(int(r["id"]))
                pruned_stale_tracks.append(
                    {
                        "source_key": r["source_key"],
                        "name": r["name"],
                        "era": r["era"] or "",
                        "sheet_tab": r["sheet_tab"] or tab_name,
                        "available_length": r["available_length"] or "",
                    }
                )

        if stale_ids:
            db.delete_tracks_bulk(stale_ids)
            pruned_stale += len(stale_ids)

        if not was_cancelled:
            db.set_sync_meta("last_sync_at", datetime.now(timezone.utc).isoformat())
        db.set_sync_meta("sheet_id", resolved_sheet_id)
        db.set_sync_meta("sheet_gid", resolved_gid)
        db.set_sync_meta("excluded_non_yeat", str(len(parsed.excluded_non_yeat)))
        db.set_sync_meta("skipped_no_link", str(len(parsed.skipped_no_link)))

        if rebuild_index and (
            newly_indexed > 0 or pruned_stale > 0 or not db.has_fast_index()
        ):
            _emit(
                {
                    "phase": "rebuilding",
                    "processed": len(to_process) if not was_cancelled else newly_indexed + failed,
                    "total": len(to_process),
                    "already_indexed": already_indexed,
                    "newly_indexed": newly_indexed,
                    "failed": failed,
                    "pruned_stale": pruned_stale,
                    "current_name": "",
                }
            )
            await asyncio.to_thread(db.build_fast_index)
    finally:
        if owns_db:
            db.close()

    _emit(
        {
            "phase": "cancelled" if was_cancelled else "done",
            "processed": len(to_process) if not was_cancelled else newly_indexed + failed,
            "total": len(to_process),
            "already_indexed": already_indexed,
            "newly_indexed": newly_indexed,
            "failed": failed,
            "pruned_stale": pruned_stale,
            "current_name": "",
        }
    )

    return SyncSummary(
        total_matching_length=parsed.total_matching_length,
        excluded_non_yeat=len(parsed.excluded_non_yeat),
        skipped_no_link=len(parsed.skipped_no_link),
        already_indexed=already_indexed,
        newly_indexed=newly_indexed,
        failed=failed,
        skipped_previous_failures=skipped_prev_failed,
        total_landmarks_added=total_landmarks_added,
        pruned_stale=pruned_stale,
        newly_indexed_tracks=newly_indexed_tracks,
        pruned_stale_tracks=pruned_stale_tracks,
        cancelled=was_cancelled,
    )


@dataclass(slots=True)
class UpgradeSummary:
    """Summary counts produced by upgrade_released_previews."""

    candidates: int
    upgraded_previews: int
    rescued_failed: int
    no_match: int
    errors: int
    landmarks_added: int
    sample_matches: list[dict[str, Any]] = field(default_factory=list)
    rescued_unlinked: int = 0


async def upgrade_released_previews(
    *,
    db_path: Path | str | None = None,
    sheet_id: str | None = None,
    concurrency: int = 4,
    limit: int | None = None,
    include_failed: bool = True,
    include_unlinked: bool = False,
    dry_run: bool = False,
    show_progress: bool = True,
    console: Console | None = None,
) -> UpgradeSummary:
    """Replace 30s Released SoundCloud previews / dead links via guarded YouTube Official Audio."""
    resolved_db = get_db_path(db_path)
    out_console = console or Console()

    db = FingerprintDB(resolved_db)
    try:
        with db._lock:
            sql = (
                "SELECT id, sheet_row, era, name, full_name_cell, track_length, "
                "group_key, status, download_source, duration_sec, all_urls_json "
                "FROM tracks WHERE sheet_tab = 'Released' AND ("
                "(status = 'indexed' AND download_source = 'ytdlp' AND duration_sec <= 35.0)"
            )
            if include_failed:
                sql += " OR status = 'failed'"
            sql += ") ORDER BY CASE WHEN status = 'indexed' THEN 0 ELSE 1 END, sheet_row"
            rows = db.conn.execute(sql).fetchall()
            indexed_gkeys = {
                str(r["group_key"] or "")
                for r in db.conn.execute(
                    "SELECT group_key FROM tracks WHERE sheet_tab = 'Released' AND status = 'indexed'"
                ).fetchall()
            }

        candidates = [dict(r) for r in rows]
        if include_unlinked:
            cand_gkeys = {str(c.get("group_key") or "") for c in candidates}
            all_rel_rows = await fetch_all_released_yeat_rows(
                get_sheet_id(sheet_id), RELEASED_SHEET_GID
            )
            for rel in all_rel_rows:
                gk = rel.group_key or released_song_key(rel.era, rel.name, rel.track_type)
                if gk in indexed_gkeys or gk in cand_gkeys:
                    continue
                if not rel.all_urls and not rel.track_length:
                    continue
                notes_low = (rel.notes or "").lower()
                # YouTube Official Audio is explicit/streaming; never clone it onto clean-edition rows.
                if "clean edition" in notes_low or "clean version" in notes_low:
                    continue
                cand_gkeys.add(gk)
                candidates.append(
                    {
                        "id": None,
                        "sheet_row": rel.sheet_row,
                        "era": rel.era,
                        "name": rel.name,
                        "full_name_cell": rel.full_name_cell,
                        "track_length": rel.track_length,
                        "group_key": gk,
                        "status": "unlinked",
                        "download_source": "",
                        "duration_sec": 0.0,
                        "all_urls_json": json.dumps(rel.all_urls, ensure_ascii=False),
                        "entry": rel,
                    }
                )
        if limit is not None and limit >= 0:
            candidates = candidates[:limit]

        if not candidates:
            return UpgradeSummary(0, 0, 0, 0, 0, 0, [], 0)

        sem = asyncio.Semaphore(max(1, concurrency))
        bot_block_flag = False

        async def _upgrade_one(
            cand: dict[str, Any],
        ) -> tuple[
            dict[str, Any],
            float,
            list[tuple[int, int]] | None,
            dict[str, Any] | None,
            str | None,
        ]:
            nonlocal bot_block_flag
            async with sem:
                if bot_block_flag:
                    return cand, 0.0, None, None, "Skipped due to YouTube bot check"
                await asyncio.sleep(random.uniform(0.15, 0.45))
                expected_dur = parse_track_length_sec(cand.get("track_length") or "")
                try:
                    dl, meta = await asyncio.to_thread(
                        download_youtube_official_fallback,
                        cand.get("full_name_cell") or cand["name"],
                        cand.get("era") or "",
                        expected_dur,
                        dry_run=dry_run,
                    )
                    if meta is None:
                        return cand, 0.0, None, None, None
                    if dry_run:
                        return cand, float(meta.get("duration") or 0.0), None, meta, None
                    assert dl is not None
                    try:
                        pcm, dur_sec = await asyncio.to_thread(
                            decode_audio_to_pcm,
                            dl.audio_path,
                            None,
                            timeout=FFMPEG_INDEX_TIMEOUT_SEC,
                        )
                        lms = await asyncio.to_thread(fingerprint_pcm, pcm)
                        if not lms:
                            return cand, 0.0, None, meta, "Extracted 0 fingerprint landmarks"
                        return cand, dur_sec, lms, meta, None
                    finally:
                        dl.cleanup()
                except Exception as exc:
                    return cand, 0.0, None, None, str(exc)

        upgraded_previews = 0
        rescued_failed = 0
        rescued_unlinked = 0
        no_match = 0
        errors = 0
        landmarks_added = 0
        sample_matches: list[dict[str, Any]] = []
        pending_batch: list[tuple[dict[str, Any], float, list[tuple[int, int]], dict[str, Any]]] = []
        consecutive_bot_errs = 0

        def _flush_batch() -> None:
            nonlocal upgraded_previews, rescued_failed, rescued_unlinked, landmarks_added
            if not pending_batch:
                return
            existing_items = [item for item in pending_batch if item[0].get("id") is not None]
            unlinked_items = [item for item in pending_batch if item[0].get("id") is None]

            if existing_items:
                ids = {int(c["id"]) for c, _, _, _ in existing_items}
                now = datetime.now(timezone.utc).isoformat()
                with db._lock, db.conn:
                    # Same transaction as the inserts, so a crash can't leave tracks without audio.
                    db._delete_fingerprints_in_tx(ids)
                    for c, dur_sec, lms, meta in existing_items:
                        tid = int(c["id"])
                        packed = list({(h, (tid << 16) | (t & 0xFFFF)) for h, t in lms})
                        if packed:
                            db.conn.executemany(
                                "INSERT OR IGNORE INTO fingerprints (hash, track_t) VALUES (?, ?)",
                                packed,
                            )
                        try:
                            prev_urls = json.loads(c.get("all_urls_json") or "[]")
                        except json.JSONDecodeError:
                            prev_urls = []
                        yt_url = str(meta.get("url") or "")
                        merged_urls = list(
                            dict.fromkeys(
                                [*(prev_urls if isinstance(prev_urls, list) else []), *([yt_url] if yt_url else [])]
                            )
                        )
                        db.conn.execute(
                            """
                            UPDATE tracks SET
                                download_source = 'ytdlp_yt_fallback',
                                duration_sec = ?,
                                fingerprint_count = ?,
                                status = 'indexed',
                                error_message = NULL,
                                indexed_at = ?,
                                all_urls_json = ?
                            WHERE id = ?
                            """,
                            (
                                dur_sec,
                                len(packed),
                                now,
                                json.dumps(merged_urls, ensure_ascii=False),
                                tid,
                            ),
                        )
                        landmarks_added += len(packed)
                        if c["status"] == "indexed":
                            upgraded_previews += 1
                        else:
                            rescued_failed += 1
                    db._write_gen += 1

            for c, dur_sec, lms, meta in unlinked_items:
                rel: TrackEntry = c["entry"]
                yt_url = str(meta.get("url") or "")
                digest = hashlib.sha1((yt_url or rel.source_key).encode("utf-8")).hexdigest()[:16]
                merged_urls = list(
                    dict.fromkeys([*rel.all_urls, *([yt_url] if yt_url else [])])
                )
                new_entry = TrackEntry(
                    source_key=f"ytdlp_yt:{digest}",
                    sheet_row=rel.sheet_row,
                    era=rel.era,
                    name=rel.name,
                    full_name_cell=rel.full_name_cell,
                    notes=rel.notes,
                    track_length=rel.track_length,
                    file_date=rel.file_date,
                    first_preview=rel.first_preview,
                    leak_date=rel.leak_date,
                    og_file_leak_date=rel.og_file_leak_date,
                    track_type=rel.track_type,
                    available_length="Released",
                    quality=rel.quality,
                    primary_url=yt_url or rel.primary_url,
                    sheet_tab="Released",
                    sheet_gid=rel.sheet_gid or RELEASED_SHEET_GID,
                    recording_era=rel.recording_era,
                    group_key=c["group_key"],
                    all_urls=merged_urls,
                )
                added = db.upsert_indexed_track(new_entry, "ytdlp_yt_fallback", dur_sec, lms)
                landmarks_added += added
                rescued_unlinked += 1

            pending_batch.clear()

        tasks = [asyncio.create_task(_upgrade_one(c)) for c in candidates]
        progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=out_console,
            disable=not show_progress,
        )
        try:
            with progress:
                p_task = progress.add_task(
                    "Upgrading Released previews", total=len(tasks)
                )
                for fut in asyncio.as_completed(tasks):
                    cand, dur_sec, lms, meta, err = await fut
                    if err is not None:
                        errors += 1
                        if "bot" in err.lower() or "captcha" in err.lower():
                            consecutive_bot_errs += 1
                            if (
                                consecutive_bot_errs >= 5
                                and upgraded_previews + rescued_failed + rescued_unlinked == 0
                            ):
                                bot_block_flag = True
                        else:
                            consecutive_bot_errs = 0
                    elif meta is None:
                        no_match += 1
                        consecutive_bot_errs = 0
                    else:
                        consecutive_bot_errs = 0
                        if len(sample_matches) < 25:
                            sample_matches.append(
                                {
                                    "name": cand["name"],
                                    "era": cand.get("era") or "",
                                    "old_status": cand["status"],
                                    "old_dur": cand.get("duration_sec"),
                                    "new_dur": round(dur_sec, 1),
                                    "yt_title": meta.get("title") or "",
                                    "yt_channel": meta.get("channel") or "",
                                    "yt_url": meta.get("url") or "",
                                }
                            )
                        if dry_run:
                            if cand["status"] == "indexed":
                                upgraded_previews += 1
                            elif cand["status"] == "unlinked":
                                rescued_unlinked += 1
                            else:
                                rescued_failed += 1
                        elif lms is not None:
                            pending_batch.append((cand, dur_sec, lms, meta))
                            if len(pending_batch) >= 25:
                                _flush_batch()
                    progress.advance(p_task)
        except (KeyboardInterrupt, asyncio.CancelledError):
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            _flush_batch()
            raise

        _flush_batch()
        if not dry_run and (upgraded_previews + rescued_failed + rescued_unlinked) > 0:
            await asyncio.to_thread(db.build_fast_index)
    finally:
        db.close()

    return UpgradeSummary(
        candidates=len(candidates),
        upgraded_previews=upgraded_previews,
        rescued_failed=rescued_failed,
        no_match=no_match,
        errors=errors,
        landmarks_added=landmarks_added,
        sample_matches=sample_matches,
        rescued_unlinked=rescued_unlinked,
    )
