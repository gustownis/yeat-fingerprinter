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
    DEFAULT_SHEET_GID,
    FFMPEG_INDEX_TIMEOUT_SEC,
    RELEASED_SHEET_GID,
    get_db_path,
    get_sheet_id,
)
from .db import FingerprintDB
from .downloader import decode_audio_to_pcm
from .fingerprint import fingerprint_pcm
from .metadata import extract_direct_download_urls
from .sheet import (
    PreparedReleasedIndex,
    TrackEntry,
    fetch_all_released_yeat_rows,
    fetch_unreleased_tracks,
    is_tracker_entry_unavailable,
    match_export_to_released,
    released_song_key,
)
from .text_utils import clean_plain_text

AUDIO_EXTS = frozenset({".flac", ".m4a", ".mp3", ".wav", ".alac", ".ogg", ".opus"})
_TRACK_PREFIX_RE = re.compile(r"^\s*(?:\d{1,2}-)?\d{1,2}\.\s+")
_DASH_NUM_PREFIX_RE = re.compile(r"^\s*\d{1,2}[-_]\s+")
_PAREN_TAG_RE = re.compile(
    r"\((?:feat\.?|ft\.?|with|prod\.?)\b[^)]*\)", re.IGNORECASE
)
_BRACKET_TAG_RE = re.compile(
    r"\[(?:feat\.?|ft\.?|with|prod\.?)\b[^\]]*\]", re.IGNORECASE
)
_CUSTOM_RE = re.compile(
    r"(?:\bgus\b|\bmstr\b|\bmaster\b|\bdeclipped\b|\bunlooped\b|"
    r"shorter fix|\bremake\b|type beat|non explicit|dolby atmos|e-ac-3)",
    re.IGNORECASE,
)
_OTHER_CUSTOM_RE = re.compile(
    r"(?:\bgus\b|\bmstr\b|\bmaster\b|\bdeclipped\b|\bunlooped\b|"
    r"shorter fix|\bremake\b|type beat|dolby atmos|e-ac-3)",
    re.IGNORECASE,
)
_NON_EXPLICIT_RE = re.compile(r"non explicit", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(
    r"[,&;]+|\b(?:x|and|feat\.?|ft\.?|with)\b", re.IGNORECASE
)
_OFFICIAL_TYPES = frozenset(
    {"EP Track", "Album Track", "Mixtape Track", "Single", "Updated Mix"}
)
_VER_BRACKET_RE = re.compile(r"\[v\d+(?:\s*[-–]\s*v?\d+)?\]", re.IGNORECASE)
_VER_NUM_RE = re.compile(r"\[v(\d+)", re.IGNORECASE)
_OG_FILENAME_LINE_RE = re.compile(r"^\s*og\s*filename\s*:", re.IGNORECASE)
_MASTER_WORD_RE = re.compile(r"\bmaster(?:ed|s)?\b", re.IGNORECASE)
_MP3CUT_ERAS = frozenset({"alivë", "alive", "4l", "trëndi", "trendi"})


def _version_num(name: str) -> int:
    m = _VER_NUM_RE.search(name)
    return int(m.group(1)) if m else 0


def _strip_og_filename_line(notes: str) -> str:
    return "\n".join(
        ln for ln in (notes or "").splitlines() if not _OG_FILENAME_LINE_RE.match(ln)
    )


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
    skipped_leaked: int = 0


def normalize_title(text: str) -> str:
    """Normalize a track or album title by stripping accents, track numbers, and credits."""
    s = _TRACK_PREFIX_RE.sub("", text)
    s = _DASH_NUM_PREFIX_RE.sub("", s)
    s = _PAREN_TAG_RE.sub("", s)
    s = _BRACKET_TAG_RE.sub("", s)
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


def _has_other_custom_markers(path: Path) -> bool:
    check_str = f"{path.parent.name} / {path.stem}"
    return bool(_OTHER_CUSTOM_RE.search(check_str))


def _is_clean_row(r: TrackEntry) -> bool:
    notes_low = (r.notes or "").lower()
    return "clean version" in notes_low or "clean mix" in notes_low


def _artist_match_score(r: TrackEntry, norm_artist: str) -> int:
    if not norm_artist:
        return 0
    if " - " in r.name:
        prefix = r.name.split(" - ", 1)[0]
        tokens = [
            clean_plain_text(part) for part in _ARTIST_SPLIT_RE.split(prefix)
        ]
        non_yeat = [tok for tok in tokens if tok and tok != "yeat"]
        if any(tok in norm_artist for tok in non_yeat):
            return 2
        return -1
    if norm_artist == "yeat" or norm_artist.startswith("yeat "):
        return 1
    return -1


def read_local_meta(path: Path) -> tuple[str, str, str, bool]:
    """Read (title, album, artist, is_clean) from tags and path markers."""
    title = ""
    album = ""
    artist = ""
    is_clean = bool(_NON_EXPLICIT_RE.search(f"{path.parent.name} / {path.stem}"))
    try:
        import mutagen

        mf = mutagen.File(str(path), easy=True)
        if mf:
            t = mf.get("title")
            a = mf.get("album")
            ar = mf.get("artist") or mf.get("albumartist")
            if t and isinstance(t, list) and t[0]:
                title = str(t[0]).strip()
            if a and isinstance(a, list) and a[0]:
                album = str(a[0]).strip()
            if ar and isinstance(ar, list) and ar[0]:
                artist = str(ar[0]).strip()
        if not is_clean and path.suffix.lower() in {".m4a", ".alac", ".mp4"}:
            raw = mutagen.File(str(path), easy=False)
            if raw is not None and raw.tags is not None:
                rtng = raw.tags.get("rtng")
                if rtng is not None:
                    vals = list(rtng) if isinstance(rtng, (list, tuple)) else [rtng]
                    if any(v == 2 for v in vals):
                        is_clean = True
    except Exception:
        pass

    if not title:
        title = _TRACK_PREFIX_RE.sub("", path.stem).strip()
    if not album:
        album = path.parent.name
    return title, album, artist, is_clean


def read_local_tags(path: Path) -> tuple[str, str]:
    """Read (title, album) from audio tags via mutagen, falling back to filename."""
    title, album, _, _ = read_local_meta(path)
    return title, album


def match_to_released_entry(
    title: str,
    album: str,
    released_rows: list[TrackEntry],
    *,
    title_index: dict[str, list[TrackEntry]] | None = None,
    base_title_index: dict[str, list[TrackEntry]] | None = None,
    artist_title_index: dict[str, list[TrackEntry]] | None = None,
    artist: str = "",
    is_clean: bool = False,
) -> TrackEntry | None:
    """Find the best matching Released sheet row for a local track."""
    norm_t = normalize_title(title)
    if not norm_t:
        return None
    norm_a = normalize_title(album)
    norm_artist = clean_plain_text(artist)

    exact_src = (
        title_index.get(norm_t, ())
        if title_index is not None
        else (r for r in released_rows if normalize_title(r.name) == norm_t)
    )
    base_src = (
        base_title_index.get(norm_t, ())
        if base_title_index is not None
        else (
            r
            for r in released_rows
            if normalize_title(_VER_BRACKET_RE.sub("", r.name)) == norm_t
        )
    )
    artist_src = (
        artist_title_index.get(norm_t, ())
        if artist_title_index is not None
        else (
            r
            for r in released_rows
            if " - " in r.name
            and normalize_title(_VER_BRACKET_RE.sub("", r.name.split(" - ", 1)[1]))
            == norm_t
        )
    )
    seen_keys: set[int] = set()
    candidates: list[TrackEntry] = []
    for r in (*exact_src, *base_src, *artist_src):
        key = r.sheet_row if r.sheet_row > 0 else id(r)
        if key not in seen_keys:
            seen_keys.add(key)
            candidates.append(r)

    if not candidates:
        return None

    if norm_artist:
        artist_hits = [
            r for r in candidates if _artist_match_score(r, norm_artist) > 0
        ]
        if artist_hits:
            candidates = artist_hits

    def _candidate_rank(
        r: TrackEntry,
    ) -> tuple[int, int, int, int, int, int, int, int]:
        clean_row = _is_clean_row(r)
        clean_pref = (1 if clean_row else 0) if is_clean else (0 if clean_row else 1)
        norm_era = normalize_title(r.era)
        exact_era = 1 if (norm_a and norm_era == norm_a) else 0
        q_low = (r.quality or "").strip().lower()
        is_streaming = 1 if q_low == "yes" else 0
        not_physical = 0 if q_low == "physical release" else 1
        is_official = 1 if r.track_type in _OFFICIAL_TYPES else 0
        is_updated = 1 if r.track_type == "Updated Mix" else 0
        ver = _version_num(r.name)
        return (
            clean_pref,
            is_streaming,
            exact_era,
            not_physical,
            is_official,
            is_updated,
            ver,
            -r.sheet_row,
        )

    # 1. Prefer rows whose era/album matches the file's album tag or folder name
    if norm_a:
        era_matches = [
            r
            for r in candidates
            if normalize_title(r.era) == norm_a
            or (normalize_title(r.era) and normalize_title(r.era) in norm_a)
            or (norm_a in normalize_title(r.era))
            or (
                r.track_type == "Updated Mix"
                and (r.quality or "").strip().lower() == "yes"
                and norm_a in normalize_title(r.notes)
            )
        ]
        if era_matches:
            era_matches.sort(key=_candidate_rank, reverse=True)
            return era_matches[0]

    # 2. Fallback to best-ranked official/streaming row with matching title
    candidates.sort(key=_candidate_rank, reverse=True)
    return candidates[0]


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
    skip_leaked_exports: bool = True,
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
    leaked_protected_rows: set[int] = set()
    if skip_leaked_exports:
        for r in released_rows:
            if (
                extract_direct_download_urls(r.primary_url, r.all_urls)
                and (r.quality or "").strip().lower() in {"physical release", "digital"}
            ):
                leaked_protected_rows.add(r.sheet_row)
        unrel_parsed = await fetch_unreleased_tracks(
            sheet_id=resolved_sheet_id,
            gid=DEFAULT_SHEET_GID,
            exclude_released_exports=True,
            include_ytdlp=False,
        )
        prepared = PreparedReleasedIndex(released_rows)
        for exp in unrel_parsed.released_exports:
            if is_tracker_entry_unavailable(
                exp.available_length, exp.quality, "Unreleased"
            ):
                continue
            avail_low = (exp.available_length or "").strip().lower()
            if avail_low not in {"og file", "full"}:
                continue
            m = match_export_to_released(
                exp.full_name_cell or exp.name,
                exp.notes,
                exp.era,
                released_rows,
                entry_track_length=exp.track_length or "",
                prepared=prepared,
            )
            if m is None:
                continue
            exp_notes = exp.notes or ""
            exp_first_line = exp_notes.splitlines()[0].lower() if exp_notes else ""
            tt_low = (exp.track_type or "").strip().lower()
            q_low = (exp.quality or "").strip().lower()
            notes_body = _strip_og_filename_line(exp_notes)
            is_lossless_export = tt_low in {"master", "og file"} and q_low == "lossless"
            is_master_note_export = tt_low in {"master", "og file"} and bool(
                _MASTER_WORD_RE.search(notes_body)
            )
            is_mp3cut_export = (
                (m.era or "").strip().lower() in _MP3CUT_ERAS
                and "mp3cut.net" in exp_first_line
                and "pre-mp3cut" not in exp_notes.lower()
            )
            if is_lossless_export or is_master_note_export or is_mp3cut_export:
                leaked_protected_rows.add(m.sheet_row)

    items: list[LocalMatchItem] = []
    to_index: list[tuple[Path, TrackEntry]] = []
    skipped_custom = 0
    skipped_leaked = 0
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
    base_title_index: dict[str, list[TrackEntry]] = {}
    artist_title_index: dict[str, list[TrackEntry]] = {}
    for r in released_rows:
        nt = normalize_title(r.name)
        if nt:
            title_index.setdefault(nt, []).append(r)
        bt = normalize_title(_VER_BRACKET_RE.sub("", r.name))
        if bt:
            base_title_index.setdefault(bt, []).append(r)
        if " - " in r.name:
            _, right = r.name.split(" - ", 1)
            at = normalize_title(_VER_BRACKET_RE.sub("", right))
            if at:
                artist_title_index.setdefault(at, []).append(r)

    candidate_pairs: list[tuple[Path, str, str, TrackEntry]] = []
    for parent, files in by_parent.items():
        ext_counts = Counter(f.suffix.lower() for f in files)
        primary_ext = ext_counts.most_common(1)[0][0] if ext_counts else None
        sibling_stems = {f.stem for f in files}

        for f in files:
            reason = is_custom_or_duplicate(f, sibling_stems, primary_ext)
            title, album, artist, is_clean = read_local_meta(f)
            matched: TrackEntry | None = None
            if (
                reason == "custom_or_non_official"
                and is_clean
                and not _has_other_custom_markers(f)
            ):
                clean_match = match_to_released_entry(
                    title,
                    album,
                    released_rows,
                    title_index=title_index,
                    base_title_index=base_title_index,
                    artist_title_index=artist_title_index,
                    artist=artist,
                    is_clean=True,
                )
                if clean_match is not None and _is_clean_row(clean_match):
                    reason = None
                    matched = clean_match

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

            if matched is None:
                matched = match_to_released_entry(
                    title,
                    album,
                    released_rows,
                    title_index=title_index,
                    base_title_index=base_title_index,
                    artist_title_index=artist_title_index,
                    artist=artist,
                    is_clean=is_clean,
                )
            if matched is not None:
                if skip_leaked_exports and matched.sheet_row in leaked_protected_rows:
                    skipped_leaked += 1
                    items.append(
                        LocalMatchItem(
                            file_path=f,
                            title=title,
                            album=album,
                            entry=None,
                            skipped_reason="leaked_master_or_mp3cut",
                        )
                    )
                    continue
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
                    recording_era=matched.recording_era,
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
            skipped_leaked=skipped_leaked,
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
        skipped_leaked=skipped_leaked,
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
        f"Skipped leaked master/mp3cut: {summary.skipped_leaked} | "
        f"Matched to Released sheet: {summary.matched_to_sheet} | "
        f"Newly indexed: {summary.newly_indexed} | Already indexed: {summary.already_indexed} | "
        f"Landmarks added: {summary.total_landmarks_added:,}"
    )
