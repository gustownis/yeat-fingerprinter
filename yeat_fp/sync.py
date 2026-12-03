"""Resumable async Google Sheet sync and fingerprinting pipeline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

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
    RELEASED_SHEET_GID,
    get_db_path,
    get_sheet_gid,
    get_sheet_id,
)
from .db import FingerprintDB
from .downloader import decode_audio_to_pcm, download_track_audio
from .fingerprint import fingerprint_pcm
from .sheet import (
    SheetParseResult,
    TrackEntry,
    fetch_all_released_yeat_rows,
    fetch_released_tracks,
    fetch_unreleased_tracks,
    match_export_to_released,
)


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
                    decode_audio_to_pcm, dl.audio_path, None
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
    seen_keys: set[str] = set()
    excluded = []
    skipped = []
    total_matching = 0
    for part in parts:
        total_matching += part.total_matching_length
        excluded.extend(part.excluded_non_yeat)
        skipped.extend(part.skipped_no_link)
        for e in part.entries:
            if e.source_key not in seen_keys:
                seen_keys.add(e.source_key)
                entries.append(e)
    return SheetParseResult(
        entries=entries,
        excluded_non_yeat=excluded,
        skipped_no_link=skipped,
        total_matching_length=total_matching,
    )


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
    rebuild_index: bool = True,
    show_progress: bool = True,
    console: Console | None = None,
) -> SyncSummary:
    """Sync Unreleased and/or Released sheet tabs into SQLite + fast mmap index."""
    resolved_db = get_db_path(db_path)
    resolved_sheet_id = get_sheet_id(sheet_id)
    resolved_gid = get_sheet_gid(gid)
    out_console = console or Console()

    norm_tab = tab.strip().lower()
    if norm_tab not in {"unreleased", "released", "all"}:
        raise ValueError("tab must be one of: unreleased, released, all")

    parse_parts: list[SheetParseResult] = []
    unrel_parsed: SheetParseResult | None = None
    if norm_tab in {"unreleased", "all"}:
        unrel_parsed = await fetch_unreleased_tracks(
            resolved_sheet_id,
            resolved_gid,
            allowed_lengths=categories,
            exclude_released_exports=True,
        )
        parse_parts.append(unrel_parsed)
    if norm_tab in {"released", "all"}:
        rel_gid = RELEASED_SHEET_GID if norm_tab == "all" or gid is None else resolved_gid
        rel_parsed = await fetch_released_tracks(
            resolved_sheet_id, rel_gid, include_ytdlp=include_ytdlp
        )
        # Upgrade Released ytdlp/missing rows with full pillows.su OG exports from Unreleased
        if unrel_parsed is None:
            unrel_parsed = await fetch_unreleased_tracks(
                resolved_sheet_id, resolved_gid, exclude_released_exports=True
            )
        if unrel_parsed.released_exports:
            all_rel_rows = await fetch_all_released_yeat_rows(
                resolved_sheet_id, rel_gid
            )
            best_export_by_row: dict[int, TrackEntry] = {}
            for exp in unrel_parsed.released_exports:
                m = match_export_to_released(
                    exp.full_name_cell or exp.name, exp.notes, exp.era, all_rel_rows
                )
                if m is not None and m.sheet_row not in best_export_by_row:
                    best_export_by_row[m.sheet_row] = TrackEntry(
                        source_key=exp.source_key,
                        sheet_row=m.sheet_row,
                        era=m.era,
                        name=m.name,
                        full_name_cell=m.full_name_cell,
                        notes=m.notes,
                        track_length=m.track_length,
                        file_date=m.file_date,
                        first_preview="",
                        leak_date=m.leak_date,
                        og_file_leak_date="N/A",
                        track_type=m.track_type,
                        available_length="Released",
                        quality=m.quality,
                        primary_url=exp.primary_url,
                        sheet_tab="Released",
                        sheet_gid=rel_gid,
                        group_key=f"song:released:row:{m.sheet_row}",
                        link_index=1,
                        link_count=1,
                        fallback_urls=list(exp.fallback_urls),
                        all_urls=list(dict.fromkeys([*exp.all_urls, *m.all_urls])),
                    )
            upgraded_entries: list[TrackEntry] = []
            seen_rel_rows: set[int] = set()
            for e in rel_parsed.entries:
                if e.source_key.startswith("ytdlp:") and e.sheet_row in best_export_by_row:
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

    db = FingerprintDB(resolved_db)
    try:
        existing = db.get_existing_statuses()
        indexed_released_rows = (
            db.get_indexed_sheet_rows("Released")
            if norm_tab in {"released", "all"}
            else set()
        )
        to_process: list[TrackEntry] = []
        already_indexed = 0
        skipped_prev_failed = 0

        for entry in parsed.entries:
            status = existing.get(entry.source_key)
            if status == "indexed" and not force:
                db.upsert_track_metadata_only(entry)
                already_indexed += 1
                continue
            if (
                entry.sheet_tab == "Released"
                and entry.sheet_row in indexed_released_rows
                and not force
            ):
                already_indexed += 1
                continue
            if status == "failed" and not retry_failed and not force:
                skipped_prev_failed += 1
                continue
            to_process.append(entry)

        if limit is not None and limit >= 0:
            to_process = to_process[:limit]

        newly_indexed = 0
        failed = 0
        total_landmarks_added = 0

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
                try:
                    with progress:
                        p_task = progress.add_task(
                            f"Indexing ({norm_tab}) tracks", total=len(tasks)
                        )
                        for fut in asyncio.as_completed(tasks):
                            entry, src_used, dur_sec, landmarks, err = await fut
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
                            else:
                                db.mark_track_failed(entry, err or "Unknown error")
                                failed += 1
                            progress.advance(p_task)
                except (KeyboardInterrupt, asyncio.CancelledError):
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

        db.set_sync_meta("last_sync_at", datetime.now(timezone.utc).isoformat())
        db.set_sync_meta("sheet_id", resolved_sheet_id)
        db.set_sync_meta("sheet_gid", resolved_gid)
        db.set_sync_meta("excluded_non_yeat", str(len(parsed.excluded_non_yeat)))
        db.set_sync_meta("skipped_no_link", str(len(parsed.skipped_no_link)))

        if rebuild_index and (newly_indexed > 0 or not db.stats()["fast_index_ready"]):
            db.build_fast_index()
    finally:
        db.close()

    return SyncSummary(
        total_matching_length=parsed.total_matching_length,
        excluded_non_yeat=len(parsed.excluded_non_yeat),
        skipped_no_link=len(parsed.skipped_no_link),
        already_indexed=already_indexed,
        newly_indexed=newly_indexed,
        failed=failed,
        skipped_previous_failures=skipped_prev_failed,
        total_landmarks_added=total_landmarks_added,
    )
