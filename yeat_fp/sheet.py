"""Google Sheets Unreleased tab parser, grouping, and Yeat track filter."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

import httpx

from .config import ALLOWED_AVAILABLE_LENGTH, DEFAULT_SHEET_GID, DEFAULT_SHEET_ID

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


def extract_pillows_id(url: str) -> str | None:
    """Extract the 32-hex file ID from a pillows.su or pillowcase.su URL."""
    m = _PILLOWS_RE.search(url)
    return m.group(1).lower() if m else None


def extract_imgur_code(url: str) -> str | None:
    """Extract the short code from an imgur.gg file page URL."""
    m = _IMGUR_RE.search(url)
    return m.group(1) if m else None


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
    )


async def fetch_unreleased_tracks(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = DEFAULT_SHEET_GID,
    timeout: float = 30.0,
    allowed_lengths: frozenset[str] | None = None,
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
    return parse_unreleased_csv(resp.text, allowed_lengths=allowed_lengths)
