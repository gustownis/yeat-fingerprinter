"""Local official-rip indexing with custom-master filtering and Released sheet matching."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .config import (
    FFMPEG_INDEX_TIMEOUT_SEC,
    RELEASED_SHEET_GID,
    get_db_path,
    get_sheet_id,
)
from .db import FingerprintDB
from .downloader import decode_audio_to_pcm
from .fingerprint import fingerprint_pcm
from .sheet import TrackEntry, fetch_all_released_yeat_rows, released_song_key
from .text_utils import clean_plain_text

AUDIO_EXTS = frozenset({".flac", ".m4a", ".mp3", ".wav", ".alac", ".ogg", ".opus"})
_TRACK_PREFIX_RE = re.compile(r"^\s*(?:\d{1,2}-)?\d{1,2}\.\s+")
_DASH_NUM_PREFIX_RE = re.compile(r"^\s*\d{1,2}[-_]\s+")
_PAREN_TAG_RE = re.compile(
    r"\((?:feat\.?|ft\.?|with|prod\.?)\b[^)]*\)", re.IGNORECASE
)
_CUSTOM_RE = re.compile(
    r"(?:\bgus\b|\bmstr\b|\bmaster\b|\bdeclipped\b|\bunlooped\b|"
    r"shorter fix|\bremake\b|type beat|non explicit|dolby atmos|e-ac-3)",
    re.IGNORECASE,
)
_OFFICIAL_TYPES = frozenset({"EP Track", "Album Track", "Mixtape Track", "Single"})


@dataclass(slots=True)
class LocalMatchItem:
    """Single scanned local audio file paired with its Released row (or skipped reason)."""

    file_path: Path
    title: str
    album: str
    entry: TrackEntry | None
    skipped_reason: str | None = None


@dataclass(slots=True)
class LocalIndexSummary:
    """Summary of index_local_folders execution."""

    scanned_files: int
    skipped_custom: int
    matched_to_sheet: int
    unmatched_local: int
    already_indexed: int
    newly_indexed: int
    failed: int
    total_landmarks_added: int
    items: list[LocalMatchItem]


def normalize_title(text: str) -> str:
    """Normalize a track or album title by stripping accents, track numbers, and credits."""
    s = _TRACK_PREFIX_RE.sub("", text)
    s = _DASH_NUM_PREFIX_RE.sub("", s)
    s = _PAREN_TAG_RE.sub("", s)
    return clean_plain_text(s)


def is_custom_or_duplicate(
    path: Path, sibling_stems: set[str], primary_ext: str | None = None
) -> str | None:
    """Return a skip reason if the file looks like a custom master/edit or dupe."""
    check_str = f"{path.parent.name} / {path.stem}"
    if _CUSTOM_RE.search(check_str):
        return "custom_or_non_official"

    ext = path.suffix.lower()
    if primary_ext in {".flac", ".m4a"} and ext in {".wav", ".mp3"}:
        return f"stray_{ext.lstrip('.')}"

    stem = path.stem
    if stem.endswith("1") and stem[:-1] in sibling_stems:
        return "duplicate_copy"
    return None


def read_local_tags(path: Path) -> tuple[str, str]:
    """Read (title, album) from audio tags via mutagen, falling back to filename."""
    title = ""
    album = ""
    try:
        import mutagen

        mf = mutagen.File(str(path), easy=True)
        if mf:
            t = mf.get("title")
            a = mf.get("album")
            if t and isinstance(t, list) and t[0]:
                title = str(t[0]).strip()
            if a and isinstance(a, list) and a[0]:
                album = str(a[0]).strip()
    except Exception:
        pass

    if not title:
        title = _TRACK_PREFIX_RE.sub("", path.stem).strip()
    if not album:
        album = path.parent.name
    return title, album


def match_to_released_entry(
    title: str,
    album: str,
    released_rows: list[TrackEntry],
    *,
    title_index: dict[str, list[TrackEntry]] | None = None,
) -> TrackEntry | None:
    """Find the best matching Released sheet row for a local track."""
    norm_t = normalize_title(title)
    if not norm_t:
        return None
    norm_a = normalize_title(album)

    if title_index is not None:
        exact_title_matches = list(title_index.get(norm_t, ()))
    else:
        exact_title_matches = [
            r for r in released_rows if normalize_title(r.name) == norm_t
        ]
    if not exact_title_matches:
        return None

    # 1. Prefer rows whose era/album matches the file's album tag or folder name
    if norm_a:
        era_matches = [
            r
            for r in exact_title_matches
            if normalize_title(r.era) == norm_a
            or (normalize_title(r.era) and normalize_title(r.era) in norm_a)
            or (norm_a in normalize_title(r.era))
        ]
        if era_matches:
            era_matches.sort(
                key=lambda r: (r.track_type in _OFFICIAL_TYPES, -r.sheet_row),
                reverse=True,
            )
            return era_matches[0]

    # 2. Fallback to any official album/EP/single row with matching title
    exact_title_matches.sort(
        key=lambda r: (r.track_type in _OFFICIAL_TYPES, -r.sheet_row),
        reverse=True,
    )
    return exact_title_matches[0]


def _collect_directory_files(directory: Path, recursive: bool) -> list[Path]:
    if recursive:
        dirs = [directory, *(p for p in directory.rglob("*") if p.is_dir())]
    else:
        dirs = [directory]

    collected: list[Path] = []
    for d in sorted(dirs):
        files = sorted(
            [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS],
            key=lambda p: p.name.lower(),
        )
        collected.extend(files)
    return collected


async def index_local_folders(
    dirs: list[Path],
    *,
    db_path: Path | str | None = None,
    sheet_id: str | None = None,
    gid: str = RELEASED_SHEET_GID,
    recursive: bool = False,
    dry_run: bool = False,
    force: bool = False,
    rebuild_index: bool = True,
    console: Console | None = None,
) -> LocalIndexSummary:
    """Scan local folders for clean official rips, match to Released sheet, and index."""
    out = console or Console()
    resolved_db = get_db_path(db_path)
    resolved_sheet_id = get_sheet_id(sheet_id)

    released_rows = await fetch_all_released_yeat_rows(
        sheet_id=resolved_sheet_id, gid=gid
    )

    items: list[LocalMatchItem] = []
    to_index: list[tuple[Path, TrackEntry]] = []
    skipped_custom = 0
    matched_to_sheet = 0
    unmatched_local = 0
    already_indexed = 0
    newly_indexed = 0
    failed = 0
    total_landmarks_added = 0

    all_files: list[Path] = []
    for d in dirs:
        if not d.exists():
            raise FileNotFoundError(f"Directory not found: {d}")
        if d.is_file():
            if d.suffix.lower() in AUDIO_EXTS:
                all_files.append(d)
        else:
            all_files.extend(_collect_directory_files(d, recursive=recursive))

    # Group by parent directory to detect stray exports & duplicate stems cleanly
    by_parent: dict[Path, list[Path]] = {}
    for f in all_files:
        by_parent.setdefault(f.parent, []).append(f)

    title_index: dict[str, list[TrackEntry]] = {}
    for r in released_rows:
        nt = normalize_title(r.name)
        if nt:
            title_index.setdefault(nt, []).append(r)

    candidate_pairs: list[tuple[Path, str, str, TrackEntry]] = []
    for parent, files in by_parent.items():
        ext_counts = Counter(f.suffix.lower() for f in files)
        primary_ext = ext_counts.most_common(1)[0][0] if ext_counts else None
        sibling_stems = {f.stem for f in files}

        for f in files:
            reason = is_custom_or_duplicate(f, sibling_stems, primary_ext)
            title, album = read_local_tags(f)
            if reason is not None:
                skipped_custom += 1
                items.append(
                    LocalMatchItem(
                        file_path=f,
                        title=title,
                        album=album,
                        entry=None,
                        skipped_reason=reason,
                    )
                )
                continue

            matched = match_to_released_entry(
                title, album, released_rows, title_index=title_index
            )
            if matched is not None:
                matched_to_sheet += 1
                stable_gk = released_song_key(
                    matched.era, matched.name, matched.track_type
                )
                entry = TrackEntry(
                    source_key=f"local:{stable_gk}",
                    sheet_row=matched.sheet_row,
                    era=matched.era,
                    name=matched.name,
                    full_name_cell=matched.full_name_cell,
                    notes=matched.notes,
                    track_length=matched.track_length,
                    file_date=matched.file_date,
                    first_preview="",
                    leak_date=matched.leak_date,
                    og_file_leak_date="N/A",
                    track_type=matched.track_type,
                    available_length="Released",
                    quality=matched.quality or "Lossless",
                    primary_url=matched.primary_url,
                    sheet_tab="Released",
                    sheet_gid=gid,
                    group_key=stable_gk,
                    link_index=1,
                    link_count=1,
                    all_urls=list(matched.all_urls),
                )
            else:
                unmatched_local += 1
                digest = hashlib.sha1(
                    f"{normalize_title(album)}|{normalize_title(title)}|{f.name}".encode(
                        "utf-8"
                    )
                ).hexdigest()[:16]
                entry = TrackEntry(
                    source_key=f"local:file:{digest}",
                    sheet_row=0,
                    era=album,
                    name=title,
                    full_name_cell=title,
                    notes=f"Local file: {f.name}",
                    track_length="",
                    file_date="",
                    first_preview="",
                    leak_date="",
                    og_file_leak_date="N/A",
                    track_type="Album Track",
                    available_length="Released",
                    quality=f.suffix.lstrip(".").upper(),
                    primary_url="",
                    sheet_tab="Released",
                    sheet_gid=gid,
                    group_key=f"song:local:{digest}",
                    link_index=1,
                    link_count=1,
                    all_urls=[],
                )
            items.append(
                LocalMatchItem(file_path=f, title=title, album=album, entry=entry)
            )
            candidate_pairs.append((f, title, album, entry))

    if dry_run:
        return LocalIndexSummary(
            scanned_files=len(all_files),
            skipped_custom=skipped_custom,
            matched_to_sheet=matched_to_sheet,
            unmatched_local=unmatched_local,
            already_indexed=0,
            newly_indexed=0,
            failed=0,
            total_landmarks_added=0,
            items=items,
        )

    db = FingerprintDB(resolved_db)
    try:
        existing = db.get_existing_statuses()
        for f, _, _, entry in candidate_pairs:
            if existing.get(entry.source_key) == "indexed" and not force:
                db.upsert_track_metadata_only(entry)
                already_indexed += 1
            else:
                to_index.append((f, entry))

        def _decode_and_fp(
            item: tuple[Path, TrackEntry],
        ) -> tuple[Path, TrackEntry, float, list[tuple[int, int]] | None, str | None]:
            file_path, ent = item
            try:
                pcm, dur = decode_audio_to_pcm(
                    file_path, max_seconds=None, timeout=FFMPEG_INDEX_TIMEOUT_SEC
                )
                landmarks = fingerprint_pcm(pcm)
                if not landmarks:
                    raise RuntimeError("Extracted 0 landmarks")
                return file_path, ent, dur, landmarks, None
            except Exception as exc:
                return file_path, ent, 0.0, None, str(exc)

        workers = min(4, max(1, os.cpu_count() or 2), len(to_index)) if to_index else 1
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                processed = list(ex.map(_decode_and_fp, to_index))
        else:
            processed = [_decode_and_fp(item) for item in to_index]

        for f, entry, dur, landmarks, err in processed:
            if err is None and landmarks is not None:
                added = db.upsert_indexed_track(entry, "local_rip", dur, landmarks)
                newly_indexed += 1
                total_landmarks_added += added
            else:
                db.mark_track_failed(entry, err or "Unknown error")
                failed += 1
                out.print(f"[red]Failed:[/red] {f.name}: {err}")

        if newly_indexed > 0:
            db.dedupe_released_rows()
            if rebuild_index:
                db.build_fast_index()
    finally:
        db.close()

    return LocalIndexSummary(
        scanned_files=len(all_files),
        skipped_custom=skipped_custom,
        matched_to_sheet=matched_to_sheet,
        unmatched_local=unmatched_local,
        already_indexed=already_indexed,
        newly_indexed=newly_indexed,
        failed=failed,
        total_landmarks_added=total_landmarks_added,
        items=items,
    )


def print_local_summary(summary: LocalIndexSummary, console: Console, dry_run: bool) -> None:
    """Render matched/skipped local tracks as Rich tables."""
    table = Table(title="Local Official Rips" + (" (Dry Run)" if dry_run else ""))
    table.add_column("File")
    table.add_column("Matched Sheet Track")
    table.add_column("Era")
    table.add_column("Row", justify="right")
    table.add_column("Status")
    for item in summary.items:
        if item.skipped_reason:
            table.add_row(
                item.file_path.name,
                "-",
                item.album,
                "-",
                f"[yellow]skipped ({item.skipped_reason})[/yellow]",
            )
        elif item.entry and item.entry.sheet_row > 0:
            table.add_row(
                item.file_path.name,
                item.entry.name,
                item.entry.era,
                f"#{item.entry.sheet_row}",
                "[green]matched[/green]",
            )
        elif item.entry:
            table.add_row(
                item.file_path.name,
                item.entry.name,
                item.entry.era,
                "-",
                "[cyan]local-only[/cyan]",
            )
    console.print(table)
    console.print(
        f"Scanned: {summary.scanned_files} | Skipped custom/dupe: {summary.skipped_custom} | "
        f"Matched to Released sheet: {summary.matched_to_sheet} | "
        f"Newly indexed: {summary.newly_indexed} | Already indexed: {summary.already_indexed} | "
        f"Landmarks added: {summary.total_landmarks_added:,}"
    )
