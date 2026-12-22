"""Shared text normalization and song-identity matching helpers."""

from __future__ import annotations

import re
import unicodedata

# A filename line at the top of a Notes cell, such as "Rumored OG Filename: a" or
# "Alternate Filename (Partial): b...". Groups: label, qualifier, filename.
FILENAME_LINE_RE = re.compile(
    r"^((?:[a-z]+\s+){1,3}filenames?)(\s*\([^)]*\))?\s*:\s*(.*)$", re.IGNORECASE
)
_NORM_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_NORM_CREDIT_RE = re.compile(r"\((?:prod\.?|feat\.?|ft\.?|with\b)[^)]*\)", re.I)


def clean_plain_text(text: str) -> str:
    """Normalize text by stripping accents, quotes, and non-alphanumeric separators."""
    s = unicodedata.normalize("NFKD", text)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"['\"]", "", s)
    return re.sub(r"[^a-zA-Z0-9]+", " ", s).strip().lower()


def matches_ignoring_spaces(norm_query: str, norm_text: str) -> bool:
    """Return True if the query equals a run of whole words once spaces are dropped.

    Both arguments must already be normalized with ``clean_plain_text``. This finds
    "ho tel v2" for "hotel". Whole words only, so "them" does not find "the moon".
    """
    target = norm_query.replace(" ", "")
    if len(target) < 4:
        return False
    words = norm_text.split()
    for start in range(len(words)):
        joined = ""
        for word in words[start:]:
            joined += word
            if joined == target:
                return True
            if not target.startswith(joined):
                break
    return False


def norm_clean_title(text: str) -> str:
    """Strip bracket tags and credit parentheses, then normalize plain text."""
    s = _NORM_BRACKET_RE.sub("", text)
    s = _NORM_CREDIT_RE.sub("", s)
    return clean_plain_text(s)


def norm_name_tokens(full_name_cell: str) -> set[str]:
    """Extract normalized primary title and alt-title variants from a Name cell."""
    tokens: set[str] = set()
    lines = [line.strip() for line in (full_name_cell or "").splitlines() if line.strip()]
    if not lines:
        return tokens
    first = norm_clean_title(lines[0])
    if first:
        tokens.add(first)
    for line in lines[1:]:
        if line.startswith("(") and line.endswith(")") and not _NORM_CREDIT_RE.match(line):
            for part in line[1:-1].split(","):
                t = norm_clean_title(part)
                if t:
                    tokens.add(t)
    return tokens


def shares_song_identity_text(
    name_a: str, full_a: str, name_b: str, full_b: str
) -> bool:
    """Return True if two tracks share normalized song/alt-title tokens."""
    toks_a = norm_name_tokens(full_a or name_a)
    toks_b = norm_name_tokens(full_b or name_b)
    return bool(toks_a & toks_b)
