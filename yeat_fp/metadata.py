"""Structured tracker metadata parsing, era covers, URL classification, and safe filenames."""

from __future__ import annotations

import functools
import json
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .sheet import extract_imgur_code, extract_pillows_id
from .text_utils import FILENAME_LINE_RE

_ERA_COVERS_PATH = Path(__file__).resolve().parent / "web" / "era_covers.json"

_VERSION_TAG_RE = re.compile(r"\[([^\[\]]+)\]")
_LEADING_TIER_RE = re.compile(r"^[\s\uFE0F\u200D]*([🏆⭐✨]+)\s*")
_LEADING_DECOR_RE = re.compile(r"^[^\w?#$!(.\"'`]+")
_PAREN_GROUP_RE = re.compile(r"\(([^()]*)\)")
_FEAT_PAREN_RE = re.compile(r"^(?:feat\.?|ft\.?|with)\s+(.+)$", re.IGNORECASE)
_PROD_PAREN_RE = re.compile(r"^prod(?:\.\s*|\s+)(?:by\s+)?(.+)$", re.IGNORECASE)
_UNTITLED_RE = re.compile(r"^\?\?\?")
_BASE_ERA_STRIP_RE = re.compile(r"\s*[\[\(].*$")
_ILLEGAL_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

_VALID_AUDIO_EXTS = frozenset(
    {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".mp4", ".aiff", ".alac"}
)


def _norm_era_key(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_text.lower().split())


@functools.lru_cache(maxsize=1)
def _load_era_covers() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    if not _ERA_COVERS_PATH.is_file():
        return {}, {}, {}
    try:
        raw = json.loads(_ERA_COVERS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}, {}
    if not isinstance(raw, dict):
        return {}, {}, {}

    exact: dict[str, str] = {}
    by_norm: dict[str, str] = {}
    by_base: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        url = val.strip()
        if not url:
            continue
        exact[key] = url
        nk = _norm_era_key(key)
        if nk and nk not in by_norm:
            by_norm[nk] = url
        bk = _norm_era_key(_BASE_ERA_STRIP_RE.sub("", key))
        if bk and bk not in by_base:
            by_base[bk] = url
    return exact, by_norm, by_base


def resolve_era_cover(era: str) -> str:
    """Resolve an era string to its cover art URL using exact, normalized, or base-era match."""
    clean_era = (era or "").strip()
    if not clean_era:
        return ""
    exact, by_norm, by_base = _load_era_covers()
    if clean_era in exact:
        return exact[clean_era]
    nk = _norm_era_key(clean_era)
    if nk in by_norm:
        return by_norm[nk]
    bk = _norm_era_key(_BASE_ERA_STRIP_RE.sub("", clean_era))
    if bk in by_base:
        return by_base[bk]
    return ""


def _dedupe_ci(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        val = " ".join(raw.split()).strip()
        if not val:
            continue
        key = val.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(val)
    return out


def _detect_tier_badge(text: str) -> tuple[str | None, str]:
    m = _LEADING_TIER_RE.match(text)
    if not m:
        return None, text
    markers = m.group(1)
    remainder = text[m.end() :]
    if "🏆" in markers:
        return "Grail", remainder
    if "⭐" in markers:
        return "Best Of", remainder
    if "✨" in markers:
        return "Special", remainder
    return None, remainder


def parse_name_cell(full_name_cell: str, fallback_name: str = "") -> dict[str, Any]:
    """Parse a Yeat Tracker multi-line Name cell into structured metadata fields."""
    source = (full_name_cell or fallback_name or "").strip()
    if not source:
        return {
            "title": "Unknown",
            "version_tag": None,
            "artist": "Yeat",
            "features": [],
            "producers": [],
            "alt_names": [],
            "tier_badge": None,
        }

    lines = [ln.strip() for ln in source.splitlines() if ln.strip()]
    first_line = lines[0] if lines else source
    tier_badge, first_clean = _detect_tier_badge(first_line)
    # Also strip trailing variation selector left behind by some emoji sequences
    first_clean = first_clean.lstrip("\uFE0F\u200D ").strip()
    if not first_clean.startswith("???"):
        first_clean = _LEADING_DECOR_RE.sub("", first_clean).strip() or first_clean

    features: list[str] = []
    producers: list[str] = []
    alt_names: list[str] = []

    def _consume_paren(inner: str, *, is_first_line: bool) -> str:
        text = inner.strip()
        if not text:
            return ""
        m_feat = _FEAT_PAREN_RE.match(text)
        if m_feat:
            features.append(m_feat.group(1).strip())
            return ""
        m_prod = _PROD_PAREN_RE.match(text)
        if m_prod:
            producers.append(m_prod.group(1).strip())
            return ""
        if is_first_line:
            # Keep genuine title parentheticals on the first line (e.g. "(Remix)")
            return f"({text})"
        for part in text.split(","):
            cleaned = part.strip()
            if cleaned:
                alt_names.append(cleaned)
        return ""

    # Pull [V1], [V2], etc. from the first line
    version_tag: str | None = None
    version_matches = _VERSION_TAG_RE.findall(first_clean)
    if version_matches:
        for vm in version_matches:
            if re.match(r"^v\d+", vm.strip(), re.IGNORECASE):
                version_tag = vm.strip()
                break
        if version_tag is None:
            version_tag = version_matches[0].strip() or None
        first_no_ver = _VERSION_TAG_RE.sub("", first_clean).strip()
    else:
        first_no_ver = first_clean

    # Parse parentheticals on line 1 (keep non-credit title parens)
    title_line = _PAREN_GROUP_RE.sub(
        lambda m: _consume_paren(m.group(1), is_first_line=True),
        first_no_ver,
    )
    title_line = " ".join(title_line.split()).strip()

    # Parse subsequent metadata lines
    for line in lines[1:]:
        line_tier, line_clean = _detect_tier_badge(line)
        if tier_badge is None and line_tier is not None:
            tier_badge = line_tier
        leftover = _PAREN_GROUP_RE.sub(
            lambda m: _consume_paren(m.group(1), is_first_line=False),
            line_clean,
        ).strip()
        # Handle bare alt name lines without surrounding parentheses
        if leftover and not re.match(r"^[,\s]+$", leftover):
            m_feat = _FEAT_PAREN_RE.match(leftover)
            m_prod = _PROD_PAREN_RE.match(leftover)
            if m_feat:
                features.append(m_feat.group(1).strip())
            elif m_prod:
                producers.append(m_prod.group(1).strip())

    # Split "Artist - Title" prefix if present
    artist = "Yeat"
    title = title_line
    if " - " in title_line:
        art_part, song_part = title_line.split(" - ", 1)
        art_clean = " ".join(art_part.split()).strip()
        song_clean = " ".join(song_part.split()).strip()
        if art_clean and song_clean:
            artist = art_clean
            title = song_clean

    # Check if fallback_name carries a richer untitled display (e.g. "??? (Eyes Closed)")
    deduped_alts = _dedupe_ci(alt_names)
    deduped_feats = _dedupe_ci(features)
    deduped_prods = _dedupe_ci(producers)

    if not title:
        title = (fallback_name or source.splitlines()[0]).strip() or "Unknown"
    elif _UNTITLED_RE.match(title) and deduped_alts:
        # Keep title clean while surfacing alt names separately in the UI
        pass

    return {
        "title": title,
        "version_tag": version_tag,
        "artist": artist,
        "features": deduped_feats,
        "producers": deduped_prods,
        "alt_names": deduped_alts,
        "tier_badge": tier_badge,
    }


def parse_notes(notes: str) -> dict[str, Any]:
    """Split leading filename headers out of tracker Notes prose.

    "filenames" has all of them in order; "og_filename" is the first one.
    """
    raw = (notes or "").strip()
    if not raw:
        return {"og_filename": "", "og_filename_label": "", "filenames": [], "notes_body": ""}

    filenames: list[dict[str, str]] = []
    body_lines: list[str] = []
    in_header = True

    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            if not in_header and body_lines and body_lines[-1] != "":
                body_lines.append("")
            continue
        m = FILENAME_LINE_RE.match(line)
        if m and m.group(3) and in_header:
            # The tracker has a few typos such as "FIlename".
            base_label = re.sub(r"filename(?=s?$)", "Filename", m.group(1), flags=re.IGNORECASE)
            qualifier = (m.group(2) or "").strip()
            filenames.append(
                {"label": f"{base_label} {qualifier}".strip(), "name": m.group(3).strip()}
            )
            continue
        in_header = False
        body_lines.append(line)

    while body_lines and body_lines[-1] == "":
        body_lines.pop()

    return {
        "og_filename": filenames[0]["name"] if filenames else "",
        "og_filename_label": filenames[0]["label"] if filenames else "",
        "filenames": filenames,
        "notes_body": "\n".join(body_lines),
    }


def is_direct_download_url(url: str) -> bool:
    """Return True if url is a pillows.su, pillowcase.su, or imgur.gg file link."""
    return extract_pillows_id(url or "") is not None or extract_imgur_code(url or "") is not None


def extract_direct_download_urls(primary_url: str, all_urls: list[str] | None) -> list[str]:
    """Return deduplicated direct downloadable URLs (pillows.su/pillowcase.su/imgur.gg)."""
    ordered: list[str] = []
    if primary_url:
        ordered.append(primary_url.strip())
    for u in all_urls or ():
        if u and isinstance(u, str):
            ordered.append(u.strip())

    seen: set[str] = set()
    out: list[str] = []
    for url in ordered:
        if not url or url in seen:
            continue
        pid = extract_pillows_id(url)
        if pid:
            canon = f"https://pillows.su/f/{pid}"
            if canon not in seen:
                seen.add(url)
                seen.add(canon)
                out.append(canon)
            continue
        code = extract_imgur_code(url)
        if code:
            canon = f"https://imgur.gg/f/{code}"
            if canon not in seen:
                seen.add(url)
                seen.add(canon)
                out.append(canon)
    return out


def categorize_urls(
    primary_url: str,
    all_urls: list[str] | None,
    extra_download_urls: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Classify tracker URLs into structured link metadata for UI pills."""
    raw_list: list[str] = []
    if primary_url:
        raw_list.append(primary_url.strip())
    for u in all_urls or ():
        if u and isinstance(u, str):
            raw_list.append(u.strip())

    seen: set[str] = set()
    links: list[dict[str, str]] = []

    def _classify(url: str) -> dict[str, str] | None:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return None
        host = parsed.netloc.lower()
        if extract_pillows_id(url) is not None or host in {"pillows.su", "pillowcase.su"}:
            return {"label": "pillows.su", "platform": "pillows", "url": url, "kind": "direct"}
        if extract_imgur_code(url) is not None or host == "imgur.gg":
            return {"label": "imgur.gg", "platform": "imgur", "url": url, "kind": "direct"}
        if host == "open.spotify.com" or host.endswith(".spotify.com"):
            return {"label": "Spotify", "platform": "spotify", "url": url, "kind": "streaming"}
        if host == "music.apple.com":
            return {"label": "Apple Music", "platform": "apple", "url": url, "kind": "streaming"}
        if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
            return {"label": "SoundCloud", "platform": "soundcloud", "url": url, "kind": "streaming"}
        if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            return {"label": "YouTube", "platform": "youtube", "url": url, "kind": "streaming"}
        if host.endswith(".lnk.to") or host == "lnk.to":
            return {"label": "Streaming Links", "platform": "smartlink", "url": url, "kind": "streaming"}
        clean_host = host.removeprefix("www.")
        return {"label": clean_host, "platform": "web", "url": url, "kind": "other"}

    for url in raw_list:
        if not url or url in seen:
            continue
        info = _classify(url)
        if info is None:
            continue
        seen.add(url)
        links.append(info)

    for extra in extra_download_urls or ():
        url = (extra.get("url") or "").strip()
        if not url or url in seen:
            continue
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        seen.add(url)
        links.append(
            {
                "label": extra.get("label") or "Leaked Master",
                "platform": extra.get("platform") or "pillows",
                "url": url,
                "kind": "direct",
            }
        )

    return links


def build_download_filename(track: dict[str, Any], ext: str = ".bin") -> str:
    """Build a safe download filename preferring the OG Filename when complete."""
    clean_ext = (ext or "").strip().lower()
    if clean_ext and not clean_ext.startswith("."):
        clean_ext = f".{clean_ext}"
    if clean_ext not in _VALID_AUDIO_EXTS and not re.match(r"^\.[a-z0-9]{2,5}$", clean_ext):
        clean_ext = ".bin"

    parsed = track.get("parsed") if isinstance(track.get("parsed"), dict) else None
    if parsed is None:
        name_info = parse_name_cell(
            str(track.get("full_name_cell") or ""), str(track.get("name") or "")
        )
        notes_info = parse_notes(str(track.get("notes") or ""))
    else:
        name_info = parsed
        notes_info = parsed

    og = str(notes_info.get("og_filename") or "").strip()
    if og and "..." not in og and "…" not in og:
        base = og
    else:
        artist = str(name_info.get("artist") or "Yeat").strip() or "Yeat"
        title = str(name_info.get("title") or track.get("name") or "track").strip() or "track"
        ver = str(name_info.get("version_tag") or "").strip()
        if ver and f"[{ver.lower()}]" not in title.lower():
            title = f"{title} [{ver}]"
        if title.lower().startswith(f"{artist.lower()} - ") or artist.lower() in title.lower():
            base = title
        else:
            base = f"{artist} - {title}"

    base = _ILLEGAL_FILENAME_RE.sub("_", base)
    base = " ".join(base.split()).strip(" .")
    if not base:
        base = "yeat_track"

    # Avoid doubling an existing valid audio extension (e.g. "song.wav.wav")
    cur_suffix = Path(base).suffix.lower()
    if cur_suffix in _VALID_AUDIO_EXTS:
        stem = base[: -len(cur_suffix)].rstrip(" .")
        final_ext = clean_ext if clean_ext in _VALID_AUDIO_EXTS and clean_ext != ".bin" else cur_suffix
        base = stem or "yeat_track"
        clean_ext = final_ext

    if len(base) > 150:
        base = base[:150].rstrip(" ._")

    return f"{base}{clean_ext}"


_NON_QUALITY_LABELS = frozenset(
    {
        "yes",
        "no",
        "released",
        "lost",
        "soundcloud",
        "youtube",
        "digital",
        "physical release",
    }
)


def _build_download_label(
    track_dict: dict[str, Any],
    *,
    has_own_direct: bool,
    leaked_master: dict[str, Any] | None,
) -> str:
    if has_own_direct:
        if leaked_master is not None and leaked_master.get("same_audio"):
            parts_m: list[str] = []
            tt = str(leaked_master.get("track_type") or "").strip()
            qual = str(leaked_master.get("quality") or "").strip()
            if tt and tt.lower() not in {"unknown"}:
                parts_m.append(tt)
            if qual and qual.lower() not in _NON_QUALITY_LABELS:
                parts_m.append(qual)
            if parts_m:
                return " · ".join(parts_m)
            lbl = str(leaked_master.get("label") or "").strip()
            if lbl:
                return lbl
        avail = str(track_dict.get("available_length") or "").strip()
        qual = str(track_dict.get("quality") or "").strip()
        if qual.lower() == "physical release":
            return "Physical Release Rip"
        parts: list[str] = []
        if avail and avail.lower() != "released":
            parts.append(avail)
        if qual and qual.lower() not in _NON_QUALITY_LABELS:
            parts.append(qual)
        return " · ".join(parts) if parts else "Original File"
    if leaked_master is not None:
        return str(leaked_master.get("label") or "Leaked Master")
    return ""


_CELL_PROP_LABEL_MAP = {
    "frequency": "Sample Rate",
    "sample": "Sample Rate",
    "sample rate": "Sample Rate",
    "id3size": "ID3 Size",
    "id3 size": "ID3 Size",
    "handlerdescription": "Handler Description",
    "handler description": "Handler Description",
    "majorbrand": "Major Brand",
    "major brand": "Major Brand",
    "encode settingsr": "Encoder Settings",
    "encoder settings": "Encoder Settings",
    "encoder by": "Encoded By",
    "encoded by": "Encoded By",
    "datetimeoriginal": "DateTimeOriginal",
    "createdate": "Create Date",
    "modifydate": "Modify Date",
}


def parse_cell_properties(raw_note: str, *, default_label: str = "Property") -> list[dict[str, str]]:
    """Parse Google Sheets cell note text into normalized label/value pairs."""
    text = (raw_note or "").replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").strip()
    if not text:
        return []
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^properties\s*:?$", line, re.IGNORECASE):
            continue
        if ":" in line:
            key_raw, val_raw = line.split(":", 1)
            key = " ".join(key_raw.strip().split())
            val = val_raw.strip()
            if not key or not val:
                continue
            label = _CELL_PROP_LABEL_MAP.get(key.lower(), key)
        else:
            label = default_label
            val = line
        sig = (label.lower(), val)
        if sig in seen:
            continue
        seen.add(sig)
        items.append({"label": label, "value": val})
    return items


def enrich_track_payload(
    track_dict: dict[str, Any],
    *,
    sibling_clips: list[dict[str, Any]] | None = None,
    leaked_master: dict[str, Any] | None = None,
    linked_release: dict[str, Any] | None = None,
    linked_releases: list[dict[str, Any]] | None = None,
    related_unreleased: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a shallow copy of track_dict enriched with a structured 'parsed' block."""
    out = dict(track_dict)
    full_name_cell = str(out.get("full_name_cell") or out.get("name") or "")
    fallback_name = str(out.get("name") or "")
    name_info = parse_name_cell(full_name_cell, fallback_name)
    notes_info = parse_notes(str(out.get("notes") or ""))
    is_rel = str(out.get("sheet_tab") or "").strip().lower() == "released"
    era = str(out.get("era") or "").strip()
    raw_rec_era = str(out.get("recording_era") or "").strip() if is_rel else ""
    rec_era = "" if raw_rec_era.lower() in {"", "n/a", "unknown", "?"} else raw_rec_era
    out["recording_era"] = rec_era
    cover_url = resolve_era_cover(era) or (resolve_era_cover(rec_era) if (is_rel and rec_era) else "")
    distinct_rec_era = bool(is_rel and rec_era and _norm_era_key(rec_era) != _norm_era_key(era))

    primary_url = str(out.get("primary_url") or "")
    all_urls_raw = out.get("all_urls")
    all_urls = [u for u in all_urls_raw if isinstance(u, str)] if isinstance(all_urls_raw, list) else []

    direct_urls = extract_direct_download_urls(primary_url, all_urls)
    has_own_direct = bool(direct_urls)

    active_master: dict[str, Any] | None = None
    extra_links: list[dict[str, str]] = []
    if leaked_master and (not has_own_direct or leaked_master.get("same_audio")):
        master_urls = extract_direct_download_urls(
            str(leaked_master.get("url") or ""),
            leaked_master.get("all_urls") if isinstance(leaked_master.get("all_urls"), list) else [],
        )
        if master_urls:
            is_same_audio = bool(has_own_direct and leaked_master.get("same_audio"))
            active_master = {
                "url": master_urls[0],
                "all_urls": master_urls,
                "label": str(leaked_master.get("label") or "Leaked Master"),
                "quality": str(leaked_master.get("quality") or ""),
                "available_length": str(leaked_master.get("available_length") or ""),
                "track_type": str(leaked_master.get("track_type") or ""),
                "era": str(leaked_master.get("era") or ""),
                "sheet_url": str(leaked_master.get("sheet_url") or ""),
                "sheet_row": int(leaked_master.get("sheet_row") or 0),
                "name": str(leaked_master.get("name") or ""),
                "same_audio": is_same_audio or bool(leaked_master.get("same_audio")),
                "quality_note": str(leaked_master.get("quality_note") or ""),
                "file_date_note": str(leaked_master.get("file_date_note") or ""),
            }
            if not has_own_direct:
                extra_links.append(
                    {
                        "url": master_urls[0],
                        "label": "Leaked Master",
                        "platform": "imgur" if extract_imgur_code(master_urls[0]) else "pillows",
                    }
                )

    raw_q_note = str(out.get("quality_note") or "").strip()
    raw_fd_note = str(out.get("file_date_note") or "").strip()
    if is_rel and active_master and active_master.get("same_audio"):
        if not raw_q_note:
            raw_q_note = str(active_master.get("quality_note") or "").strip()
        if not raw_fd_note:
            raw_fd_note = str(active_master.get("file_date_note") or "").strip()
    out["quality_note"] = raw_q_note
    out["file_date_note"] = raw_fd_note

    downloadable = has_own_direct or (active_master is not None)
    links = categorize_urls(primary_url, all_urls, extra_download_urls=extra_links)

    clips_payload: list[dict[str, Any]] = []
    for clip in sibling_clips or ():
        c_primary = str(clip.get("primary_url") or "")
        c_urls_raw = clip.get("all_urls")
        c_urls = [u for u in c_urls_raw if isinstance(u, str)] if isinstance(c_urls_raw, list) else []
        c_direct = extract_direct_download_urls(c_primary, c_urls)
        clips_payload.append(
            {
                "track_id": int(clip.get("track_id") or clip.get("id") or 0),
                "link_index": int(clip.get("link_index") or 1),
                "link_count": int(clip.get("link_count") or 1),
                "available_length": str(clip.get("available_length") or ""),
                "quality": str(clip.get("quality") or ""),
                "duration_sec": clip.get("duration_sec"),
                "primary_url": c_primary,
                "downloadable": bool(c_direct),
            }
        )

    out["parsed"] = {
        **name_info,
        **notes_info,
        "cover_url": cover_url,
        "recording_era": rec_era if is_rel else "",
        "has_distinct_recording_era": distinct_rec_era,
        "file_properties": parse_cell_properties(raw_q_note, default_label="File Property"),
        "file_date_properties": parse_cell_properties(raw_fd_note, default_label="File Timestamp"),
        "links": links,
        "downloadable": downloadable,
        "streamable": downloadable,
        "download_label": _build_download_label(
            out, has_own_direct=has_own_direct, leaked_master=active_master
        ),
        "leaked_master": active_master,
        "linked_release": (
            linked_releases[0]
            if linked_releases
            else linked_release
        ),
        "linked_releases": (
            list(linked_releases)
            if linked_releases
            else ([linked_release] if linked_release else [])
        ),
        "related_unreleased": list(related_unreleased or []),
        "clips": clips_payload,
    }
    return out
