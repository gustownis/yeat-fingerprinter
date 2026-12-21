"""Google Sheets Unreleased tab parser, grouping, and Yeat track filter."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

from .config import (
    ALLOWED_AVAILABLE_LENGTH,
    DEFAULT_SHEET_GID,
    DEFAULT_SHEET_ID,
    RELEASED_SHEET_GID,
)
from .text_utils import clean_plain_text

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
_FILENAME_LINE_RE = re.compile(
    r"^(?:og filename|alternate filename|possible og filename|digital download filename)",
    re.IGNORECASE,
)
_EXPORT_NOTE_RE = re.compile(
    r"(?:og file for|master(?: file)? (?:for|of)\b|"
    r"used in the [^\n.]{0,60}digital (?:album|ep|deluxe))",
    re.IGNORECASE,
)
_DEMO_EXPORT_NOTE_RE = re.compile(
    r"\bog file for (?:track \d+|single\b)",
    re.IGNORECASE,
)
_ALT_MASTER_EXCLUDE_RE = re.compile(
    r"\b(?:with an alternate mix|missing from the final version|with no outro|"
    r"unused [^\n.]{0,25}master|removed from the (?:final )?tracklist|"
    r"ultimately scrapped|was scrapped|original(?:,\s*unedited)? version of|"
    r"scrapped outro|seemingly without)\b",
    re.IGNORECASE,
)
# Verified 1:1 Released master exports whose tracker notes otherwise hit _ALT_MASTER_EXCLUDE_RE
PROMOTED_EXPORT_SOURCE_KEYS: frozenset[str] = frozenset({"imgur:gVkEGaC"})
_VER_BRACKET_RE = re.compile(r"\[v\d+(?:\s*[-–]\s*v?\d+)?\]", re.IGNORECASE)
_VER_NUM_RE = re.compile(r"\[v(\d+)\]", re.IGNORECASE)
_ANY_CREDIT_RE = re.compile(r"\((?:prod\.?|feat\.?|ft\.?|with\b)[^)]*\)", re.IGNORECASE)
_QUOTED_NOTE_RE = re.compile(r'["“]([^"”]{1,80})["”]')
_ORIG_TITLED_RE = re.compile(
    r"(?:originally|formerly|also)\s+(?:titled|called|named|known as)\s+[\"“][^\"”]+[\"”]",
    re.IGNORECASE,
)
_BY_ARTIST_RE = re.compile(
    r"\bby\s+([A-Za-z0-9®$!&.'\- ]{2,35}?)(?:\s+(?:featuring|feat\.?|ft\.?|and\s+Yeat|with\s+Yeat)|[,.]|$)",
    re.IGNORECASE,
)
_MMSS_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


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
    recording_era: str = ""
    group_key: str = ""
    link_index: int = 1
    link_count: int = 1
    fallback_urls: list[str] = field(default_factory=list)
    all_urls: list[str] = field(default_factory=list)
    quality_note: str = ""
    file_date_note: str = ""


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


def _lead_description_sentence(notes: str) -> str:
    """Return the first prose sentence from Notes, skipping filename headers."""
    lines = [line.strip() for line in (notes or "").splitlines() if line.strip()]
    desc_lines = [line for line in lines if not _FILENAME_LINE_RE.match(line)]
    if not desc_lines:
        return ""
    text = desc_lines[0]
    m = re.search(r'(?:\."|”|\.)(?:\s+|$)', text)
    return text[: m.end()].strip() if m else text


def _parse_mmss_sec(text: str) -> float | None:
    m = _MMSS_RE.match((text or "").strip())
    if not m:
        return None
    hours = int(m.group(1) or 0)
    mins = int(m.group(2))
    secs = int(m.group(3))
    return float(hours * 3600 + mins * 60 + secs)


def is_tracker_entry_unavailable(
    available_length: str,
    quality: str,
    sheet_tab: str = "Unreleased",
) -> bool:
    """Return True when a tracker entry has no leaked/available audio."""
    if (sheet_tab or "").strip().lower() == "released":
        return (quality or "").strip().lower() == "lost"
    avail_low = (available_length or "").strip().lower()
    qual_low = (quality or "").strip().lower()
    return avail_low in {"confirmed", "rumored"} or qual_low == "not available"


def match_promoted_export_key(
    source_key: str = "",
    all_urls: list[str] | tuple[str, ...] = (),
) -> str:
    """Return the matching PROMOTED_EXPORT_SOURCE_KEYS key if this row is allowlisted."""
    sk = (source_key or "").strip()
    if sk in PROMOTED_EXPORT_SOURCE_KEYS:
        return sk
    for url in all_urls:
        pid = extract_pillows_id(url)
        if pid and f"pillows:{pid}" in PROMOTED_EXPORT_SOURCE_KEYS:
            return f"pillows:{pid}"
        code = extract_imgur_code(url)
        if code and f"imgur:{code}" in PROMOTED_EXPORT_SOURCE_KEYS:
            return f"imgur:{code}"
    return ""


def is_released_file_export(
    track_type: str, notes: str, *, source_key: str = ""
) -> bool:
    """Return True when an Unreleased row is just an OG file / final master of a release."""
    if source_key and source_key in PROMOTED_EXPORT_SOURCE_KEYS:
        return True
    if "pre-mp3cut.net export" in (notes or "").lower():
        return False
    tt = (track_type or "").strip().lower()
    if tt == "og file":
        return True
    if tt == "demo":
        return bool(_DEMO_EXPORT_NOTE_RE.search(_lead_description_sentence(notes)))
    if tt == "master":
        if _ALT_MASTER_EXCLUDE_RE.search(notes or ""):
            return False
        return bool(_EXPORT_NOTE_RE.search(notes or ""))
    return False


def _clean_plain_text(text: str) -> str:
    return clean_plain_text(text)


def released_song_key(era: str, name: str, track_type: str = "") -> str:
    """Build a row-number-independent stable group_key for a Released song."""
    raw = f"{_clean_plain_text(era)}|{_clean_plain_text(name)}|{_clean_plain_text(track_type)}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"song:released:{digest}"


def _clean_title_for_match(text: str) -> str:
    s = _VER_BRACKET_RE.sub("", text)
    s = _ANY_CREDIT_RE.sub("", s)
    return _clean_plain_text(s)


def _split_artist_prefix(first_line: str) -> tuple[str, str]:
    if " - " in first_line:
        art, title = first_line.split(" - ", 1)
        return _clean_title_for_match(art), _clean_title_for_match(title)
    return "", _clean_title_for_match(first_line)


def _extract_prod_tokens(full_name_cell: str) -> set[str]:
    tokens: set[str] = set()
    for m in _PROD_PAREN_RE.findall(full_name_cell or ""):
        cleaned = _clean_title_for_match(re.sub(r"^\(prod\.?\s*", "", m, flags=re.I))
        for tok in cleaned.split():
            if len(tok) >= 3 and tok not in {"yeat", "and", "the"}:
                tokens.add(tok)
    return tokens


def _collaborator_tokens(artist_clean: str) -> set[str]:
    """Return non-Yeat artist names split from a cleaned artist prefix."""
    raw = re.sub(r"\b(?:lil\s+yeat|yeat|and|with|feat|ft)\b", " ", artist_clean)
    return {tok for tok in raw.split() if len(tok) >= 2}


def _canonical_label(value: str, allowed: Iterable[str]) -> str | None:
    """Match a sheet label ignoring case, so an editor's "full" still counts as "Full"."""
    low = value.strip().lower()
    return next((a for a in allowed if a.lower() == low), None)


def _extract_version_num(name: str) -> int | None:
    m = _VER_NUM_RE.search(name or "")
    return int(m.group(1)) if m else None


def _era_similarity(u_era_clean: str, lead_lower: str, r_era_clean: str) -> int:
    if not r_era_clean:
        return 0
    lead_clean = _clean_title_for_match(lead_lower)
    if re.search(rf"\b{re.escape(r_era_clean)}\b", lead_clean):
        return 40 + len(r_era_clean)
    if u_era_clean and r_era_clean == u_era_clean:
        return 30
    if u_era_clean and (
        re.search(rf"\b{re.escape(r_era_clean)}\b", u_era_clean)
        or re.search(rf"\b{re.escape(u_era_clean)}\b", r_era_clean)
    ):
        return 15
    return 0


def extract_title_tokens(full_name_cell: str, notes: str = "") -> set[str]:
    """Extract normalized title, alt-titles, and lead-sentence quoted release titles."""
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
        lead = _ORIG_TITLED_RE.sub("", _lead_description_sentence(notes))
        for q in _QUOTED_NOTE_RE.findall(lead):
            tok = _clean_title_for_match(q)
            if tok:
                tokens.add(tok)
    return tokens


@dataclass(slots=True)
class PreparedReleasedRow:
    """Precomputed normalized fields for fast export-to-Released matching."""

    index: int
    row: TrackEntry
    r_artist: str
    r_collab: set[str]
    r_primary: set[str]
    r_primary_compact: set[str]
    r_alt_toks: set[str]
    r_era_clean: str
    r_prod: set[str]
    r_meta_clean: str
    r_is_clean: bool
    r_is_physical: bool
    r_ver: int | None
    r_dur: float | None


class PreparedReleasedIndex:
    """Pre-indexed Released rows for O(1) candidate lookup in match_export_to_released."""

    def __init__(self, released_rows: list[TrackEntry]) -> None:
        self.rows: list[PreparedReleasedRow] = []
        self.by_exact: dict[str, list[PreparedReleasedRow]] = {}
        self.by_compact: dict[str, list[PreparedReleasedRow]] = {}

        for idx, r in enumerate(released_rows):
            r_lines = [
                line.strip()
                for line in (r.full_name_cell or r.name).splitlines()
                if line.strip()
            ]
            r_first = r_lines[0] if r_lines else ""
            r_artist, r_title_no_art = _split_artist_prefix(r_first)
            r_first_full = _clean_title_for_match(r_first)
            r_alt_toks: set[str] = set()
            for line in r_lines[1:]:
                if line.startswith("(") and line.endswith(")") and not _CREDIT_PAREN_RE.match(line):
                    for part in line[1:-1].split(","):
                        tok = _clean_title_for_match(part)
                        if tok:
                            r_alt_toks.add(tok)

            r_primary = {t for t in (r_first_full, r_title_no_art) if t}
            r_primary_compact = {t.replace(" ", "") for t in r_primary}
            r_notes_low = (r.notes or "").lower()

            prep = PreparedReleasedRow(
                index=idx,
                row=r,
                r_artist=r_artist,
                r_collab=_collaborator_tokens(r_artist) if r_artist else set(),
                r_primary=r_primary,
                r_primary_compact=r_primary_compact,
                r_alt_toks=r_alt_toks,
                r_era_clean=_clean_title_for_match(r.era or ""),
                r_prod=_extract_prod_tokens(r.full_name_cell or r.name),
                r_meta_clean=_clean_plain_text(f"{r.full_name_cell} {r.notes}"),
                r_is_clean=("clean edition" in r_notes_low or "clean version" in r_notes_low),
                r_is_physical=(
                    "physical" in (r.quality or "").lower()
                    or any(
                        k in r_notes_low
                        for k in ("physical edition", "physical copies", "physical cd")
                    )
                ),
                r_ver=_extract_version_num(r.name),
                r_dur=_parse_mmss_sec(r.track_length or ""),
            )
            self.rows.append(prep)
            for tok in r_primary | r_alt_toks:
                self.by_exact.setdefault(tok, []).append(prep)
            for ctok in r_primary_compact:
                self.by_compact.setdefault(ctok, []).append(prep)

    def candidates_for(
        self,
        exact_tokens: set[str],
        compact_tokens: set[str],
    ) -> list[PreparedReleasedRow]:
        seen: dict[int, PreparedReleasedRow] = {}
        for tok in exact_tokens:
            for prep in self.by_exact.get(tok, ()):
                seen[prep.index] = prep
        for ctok in compact_tokens:
            for prep in self.by_compact.get(ctok, ()):
                seen[prep.index] = prep
        return [seen[i] for i in sorted(seen)]


def match_export_to_released(
    entry_name_cell: str,
    entry_notes: str,
    entry_era: str,
    released_rows: list[TrackEntry],
    entry_track_length: str = "",
    *,
    prepared: PreparedReleasedIndex | None = None,
) -> TrackEntry | None:
    """Match an Unreleased OG File / Master / Pre-mp3cut row to its exact Released row."""
    notes = entry_notes or ""
    lead = _lead_description_sentence(notes)
    lead_no_orig = _ORIG_TITLED_RE.sub("", lead)
    lead_quoted = [
        tok
        for q in _QUOTED_NOTE_RE.findall(lead_no_orig)
        if (tok := _clean_title_for_match(q))
    ]

    lines = [line.strip() for line in (entry_name_cell or "").splitlines() if line.strip()]
    first_line = lines[0] if lines else ""
    u_artist, u_title_no_art = _split_artist_prefix(first_line)
    u_first_full = _clean_title_for_match(first_line)
    u_alt_toks: set[str] = set()
    for line in lines[1:]:
        if line.startswith("(") and line.endswith(")") and not _CREDIT_PAREN_RE.match(line):
            for part in line[1:-1].split(","):
                tok = _clean_title_for_match(part)
                if tok:
                    u_alt_toks.add(tok)

    if not u_artist:
        m_art = _BY_ARTIST_RE.search(lead)
        if m_art:
            cand_art = _clean_title_for_match(m_art.group(1))
            if cand_art and cand_art not in {"yeat", "lil yeat", "the producer"}:
                u_artist = cand_art

    u_collab = _collaborator_tokens(u_artist) if u_artist else set()
    u_prod = _extract_prod_tokens(entry_name_cell)
    u_era_clean = _clean_title_for_match(entry_era)
    u_dur = _parse_mmss_sec(entry_track_length)
    u_meta_clean: str | None = None
    notes_low = notes.lower()
    lead_low = lead.lower()
    wants_physical = bool(
        re.search(
            r"\b(?:physical edition|physical copies|physical cd|physical release|pressed onto the cds?)\b",
            notes_low,
        )
    )
    wants_clean = bool(
        re.search(r"\b(?:clean edition|clean version|clean mix)\b", notes_low)
    )
    wants_original_release = bool(
        re.search(
            r"\b(?:original mix|original unmastered|original release|stylized)\b",
            lead_low,
        )
    )
    wants_digital_final = bool(
        re.search(
            r"\b(?:used in the [^\n.]{0,60}digital|final mix|final master|"
            r"second and final master|streaming mix|master file for)\b",
            notes_low,
        )
        and not wants_physical
        and not wants_clean
        and not wants_original_release
    )
    u_track_nums = set(re.findall(r"\btrack\s+(\d+)\s+on\b", notes_low))
    u_is_solo = "solo version" in notes_low
    u_with_toks: set[str] = set()
    for m_feat in re.finditer(
        r"\b(?:with|featuring|feat\.?|ft\.?)\s+([a-z0-9®$!&.'\- ]{2,40})",
        f"{entry_name_cell} {notes}".lower(),
    ):
        for tok in _clean_plain_text(m_feat.group(1)).split():
            if len(tok) >= 3 and tok not in {"yeat", "the", "and", "his", "her", "extra", "alternate"}:
                u_with_toks.add(tok)

    rel_index = prepared if prepared is not None else PreparedReleasedIndex(released_rows)
    exact_lookup: set[str] = set(lead_quoted)
    exact_lookup.update(u_alt_toks)
    if u_first_full:
        exact_lookup.add(u_first_full)
    if u_title_no_art:
        exact_lookup.add(u_title_no_art)
    compact_lookup: set[str] = set()
    if lead_quoted:
        compact_lookup.add(lead_quoted[0].replace(" ", ""))
    if u_title_no_art:
        compact_lookup.add(u_title_no_art.replace(" ", ""))

    best_score = -10**9
    best_row: TrackEntry | None = None

    for prep in rel_index.candidates_for(exact_lookup, compact_lookup):
        r = prep.row
        r_primary = prep.r_primary
        r_primary_compact = prep.r_primary_compact
        r_alt_toks = prep.r_alt_toks

        title_score = 0
        if lead_quoted:
            if lead_quoted[0] in r_primary:
                title_score = 120
            elif lead_quoted[0].replace(" ", "") in r_primary_compact:
                title_score = 112
            elif any(q in r_primary for q in lead_quoted[1:]):
                title_score = 95
            elif lead_quoted[0] in r_alt_toks:
                title_score = 85
        if title_score == 0:
            if u_first_full and u_first_full in r_primary:
                title_score = 100
            elif u_title_no_art and u_title_no_art in r_primary:
                title_score = 96
            elif u_title_no_art and u_title_no_art.replace(" ", "") in r_primary_compact:
                title_score = 90
            elif u_alt_toks & r_primary:
                title_score = 80
            elif u_alt_toks & r_alt_toks:
                title_score = 65

        if title_score == 0:
            continue

        # Artist compatibility check (supports collab prefixes like "Drake & Yeat")
        artist_score = 0
        r_collab = prep.r_collab
        r_artist = prep.r_artist
        if u_collab and r_collab:
            if u_collab & r_collab or u_artist in r_artist or r_artist in u_artist:
                artist_score = 35
            elif any(
                re.search(rf"\b{re.escape(tok)}\b", prep.r_meta_clean)
                for tok in u_collab
            ):
                if u_meta_clean is None:
                    u_meta_clean = _clean_plain_text(f"{entry_name_cell} {notes}")
                artist_score = (
                    25
                    if any(
                        re.search(rf"\b{re.escape(tok)}\b", u_meta_clean)
                        for tok in r_collab
                    )
                    else 15
                )
            else:
                continue
        elif u_collab and not r_collab:
            if any(re.search(rf"\b{re.escape(tok)}\b", prep.r_meta_clean) for tok in u_collab):
                artist_score = 15
            else:
                continue
        elif r_collab and not u_collab:
            if u_meta_clean is None:
                u_meta_clean = _clean_plain_text(f"{entry_name_cell} {notes}")
            if any(re.search(rf"\b{re.escape(tok)}\b", u_meta_clean) for tok in r_collab):
                artist_score = 15
            else:
                artist_score = -25

        e_score = _era_similarity(u_era_clean, lead_low, prep.r_era_clean)

        prod_score = 0
        if u_prod and prep.r_prod:
            prod_score = 22 if (u_prod & prep.r_prod) else -10

        r_ver = prep.r_ver
        ver_score = 0
        if wants_physical:
            ver_score += 45 if prep.r_is_physical else -20
        elif wants_clean:
            ver_score += 45 if prep.r_is_clean else -20
        elif wants_original_release:
            if r_ver == 1:
                ver_score += 25
            elif r_ver is not None and r_ver >= 2:
                ver_score -= 15
        elif wants_digital_final:
            if prep.r_is_clean or prep.r_is_physical:
                ver_score -= 45
            elif r_ver is not None and r_ver >= 2:
                ver_score += 20
            elif (r.track_type or "").strip().lower() == "updated mix":
                ver_score += 15
        elif prep.r_is_clean or prep.r_is_physical:
            ver_score -= 45

        r_notes_low = (r.notes or "").lower()
        r_track_nums = set(re.findall(r"\btrack\s+(\d+)\s+on\b", r_notes_low))
        if u_track_nums and r_track_nums:
            ver_score += 15 if (u_track_nums & r_track_nums) else -15

        if u_is_solo and "solo version" in r_notes_low:
            ver_score += 15
        if u_with_toks:
            for m_lack in re.finditer(
                r"\b(?:lacks vocals from|without|prior to)\s+([a-z0-9®$!&.'\- ]{2,40})",
                r_notes_low,
            ):
                lack_toks = {
                    tok
                    for tok in _clean_plain_text(m_lack.group(1)).split()
                    if len(tok) >= 3
                }
                if lack_toks & u_with_toks:
                    ver_score -= 30
                    break

        dur_score = 0
        r_dur = prep.r_dur
        if u_dur and r_dur:
            diff = abs(u_dur - r_dur)
            if diff <= 8:
                dur_score = 15
            elif diff <= 20:
                dur_score = 5
            elif diff > 40:
                dur_score = -35

        total = title_score + artist_score + e_score + prod_score + ver_score + dur_score
        if total > best_score:
            best_score = total
            best_row = r

    return best_row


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
    include_ytdlp: bool = False,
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
        avail = _canonical_label(_cell(row, col_map, "available_length"), allowed)
        if avail is None:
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

        promoted_key = match_promoted_export_key(all_urls=all_urls)
        target_list = (
            released_exports
            if exclude_released_exports
            and is_released_file_export(
                common_kwargs["track_type"],
                common_kwargs["notes"],
                source_key=promoted_key,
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
        elif (
            include_ytdlp
            and not is_tracker_entry_unavailable(avail, common_kwargs["quality"], "Unreleased")
            and (yt_urls := _pick_ytdlp_urls(all_urls))
        ):
            yt_url = yt_urls[0]
            digest = hashlib.sha1(yt_url.encode("utf-8")).hexdigest()[:16]
            target_list.append(
                TrackEntry(
                    source_key=f"ytdlp:{digest}",
                    primary_url=yt_url,
                    group_key=f"song:ytdlp:{digest}",
                    link_index=1,
                    link_count=1,
                    fallback_urls=yt_urls[1:],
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


_CSV_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_CSV_CACHE_TTL_SEC = 30.0


async def _fetch_sheet_csv(
    sheet_id: str,
    gid: str,
    *,
    timeout: float = 60.0,
    retries: int = 3,
    use_cache: bool = True,
) -> str:
    """Fetch a Google Sheet CSV export with retry/backoff and a short TTL cache."""
    cache_key = (sheet_id, gid)
    now = time.monotonic()
    if use_cache:
        cached = _CSV_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) <= _CSV_CACHE_TTL_SEC:
            return cached[1]

    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=csv&gid={gid}"
    )
    headers = {"User-Agent": "Mozilla/5.0"}
    last_exc: Exception | None = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            async with httpx.AsyncClient(
                headers=headers, follow_redirects=True, timeout=timeout, http2=False
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
            text = resp.text
            if use_cache:
                _CSV_CACHE[cache_key] = (time.monotonic(), text)
            return text
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            code = exc.response.status_code
            if code < 500 and code != 429:
                raise
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
        if attempt + 1 < attempts:
            await asyncio.sleep(float(2**attempt))

    assert last_exc is not None
    raise last_exc


async def fetch_unreleased_tracks(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = DEFAULT_SHEET_GID,
    timeout: float = 60.0,
    allowed_lengths: frozenset[str] | None = None,
    exclude_released_exports: bool = True,
    include_ytdlp: bool = False,
    use_cache: bool = True,
) -> SheetParseResult:
    """Download the Unreleased Google Sheet CSV export and parse filtered tracks."""
    csv_text = await _fetch_sheet_csv(sheet_id, gid, timeout=timeout, use_cache=use_cache)
    return parse_unreleased_csv(
        csv_text,
        allowed_lengths=allowed_lengths,
        exclude_released_exports=exclude_released_exports,
        include_ytdlp=include_ytdlp,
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


def _pick_ytdlp_urls(urls: list[str]) -> list[str]:
    """Return all SoundCloud or YouTube URLs suitable for yt-dlp fallback, in order."""
    out: list[str] = []
    for u in urls:
        host = urlparse(u).netloc.lower()
        if any(
            host == dom or host.endswith(f".{dom}")
            for dom in ("soundcloud.com", "youtube.com", "youtu.be")
        ):
            if u not in out:
                out.append(u)
    return out


def _pick_ytdlp_url(urls: list[str]) -> str | None:
    """Return the first SoundCloud or YouTube URL suitable for yt-dlp fallback."""
    picked = _pick_ytdlp_urls(urls)
    return picked[0] if picked else None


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
            "recording_era": rec_era,
            "all_urls": all_urls,
        }

        stable_gk = released_song_key(era, display_name, track_type)

        if pillows_ids:
            # Released rows represent a single song; extra pillows links are mirrors/formats.
            extra_pillows = [f"https://pillows.su/f/{pid}" for pid in pillows_ids[1:]]
            entries.append(
                TrackEntry(
                    source_key=f"pillows:{pillows_ids[0]}",
                    primary_url=f"https://pillows.su/f/{pillows_ids[0]}",
                    group_key=stable_gk,
                    link_index=1,
                    link_count=1,
                    fallback_urls=[*extra_pillows, *imgur_urls],
                    **common_kwargs,
                )
            )
        elif imgur_codes:
            entries.append(
                TrackEntry(
                    source_key=f"imgur:{imgur_codes[0]}",
                    primary_url=f"https://imgur.gg/f/{imgur_codes[0]}",
                    group_key=stable_gk,
                    link_index=1,
                    link_count=1,
                    fallback_urls=list(imgur_urls[1:]),
                    **common_kwargs,
                )
            )
        elif include_ytdlp and (yt_urls := _pick_ytdlp_urls(all_urls)):
            yt_url = yt_urls[0]
            digest = hashlib.sha1(yt_url.encode("utf-8")).hexdigest()[:16]
            entries.append(
                TrackEntry(
                    source_key=f"ytdlp:{digest}",
                    primary_url=yt_url,
                    group_key=stable_gk,
                    link_index=1,
                    link_count=1,
                    fallback_urls=yt_urls[1:],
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
    timeout: float = 60.0,
    include_ytdlp: bool = True,
    use_cache: bool = True,
) -> SheetParseResult:
    """Download the Released Google Sheet CSV export and parse filtered tracks."""
    csv_text = await _fetch_sheet_csv(sheet_id, gid, timeout=timeout, use_cache=use_cache)
    return parse_released_csv(
        csv_text, sheet_gid=gid, include_ytdlp=include_ytdlp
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
        display_name = format_display_name(full_name_cell)
        stable_gk = released_song_key(era, display_name, track_type)
        out.append(
            TrackEntry(
                source_key=f"released:{stable_gk}",
                sheet_row=offset,
                era=era,
                name=display_name,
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
                recording_era=rec_era,
                group_key=stable_gk,
                all_urls=all_urls,
            )
        )
    return out


async def fetch_all_released_yeat_rows(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = RELEASED_SHEET_GID,
    timeout: float = 60.0,
    use_cache: bool = True,
) -> list[TrackEntry]:
    """Fetch all Yeat rows from the Released tab for local-rip metadata matching."""
    csv_text = await _fetch_sheet_csv(sheet_id, gid, timeout=timeout, use_cache=use_cache)
    return parse_all_released_yeat_rows(csv_text, sheet_gid=gid)


_ALL_UNRELEASED_AVAIL_VALUES = frozenset(
    {
        "OG File",
        "Full",
        "Edited",
        "Partial",
        "Snippet",
        "Tagged",
        "Confirmed",
        "Rumored",
        "Beat Only",
    }
)


def parse_all_unreleased_yeat_rows(
    csv_text: str, sheet_gid: str = DEFAULT_SHEET_GID
) -> list[TrackEntry]:
    """Return all Yeat rows from the Unreleased tab (including Confirmed/Link Needed rows)."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        return []
    header_idx, col_map = _locate_columns(rows)
    out: list[TrackEntry] = []
    for offset, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        avail = _canonical_label(
            _cell(row, col_map, "available_length"), _ALL_UNRELEASED_AVAIL_VALUES
        )
        if avail is None:
            continue
        era = _cell(row, col_map, "era")
        full_name_cell = _cell(row, col_map, "name")
        track_type = _cell(row, col_map, "track_type")
        if not era or not full_name_cell or len(track_type) > 40:
            continue
        if not has_yeat_vocals(full_name_cell):
            continue
        display_name = format_display_name(full_name_cell)
        all_urls = _dedupe_preserve(_URL_RE.findall(_cell(row, col_map, "links")))
        pillows_ids = _dedupe_preserve(
            [pid for url in all_urls if (pid := extract_pillows_id(url)) is not None]
        )
        group_key = (
            f"song:pillows:{pillows_ids[0]}"
            if pillows_ids
            else f"song:unreleased:row:{offset}"
        )
        out.append(
            TrackEntry(
                source_key=f"unreleased:row:{offset}",
                sheet_row=offset,
                era=era,
                name=display_name,
                full_name_cell=full_name_cell,
                notes=_cell(row, col_map, "notes"),
                track_length=_cell(row, col_map, "track_length"),
                file_date=_cell(row, col_map, "file_date"),
                first_preview=_cell(row, col_map, "first_preview"),
                leak_date=_cell(row, col_map, "leak_date"),
                og_file_leak_date=_cell(row, col_map, "og_file_leak_date"),
                track_type=track_type,
                available_length=avail,
                quality=_cell(row, col_map, "quality"),
                primary_url=all_urls[0] if all_urls else "",
                sheet_tab="Unreleased",
                sheet_gid=sheet_gid,
                group_key=group_key,
                all_urls=all_urls,
            )
        )
    return out


_TIER3_ALT_TRACK_TYPES = frozenset({"master", "demo", "og file", "og"})
_ALT_VERSION_NOTE_RE = re.compile(
    r"(?:original|earlier|alternate|demo|og|master|mix|version)\b[^\n.]{0,70}\b(?:of|for)\b[^\n.\"]{0,55}[\"“]([^\"”]{1,80})[\"”]",
    re.IGNORECASE,
)


def _entry_direct_source_keys(entry: TrackEntry) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for url in (entry.primary_url, *entry.all_urls):
        if not url:
            continue
        pid = extract_pillows_id(url)
        if pid:
            sk = f"pillows:{pid}"
            if sk not in seen:
                seen.add(sk)
                keys.append(sk)
            continue
        code = extract_imgur_code(url)
        if code:
            sk = f"imgur:{code}"
            if sk not in seen:
                seen.add(sk)
                keys.append(sk)
    return keys


def build_tracker_link_maps(
    unrel_rows: list[TrackEntry],
    rel_rows: list[TrackEntry],
    *,
    db_by_source_key: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build bidirectional Unreleased <-> Released link maps."""
    prep = PreparedReleasedIndex(rel_rows)
    rel_by_row: dict[int, TrackEntry] = {r.sheet_row: r for r in rel_rows}
    prep_by_row: dict[int, PreparedReleasedRow] = {
        p.row.sheet_row: p for p in prep.rows
    }

    rel_by_direct_key: dict[str, TrackEntry] = {}
    rel_groups_raw: dict[tuple[str, str, str], list[TrackEntry]] = {}
    for r in rel_rows:
        for sk in _entry_direct_source_keys(r):
            rel_by_direct_key.setdefault(sk, r)
        art, base_title = _split_artist_prefix(r.name or "")
        if base_title:
            gkey = (_clean_title_for_match(r.era or ""), art, base_title)
            rel_groups_raw.setdefault(gkey, []).append(r)
    rel_siblings_by_row: dict[int, list[TrackEntry]] = {}
    for grp in rel_groups_raw.values():
        if len(grp) > 1:
            grp_sorted = sorted(grp, key=lambda x: x.sheet_row)
            for member in grp_sorted:
                rel_siblings_by_row[member.sheet_row] = grp_sorted
    if db_by_source_key:
        for sk, info in db_by_source_key.items():
            if str(info.get("sheet_tab") or "").lower() != "released":
                continue
            r_row = int(info.get("sheet_row") or 0)
            if sk.startswith(("pillows:", "imgur:")) and r_row in rel_by_row:
                rel_by_direct_key.setdefault(sk, rel_by_row[r_row])

    unrel_to_rel: dict[int, dict[str, Any]] = {}
    unrel_to_rels: dict[int, list[dict[str, Any]]] = {}
    rel_to_unrel: dict[int, list[dict[str, Any]]] = {}

    def _record(
        u: TrackEntry,
        r: TrackEntry,
        *,
        relation: str,
        exact_audio: bool,
        matched_source_key: str = "",
        unavailable: bool = False,
    ) -> None:
        primary_link = {
            "rel_row": r.sheet_row,
            "relation": relation,
            "exact_audio": exact_audio,
            "matched_source_key": matched_source_key,
        }
        unrel_to_rel[u.sheet_row] = primary_link
        u_list = unrel_to_rels.setdefault(u.sheet_row, [])
        if not any(it["rel_row"] == r.sheet_row for it in u_list):
            u_list.append(primary_link)
        r_list = rel_to_unrel.setdefault(r.sheet_row, [])
        if not any(it["unrel_row"] == u.sheet_row for it in r_list):
            r_list.append(
                {
                    "unrel_row": u.sheet_row,
                    "relation": relation,
                    "exact_audio": exact_audio,
                    "matched_source_key": matched_source_key,
                    "unavailable": unavailable,
                }
            )
        siblings = rel_siblings_by_row.get(r.sheet_row) or []
        for sib in siblings:
            if sib.sheet_row == r.sheet_row:
                continue
            if not any(it["rel_row"] == sib.sheet_row for it in u_list):
                u_list.append(
                    {
                        "rel_row": sib.sheet_row,
                        "relation": "alt_version",
                        "exact_audio": False,
                        "matched_source_key": "",
                    }
                )
            sib_list = rel_to_unrel.setdefault(sib.sheet_row, [])
            if not any(it["unrel_row"] == u.sheet_row for it in sib_list):
                sib_list.append(
                    {
                        "unrel_row": u.sheet_row,
                        "relation": "alt_version",
                        "exact_audio": False,
                        "matched_source_key": "",
                        "unavailable": unavailable,
                    }
                )

    for u in unrel_rows:
        tt_low = (u.track_type or "").strip().lower()
        unavail = is_tracker_entry_unavailable(
            u.available_length, u.quality, "Unreleased"
        )

        # Tier 1: Exact shared direct audio file (never for OG rows or unavailable entries)
        if not unavail and tt_low != "og":
            matched_rel: TrackEntry | None = None
            matched_sk = ""
            for sk in _entry_direct_source_keys(u):
                cand = rel_by_direct_key.get(sk)
                if cand is not None:
                    matched_rel = cand
                    matched_sk = sk
                    break
            if matched_rel is not None:
                relation = "master_export" if tt_low == "master" else "og_file_export"
                _record(
                    u,
                    matched_rel,
                    relation=relation,
                    exact_audio=True,
                    matched_source_key=matched_sk,
                    unavailable=False,
                )
                continue

        # Tier 2: Released file export (OG File / Master / final export note; never OG type)
        is_exp = is_released_file_export(
            u.track_type,
            u.notes,
            source_key=match_promoted_export_key(u.source_key, u.all_urls),
        )
        if tt_low != "og" and is_exp:
            matched = match_export_to_released(
                u.full_name_cell or u.name,
                u.notes,
                u.era,
                rel_rows,
                entry_track_length=u.track_length,
                prepared=prep,
            )
            if matched is not None:
                u_dur = _parse_mmss_sec(u.track_length or "")
                r_dur = _parse_mmss_sec(matched.track_length or "")
                if u_dur is None or r_dur is None or abs(u_dur - r_dur) <= 40.0:
                    relation = "master_export" if tt_low == "master" else "og_file_export"
                    _record(
                        u,
                        matched,
                        relation=relation,
                        exact_audio=False,
                        unavailable=unavail,
                    )
                    continue

        # Tier 3: Strict alternate version / OG / demo of a Released song
        if tt_low in _TIER3_ALT_TRACK_TYPES:
            matched = match_export_to_released(
                u.full_name_cell or u.name,
                u.notes,
                u.era,
                rel_rows,
                entry_track_length=u.track_length,
                prepared=prep,
            )
            if matched is not None:
                prep_r = prep_by_row.get(matched.sheet_row)
                if prep_r is None:
                    continue
                lines = [
                    ln.strip()
                    for ln in (u.full_name_cell or u.name).splitlines()
                    if ln.strip()
                ]
                first_line = lines[0] if lines else ""
                u_artist, u_title_no_art = _split_artist_prefix(first_line)
                u_first_full = _clean_title_for_match(first_line)
                primary_title_match = False
                for cand_t in (u_first_full, u_title_no_art):
                    if not cand_t:
                        continue
                    if (
                        cand_t in prep_r.r_primary
                        or cand_t.replace(" ", "") in prep_r.r_primary_compact
                    ):
                        primary_title_match = True
                        break
                lead = _lead_description_sentence(u.notes)
                if not primary_title_match and lead:
                    for m_alt in _ALT_VERSION_NOTE_RE.finditer(lead):
                        quoted_t = _clean_title_for_match(m_alt.group(1))
                        if quoted_t and (
                            quoted_t in prep_r.r_primary
                            or quoted_t.replace(" ", "") in prep_r.r_primary_compact
                        ):
                            primary_title_match = True
                            break
                if not primary_title_match:
                    continue

                u_era_clean = _clean_title_for_match(u.era)
                u_prod = _extract_prod_tokens(u.full_name_cell or u.name)
                u_collab = _collaborator_tokens(u_artist) if u_artist else set()
                has_corroboration = (
                    _era_similarity(u_era_clean, lead.lower(), prep_r.r_era_clean) > 0
                    or bool(u_prod & prep_r.r_prod)
                    or bool(u_collab & prep_r.r_collab)
                    or any(
                        re.search(rf"\b{re.escape(tok)}\b", prep_r.r_meta_clean)
                        for tok in u_collab
                    )
                )
                if has_corroboration:
                    _record(
                        u,
                        matched,
                        relation="alt_version",
                        exact_audio=False,
                        unavailable=unavail,
                    )

    rel_rank = {"master_export": 0, "og_file_export": 1, "alt_version": 2}
    for items in rel_to_unrel.values():
        items.sort(
            key=lambda it: (
                0 if it["exact_audio"] else 1,
                rel_rank.get(str(it["relation"]), 3),
                1 if it["unavailable"] else 0,
                int(it["unrel_row"]),
            )
        )

    for items in unrel_to_rels.values():
        items.sort(
            key=lambda it: (0 if it["exact_audio"] else 1, int(it["rel_row"]))
        )

    return {
        "unrel_to_rel": unrel_to_rel,
        "unrel_to_rels": unrel_to_rels,
        "rel_to_unrel": rel_to_unrel,
    }


async def fetch_all_unreleased_yeat_rows(
    sheet_id: str = DEFAULT_SHEET_ID,
    gid: str = DEFAULT_SHEET_GID,
    timeout: float = 60.0,
    use_cache: bool = True,
) -> list[TrackEntry]:
    """Fetch all Yeat rows from the Unreleased tab for custom local-file attachment."""
    csv_text = await _fetch_sheet_csv(sheet_id, gid, timeout=timeout, use_cache=use_cache)
    return parse_all_unreleased_yeat_rows(csv_text, sheet_gid=gid)


_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")
_CELL_NOTES_CACHE: dict[tuple[str, str], tuple[float, dict[str, dict[int, str]]]] = {}
_CELL_NOTES_CACHE_TTL_SEC = 21600.0


def parse_xlsx_cell_notes(xlsx_bytes: bytes) -> dict[str, dict[int, str]]:
    """Extract Col K (audio properties) and Col E (file timestamps) cell notes from an XLSX export."""
    out: dict[str, dict[int, str]] = {"K": {}, "E": {}}
    if not xlsx_bytes:
        return out
    try:
        zf = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    except zipfile.BadZipFile:
        return out
    with zf:
        if "xl/comments1.xml" not in zf.namelist():
            return out
        root = ET.fromstring(zf.read("xl/comments1.xml"))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    for comment in root.findall(f".//{ns}comment"):
        ref = comment.attrib.get("ref", "")
        m = _CELL_REF_RE.match(ref)
        if not m:
            continue
        col, row_num = m.group(1), int(m.group(2))
        if row_num <= 1 or col not in out:
            continue
        txt = "".join(comment.itertext()).strip()
        if txt:
            out[col][row_num] = txt
    return out


async def fetch_unreleased_cell_notes(
    sheet_id: str | None = None,
    gid: str | None = None,
    *,
    use_cache: bool = True,
    retries: int = 2,
    timeout: float = 90.0,
) -> dict[str, dict[int, str]]:
    """Fetch single-tab XLSX export for Unreleased and parse Col K/E cell notes."""
    resolved_sid = (sheet_id or DEFAULT_SHEET_ID).strip()
    resolved_gid = (gid or DEFAULT_SHEET_GID).strip()
    cache_key = (resolved_sid, resolved_gid)
    now = time.monotonic()
    if use_cache:
        cached = _CELL_NOTES_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _CELL_NOTES_CACHE_TTL_SEC:
            return {"K": dict(cached[1]["K"]), "E": dict(cached[1]["E"])}

    url = f"https://docs.google.com/spreadsheets/d/{resolved_sid}/export?format=xlsx&gid={resolved_gid}"
    last_exc: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                resp = await client.get(url)
                resp.raise_for_status()
            if not zipfile.is_zipfile(io.BytesIO(resp.content)):
                raise zipfile.BadZipFile("Google returned a web page instead of the spreadsheet")
            parsed = parse_xlsx_cell_notes(resp.content)
            _CELL_NOTES_CACHE[cache_key] = (time.monotonic(), parsed)
            return {"K": dict(parsed["K"]), "E": dict(parsed["E"])}
        except (httpx.HTTPError, zipfile.BadZipFile, ET.ParseError) as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1))
    assert last_exc is not None
    raise last_exc
