"""Google Sheets Unreleased tab parser, grouping, and Yeat track filter."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .config import (
    ALLOWED_AVAILABLE_LENGTH,
    DEFAULT_SHEET_GID,
    DEFAULT_SHEET_ID,
    RELEASED_SHEET_GID,
)

_URL_RE = re.compile(r"https?://[^\s,]+")
_PILLOWS_RE = re.compile(
    r"(?:pillows\.su|pillowcase\.su)/f/([a-fA-F0-9]{32})", re.IGNORECASE
)
_IMGUR_RE = re.compile(r"imgur\.gg/f/([A-Za-z0-9]+)", re.IGNORECASE)
_PROD_PAREN_RE = re.compile(r"\(prod\.?[^)]*\)", re.IGNORECASE)
_YEAT_WORD_RE = re.compile(r"\byeat\b", re.IGNORECASE)
_YEAT_FEAT_RE = re.compile(
    r"\((?:feat\.?|ft\.?|with)\b[^)]*\byeat\b[^)]*\)", re.IGNORECASE
)
_UNTITLED_RE = re.compile(r"^(?:[^\w?]*\?\?\?|.*-\s*\?\?\?)")
_CREDIT_PAREN_RE = re.compile(r"^\((?:prod\.?|feat\.?|ft\.?|with\b)", re.IGNORECASE)
_EXPORT_NOTE_RE = re.compile(
    r"(?:og file for|pre-mp3cut\.net export of|master file for|rich keller master for|"
    r"final [^\n.]{0,35}master(?: file)? for|master for track \d|og file for track \d)",
    re.IGNORECASE,
)
_VER_BRACKET_RE = re.compile(r"\[v\d+\]", re.IGNORECASE)
_ANY_CREDIT_RE = re.compile(r"\((?:prod\.?|feat\.?|ft\.?|with\b)[^)]*\)", re.IGNORECASE)
_QUOTED_NOTE_RE = re.compile(r'["“]([^"”]{2,60})["”]')


@dataclass(slots=True)
class TrackEntry:
    """Single downloadable audio entry parsed from the Unreleased sheet."""

    source_key: str
    sheet_row: int
    era: str
    name: str
    full_name_cell: str
    notes: str
    track_length: str
    file_date: str
    first_preview: str
    leak_date: str
    og_file_leak_date: str
    track_type: str
    available_length: str
    quality: str
    primary_url: str
    sheet_tab: str = "Unreleased"
    sheet_gid: str = DEFAULT_SHEET_GID
    group_key: str = ""
    link_index: int = 1
    link_count: int = 1
    fallback_urls: list[str] = field(default_factory=list)
    all_urls: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SkippedRow:
    """Metadata for rows excluded or skipped during sheet parsing."""

    sheet_row: int
    era: str
    name: str
    available_length: str
    reason: str


@dataclass(slots=True)
class SheetParseResult:
    """Parsed Unreleased sheet result with included and filtered rows."""

    entries: list[TrackEntry]
    excluded_non_yeat: list[SkippedRow]
    skipped_no_link: list[SkippedRow]
    total_matching_length: int
    released_exports: list[TrackEntry] = field(default_factory=list)


def extract_pillows_id(url: str) -> str | None:
    """Extract the 32-hex file ID from a pillows.su or pillowcase.su URL."""
    m = _PILLOWS_RE.search(url)
    return m.group(1).lower() if m else None


def extract_imgur_code(url: str) -> str | None:
    """Extract the short code from an imgur.gg file page URL."""
    m = _IMGUR_RE.search(url)
    return m.group(1) if m else None


def is_released_file_export(track_type: str, notes: str) -> bool:
    """Return True when an Unreleased row is just an OG file / final master of a release."""
    tt = (track_type or "").strip().lower()
    if tt == "og file":
        return True
    if tt in {"master", "og"} and _EXPORT_NOTE_RE.search(notes or ""):
        return True
    return False


def _clean_title_for_match(text: str) -> str:
    s = unicodedata.normalize("NFKD", text)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = _VER_BRACKET_RE.sub("", s)
    s = _ANY_CREDIT_RE.sub("", s)
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"['\"]", "", s)
    return re.sub(r"[^a-zA-Z0-9]+", " ", s).strip().lower()


def extract_title_tokens(full_name_cell: str, notes: str = "") -> set[str]:
    """Extract normalized title, alt-titles, and quoted release titles."""
    tokens: set[str] = set()
    lines = [line.strip() for line in (full_name_cell or "").splitlines() if line.strip()]
    if lines:
        first = _clean_title_for_match(lines[0])
        if first:
            tokens.add(first)
        if " - " in lines[0]:
            after_dash = _clean_title_for_match(lines[0].split(" - ", 1)[1])
            if after_dash:
                tokens.add(after_dash)
        for line in lines[1:]:
            if line.startswith("(") and line.endswith(")") and not _CREDIT_PAREN_RE.match(line):
                for part in line[1:-1].split(","):
                    tok = _clean_title_for_match(part)
                    if tok:
                        tokens.add(tok)
    if notes:
        for q in _QUOTED_NOTE_RE.findall(notes):
            tok = _clean_title_for_match(q)
            if tok:
                tokens.add(tok)
    return tokens


def match_export_to_released(
    entry_name_cell: str,
    entry_notes: str,
    entry_era: str,
    released_rows: list[TrackEntry],
) -> TrackEntry | None:
    """Match an Unreleased OG File / Master / Pre-mp3cut row to its Released row."""
    toks = extract_title_tokens(entry_name_cell, entry_notes)
    if not toks:
        return None
    u_era = _clean_title_for_match(entry_era)

    candidates: list[TrackEntry] = []
    for r in released_rows:
        r_toks = extract_title_tokens(r.full_name_cell or r.name)
        if toks & r_toks:
            candidates.append(r)

    if not candidates:
        return None

    if u_era:
        era_matches = [
            c
            for c in candidates
            if _clean_title_for_match(c.era) == u_era
            or (
                _clean_title_for_match(c.era)
                and (
                    _clean_title_for_match(c.era) in u_era
                    or u_era in _clean_title_for_match(c.era)
                )
            )
        ]
        if era_matches:
            return era_matches[0]
    return candidates[0]


def format_display_name(full_name_cell: str) -> str:
    """Format a track title, enriching untitled '???' rows with alt names."""
    lines = [line.strip() for line in full_name_cell.splitlines() if line.strip()]
    if not lines:
        return "Unknown"

    base_name = lines[0]
    if not _UNTITLED_RE.match(base_name):
        return base_name

    parens = [
        line for line in lines[1:] if line.startswith("(") and line.endswith(")")
    ]
    if not parens:
        return base_name

    non_credit = [p for p in parens if not _CREDIT_PAREN_RE.match(p)]
    chosen = non_credit[0] if non_credit else parens[0]
    return f"{base_name} {chosen}"


def has_yeat_vocals(name_cell: str) -> bool:
    """Return True when the track credits Yeat as an artist or featured vocalist.

    Rows formatted as ``OtherArtist - Title`` without Yeat as a primary artist or
    ``(feat./ft./with Yeat)``—such as solo demos, reference tracks, or tracks only
    co-produced by Yeat—are excluded.
    """
    lines = [line.strip() for line in name_cell.splitlines() if line.strip()]
    if not lines:
        return False
    first_line = lines[0]
    if " - " not in first_line:
        return True

    artist_prefix = first_line.split(" - ", 1)[0]
    name_no_prod = _PROD_PAREN_RE.sub("", name_cell)
    return bool(
        _YEAT_WORD_RE.search(artist_prefix) or _YEAT_FEAT_RE.search(name_no_prod)
    )


def _normalize_header(text: str) -> str:
    first = text.splitlines()[0].strip().lower() if text else ""
    return re.sub(r"\s+", " ", first)


def _locate_columns(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    """Find the header row and map canonical column names to indices."""
    expected = {
        "era": "era",
        "name": "name",
        "notes": "notes",
        "track length": "track_length",
        "file date": "file_date",
        "first preview": "first_preview",
        "leak date": "leak_date",
        "og file leak date": "og_file_leak_date",
        "type": "track_type",
        "available length": "available_length",
        "quality": "quality",
        "link(s)": "links",
    }
    for row_idx, row in enumerate(rows[:25]):
        mapping: dict[str, int] = {}
        for col_idx, cell in enumerate(row):
            norm = _normalize_header(cell)
            for prefix, key in expected.items():
                if norm == prefix or norm.startswith(prefix):
                    mapping.setdefault(key, col_idx)
        if "name" in mapping and "available_length" in mapping and "links" in mapping:
            return row_idx, mapping
    raise ValueError("Could not locate Unreleased sheet header columns in CSV.")


def _cell(row: list[str], col_map: dict[str, int], key: str) -> str:
    idx = col_map.get(key)
    if idx is None or idx >= len(row):
        return ""
    return row[idx].strip()


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def parse_unreleased_csv(
    csv_text: str,
    allowed_lengths: frozenset[str] | None = None,
    exclude_released_exports: bool = True,
) -> SheetParseResult:
    """Parse Unreleased sheet CSV into grouped, filtered TrackEntry items."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        raise ValueError("Empty CSV received from Google Sheets.")

    allowed = (
        allowed_lengths if allowed_lengths is not None else ALLOWED_AVAILABLE_LENGTH
    )
    header_idx, col_map = _locate_columns(rows)
    entries: list[TrackEntry] = []
    released_exports: list[TrackEntry] = []
    excluded_non_yeat: list[SkippedRow] = []
    skipped_no_link: list[SkippedRow] = []
    total_matching_length = 0

    for offset, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        avail = _cell(row, col_map, "available_length")
        if avail not in allowed:
            continue
        total_matching_length += 1

        full_name_cell = _cell(row, col_map, "name")
        display_name = format_display_name(full_name_cell)
        era = _cell(row, col_map, "era")

        if not has_yeat_vocals(full_name_cell):
            excluded_non_yeat.append(
                SkippedRow(
                    sheet_row=offset,
                    era=era,
                    name=display_name,
                    available_length=avail,
                    reason="no_yeat_credit",
                )
            )
            continue

        links_cell = _cell(row, col_map, "links")
        all_urls = _dedupe_preserve(_URL_RE.findall(links_cell))
        pillows_ids = _dedupe_preserve(
            [pid for url in all_urls if (pid := extract_pillows_id(url)) is not None]
        )
        imgur_codes = _dedupe_preserve(
            [code for url in all_urls if (code := extract_imgur_code(url)) is not None]
        )
        imgur_urls = [f"https://imgur.gg/f/{code}" for code in imgur_codes]

        common_kwargs = {
            "sheet_row": offset,
            "era": era,
            "name": display_name,
            "full_name_cell": full_name_cell,
            "notes": _cell(row, col_map, "notes"),
            "track_length": _cell(row, col_map, "track_length"),
            "file_date": _cell(row, col_map, "file_date"),
            "first_preview": _cell(row, col_map, "first_preview"),
            "leak_date": _cell(row, col_map, "leak_date"),
            "og_file_leak_date": _cell(row, col_map, "og_file_leak_date"),
            "track_type": _cell(row, col_map, "track_type"),
            "available_length": avail,
            "quality": _cell(row, col_map, "quality"),
            "all_urls": all_urls,
        }

        target_list = (
            released_exports
            if exclude_released_exports
            and is_released_file_export(
                common_kwargs["track_type"], common_kwargs["notes"]
            )
            else entries
        )

        if pillows_ids:
            group_key = f"song:pillows:{pillows_ids[0]}"
            link_count = len(pillows_ids)
            for idx, pid in enumerate(pillows_ids, start=1):
                target_list.append(
                    TrackEntry(
                        source_key=f"pillows:{pid}",
                        primary_url=f"https://pillows.su/f/{pid}",
                        group_key=group_key,
                        link_index=idx,
                        link_count=link_count,
                        fallback_urls=list(imgur_urls),
                        **common_kwargs,
                    )
                )
        elif imgur_codes:
            group_key = f"song:imgur:{imgur_codes[0]}"
            link_count = len(imgur_codes)
            for idx, code in enumerate(imgur_codes, start=1):
                target_list.append(
                    TrackEntry(
                        source_key=f"imgur:{code}",
                        primary_url=f"https://imgur.gg/f/{code}",
                        group_key=group_key,
                        link_index=idx,
                        link_count=link_count,
                        fallback_urls=[],
                        **common_kwargs,
                    )
                )
        else:
            skipped_no_link.append(
                SkippedRow(
                    sheet_row=offset,
                    era=era,
                    name=display_name,
                    available_length=avail,
                    reason=links_cell or "no_supported_link",
                )
            )

    return SheetParseResult(
        entries=entries,
        excluded_non_yeat=excluded_non_yeat,
        skipped_no_link=skipped_no_link,
        total_matching_length=total_matching_length,
        released_exports=released_exports,
    )


async def fetch_unreleased_tracks(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = DEFAULT_SHEET_GID,
    timeout: float = 30.0,
    allowed_lengths: frozenset[str] | None = None,
    exclude_released_exports: bool = True,
) -> SheetParseResult:
    """Download the Unreleased Google Sheet CSV export and parse filtered tracks."""
    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=csv&gid={gid}"
    )
    headers = {"User-Agent": "Mozilla/5.0"}
    async with httpx.AsyncClient(
        headers=headers, follow_redirects=True, timeout=timeout, http2=False
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    return parse_unreleased_csv(
        resp.text,
        allowed_lengths=allowed_lengths,
        exclude_released_exports=exclude_released_exports,
    )


def _locate_released_columns(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    """Find the header row and map canonical column names for the Released tab."""
    expected = {
        "rec. era": "rec_era",
        "rel. era": "rel_era",
        "name": "name",
        "notes": "notes",
        "track length": "track_length",
        "date": "date",
        "type": "track_type",
        "streaming": "streaming",
        "link(s)": "links",
    }
    for row_idx, row in enumerate(rows[:25]):
        mapping: dict[str, int] = {}
        for col_idx, cell in enumerate(row):
            norm = _normalize_header(cell)
            for prefix, key in expected.items():
                if norm == prefix or norm.startswith(prefix):
                    mapping.setdefault(key, col_idx)
        if "name" in mapping and "track_type" in mapping and "links" in mapping:
            return row_idx, mapping
    raise ValueError("Could not locate Released sheet header columns in CSV.")


def _pick_ytdlp_url(urls: list[str]) -> str | None:
    """Return the first SoundCloud or YouTube URL suitable for yt-dlp fallback."""
    for u in urls:
        host = urlparse(u).netloc.lower()
        if any(
            host == dom or host.endswith(f".{dom}")
            for dom in ("soundcloud.com", "youtube.com", "youtu.be")
        ):
            return u
    return None


def parse_released_csv(
    csv_text: str,
    sheet_gid: str = RELEASED_SHEET_GID,
    include_ytdlp: bool = True,
) -> SheetParseResult:
    """Parse the Released tab CSV into Yeat TrackEntry items."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        raise ValueError("Empty CSV received from Released tab.")

    header_idx, col_map = _locate_released_columns(rows)
    entries: list[TrackEntry] = []
    excluded_non_yeat: list[SkippedRow] = []
    skipped_no_link: list[SkippedRow] = []
    total_matching = 0

    for offset, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        track_type = _cell(row, col_map, "track_type")
        full_name_cell = _cell(row, col_map, "name")
        if not track_type or len(track_type) > 40 or not full_name_cell:
            continue

        total_matching += 1
        display_name = format_display_name(full_name_cell)
        rel_era = _cell(row, col_map, "rel_era")
        rec_era = _cell(row, col_map, "rec_era")
        era = rel_era or rec_era

        if not has_yeat_vocals(full_name_cell):
            excluded_non_yeat.append(
                SkippedRow(
                    sheet_row=offset,
                    era=era,
                    name=display_name,
                    available_length="Released",
                    reason="no_yeat_credit",
                )
            )
            continue

        links_cell = _cell(row, col_map, "links")
        all_urls = _dedupe_preserve(_URL_RE.findall(links_cell))
        pillows_ids = _dedupe_preserve(
            [pid for url in all_urls if (pid := extract_pillows_id(url)) is not None]
        )
        imgur_codes = _dedupe_preserve(
            [code for url in all_urls if (code := extract_imgur_code(url)) is not None]
        )
        imgur_urls = [f"https://imgur.gg/f/{code}" for code in imgur_codes]
        streaming = _cell(row, col_map, "streaming")
        rel_date = _cell(row, col_map, "date")

        common_kwargs = {
            "sheet_row": offset,
            "era": era,
            "name": display_name,
            "full_name_cell": full_name_cell,
            "notes": _cell(row, col_map, "notes"),
            "track_length": _cell(row, col_map, "track_length"),
            "file_date": rel_date,
            "first_preview": "",
            "leak_date": rel_date,
            "og_file_leak_date": "N/A",
            "track_type": track_type,
            "available_length": "Released",
            "quality": streaming or "Released",
            "sheet_tab": "Released",
            "sheet_gid": sheet_gid,
            "all_urls": all_urls,
        }

        if pillows_ids:
            group_key = f"song:pillows:{pillows_ids[0]}"
            link_count = len(pillows_ids)
            for idx, pid in enumerate(pillows_ids, start=1):
                entries.append(
                    TrackEntry(
                        source_key=f"pillows:{pid}",
                        primary_url=f"https://pillows.su/f/{pid}",
                        group_key=group_key,
                        link_index=idx,
                        link_count=link_count,
                        fallback_urls=list(imgur_urls),
                        **common_kwargs,
                    )
                )
        elif imgur_codes:
            group_key = f"song:imgur:{imgur_codes[0]}"
            link_count = len(imgur_codes)
            for idx, code in enumerate(imgur_codes, start=1):
                entries.append(
                    TrackEntry(
                        source_key=f"imgur:{code}",
                        primary_url=f"https://imgur.gg/f/{code}",
                        group_key=group_key,
                        link_index=idx,
                        link_count=link_count,
                        fallback_urls=[],
                        **common_kwargs,
                    )
                )
        elif include_ytdlp and (yt_url := _pick_ytdlp_url(all_urls)) is not None:
            digest = hashlib.sha1(yt_url.encode("utf-8")).hexdigest()[:16]
            entries.append(
                TrackEntry(
                    source_key=f"ytdlp:{digest}",
                    primary_url=yt_url,
                    group_key=f"song:ytdlp:{digest}",
                    link_index=1,
                    link_count=1,
                    fallback_urls=[],
                    **common_kwargs,
                )
            )
        else:
            skipped_no_link.append(
                SkippedRow(
                    sheet_row=offset,
                    era=era,
                    name=display_name,
                    available_length="Released",
                    reason=links_cell or "no_supported_link",
                )
            )

    return SheetParseResult(
        entries=entries,
        excluded_non_yeat=excluded_non_yeat,
        skipped_no_link=skipped_no_link,
        total_matching_length=total_matching,
    )


async def fetch_released_tracks(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = RELEASED_SHEET_GID,
    timeout: float = 30.0,
    include_ytdlp: bool = True,
) -> SheetParseResult:
    """Download the Released Google Sheet CSV export and parse filtered tracks."""
    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=csv&gid={gid}"
    )
    headers = {"User-Agent": "Mozilla/5.0"}
    async with httpx.AsyncClient(
        headers=headers, follow_redirects=True, timeout=timeout, http2=False
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    return parse_released_csv(
        resp.text, sheet_gid=gid, include_ytdlp=include_ytdlp
    )


def parse_all_released_yeat_rows(
    csv_text: str, sheet_gid: str = RELEASED_SHEET_GID
) -> list[TrackEntry]:
    """Return all Yeat rows from the Released tab (including Spotify/Apple-only rows)."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        return []
    header_idx, col_map = _locate_released_columns(rows)
    out: list[TrackEntry] = []
    for offset, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        track_type = _cell(row, col_map, "track_type")
        full_name_cell = _cell(row, col_map, "name")
        if not track_type or len(track_type) > 40 or not full_name_cell:
            continue
        if not has_yeat_vocals(full_name_cell):
            continue
        rel_era = _cell(row, col_map, "rel_era")
        rec_era = _cell(row, col_map, "rec_era")
        era = rel_era or rec_era
        all_urls = _dedupe_preserve(_URL_RE.findall(_cell(row, col_map, "links")))
        rel_date = _cell(row, col_map, "date")
        out.append(
            TrackEntry(
                source_key=f"released:row:{offset}",
                sheet_row=offset,
                era=era,
                name=format_display_name(full_name_cell),
                full_name_cell=full_name_cell,
                notes=_cell(row, col_map, "notes"),
                track_length=_cell(row, col_map, "track_length"),
                file_date=rel_date,
                first_preview="",
                leak_date=rel_date,
                og_file_leak_date="N/A",
                track_type=track_type,
                available_length="Released",
                quality=_cell(row, col_map, "streaming") or "Released",
                primary_url=all_urls[0] if all_urls else "",
                sheet_tab="Released",
                sheet_gid=sheet_gid,
                group_key=f"song:released:row:{offset}",
                all_urls=all_urls,
            )
        )
    return out


async def fetch_all_released_yeat_rows(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = RELEASED_SHEET_GID,
    timeout: float = 30.0,
) -> list[TrackEntry]:
    """Fetch all Yeat rows from the Released tab for local-rip metadata matching."""
    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=csv&gid={gid}"
    )
    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0"},
        follow_redirects=True,
        timeout=timeout,
        http2=False,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    return parse_all_released_yeat_rows(resp.text, sheet_gid=gid)
