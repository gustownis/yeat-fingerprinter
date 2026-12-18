"""Audio downloading (pillows.su API + imgur.gg fallback) and FFmpeg decoding."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import random
import re
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import numpy as np

from .config import (
    FFMPEG_QUERY_TIMEOUT_SEC,
    MAX_DOWNLOAD_BYTES,
    MAX_INDEX_DOWNLOAD_BYTES,
    SAMPLE_RATE,
)
from .sheet import TrackEntry, extract_imgur_code, extract_pillows_id
from .text_utils import clean_plain_text

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pillows.su/",
}

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_SOCIAL_HOSTS = (
    "tiktok.com",
    "x.com",
    "twitter.com",
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "soundcloud.com",
    "reddit.com",
    "redd.it",
    "streamable.com",
    "twitch.tv",
)


class DownloadError(RuntimeError):
    """Raised when an audio source cannot be downloaded or resolved."""


class DecodeError(RuntimeError):
    """Raised when FFmpeg fails to decode audio or produces too little audio."""


@dataclass(slots=True)
class DownloadResult:
    """Downloaded audio file ready for FFmpeg decoding."""

    audio_path: Path
    source_used: str
    is_temp: bool

    def cleanup(self) -> None:
        """Delete temporary audio file if not persisted via keep-audio."""
        if self.is_temp:
            try:
                self.audio_path.unlink(missing_ok=True)
            except OSError:
                pass


def _guess_extension(content_type: str | None, url: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    mapping = {
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/mp4": ".m4a",
        "audio/aac": ".aac",
        "audio/flac": ".flac",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
    }
    if ct in mapping:
        return mapping[ct]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix and len(suffix) <= 6:
        return suffix
    return ".bin"


def _looks_like_non_audio(head: bytes, content_type: str | None) -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct == "text/html" or ct.startswith("image/"):
        return True
    stripped = head.lstrip()[:32].lower()
    return stripped.startswith((b"<!doctype", b"<html", b"<head", b"<body"))


async def _stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest_path: Path | None,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    retries: int = 3,
) -> tuple[Path, bool]:
    """Stream a URL to disk with retries on transient HTTP/network failures."""
    last_err: Exception | None = None
    for attempt in range(retries):
        tmp_path: Path | None = None
        try:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code in _RETRYABLE_STATUS:
                    raise httpx.HTTPStatusError(
                        f"Retryable HTTP {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()

                ct = resp.headers.get("content-type")
                ext = _guess_extension(ct, str(resp.url))
                if dest_path is None:
                    fd, raw_tmp = tempfile.mkstemp(prefix="yeatfp_", suffix=ext)
                    import os

                    os.close(fd)
                    target = Path(raw_tmp)
                    is_temp = True
                else:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    target = dest_path.with_suffix(ext)
                    is_temp = False
                tmp_path = target

                total = 0
                first_chunk = True
                with target.open("wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if first_chunk:
                            first_chunk = False
                            if _looks_like_non_audio(chunk, ct):
                                raise DownloadError(
                                    f"Received non-audio response ({ct or 'unknown'}) from {url}"
                                )
                        total += len(chunk)
                        if total > max_bytes:
                            raise DownloadError(
                                f"File exceeds {max_bytes // (1024 * 1024)} MB limit"
                            )
                        f.write(chunk)

                if total < 1024:
                    raise DownloadError(
                        f"Downloaded payload too small ({total} bytes) from {url}"
                    )
                return target, is_temp
        except (
            httpx.TimeoutException,
            httpx.TransportError,
            httpx.HTTPStatusError,
        ) as exc:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
                if status not in _RETRYABLE_STATUS:
                    raise DownloadError(f"HTTP {status} from {url}") from exc
            last_err = exc
            if attempt < retries - 1:
                delay = (0.7 * (2**attempt)) + random.uniform(0.0, 0.35)
                await asyncio.sleep(delay)
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    raise DownloadError(f"Failed after {retries} attempts for {url}: {last_err}")


async def resolve_imgur_cdn_url(
    client: httpx.AsyncClient, code: str
) -> str:
    """Resolve the direct CDN audio URL from an imgur.gg/f/<code> page."""
    page_url = f"https://imgur.gg/f/{code}"
    resp = await client.get(page_url, headers={"User-Agent": BROWSER_HEADERS["User-Agent"]})
    resp.raise_for_status()
    pattern = re.compile(
        rf"https://[a-z0-9.-]*imgur\.gg/{re.escape(code)}[^\s\"'<>]+",
        re.IGNORECASE,
    )
    match = pattern.search(resp.text)
    if not match:
        raise DownloadError(f"Could not locate media URL on {page_url}")
    return match.group(0)


async def download_track_audio(
    entry: TrackEntry,
    client: httpx.AsyncClient,
    keep_audio_dir: Path | None = None,
    prefer_raw: bool = False,
) -> DownloadResult:
    """Download audio for a TrackEntry using pillows.su /get <-> /download -> imgur.gg."""
    errors: list[str] = []
    safe_stem = entry.source_key.replace(":", "_")
    base_dest = (keep_audio_dir / safe_stem) if keep_audio_dir is not None else None

    if entry.source_key.startswith("pillows:"):
        fid = entry.source_key.split(":", 1)[1]
        endpoints = (
            (
                ("pillows_download", f"https://api.pillows.su/api/download/{fid}"),
                ("pillows_get", f"https://api.pillows.su/api/get/{fid}"),
            )
            if prefer_raw
            else (
                ("pillows_get", f"https://api.pillows.su/api/get/{fid}"),
                ("pillows_download", f"https://api.pillows.su/api/download/{fid}"),
            )
        )
        for label, url in endpoints:
            try:
                path, is_temp = await _stream_to_file(
                    client,
                    url,
                    base_dest,
                    headers=BROWSER_HEADERS,
                    max_bytes=MAX_INDEX_DOWNLOAD_BYTES,
                )
                return DownloadResult(
                    audio_path=path, source_used=label, is_temp=is_temp
                )
            except Exception as exc:
                errors.append(f"{label}: {exc}")

        for mirror_url in entry.fallback_urls:
            mpid = extract_pillows_id(mirror_url)
            if mpid:
                m_endpoints = (
                    (
                        ("pillows_download", f"https://api.pillows.su/api/download/{mpid}"),
                        ("pillows_get", f"https://api.pillows.su/api/get/{mpid}"),
                    )
                    if prefer_raw
                    else (
                        ("pillows_get", f"https://api.pillows.su/api/get/{mpid}"),
                        ("pillows_download", f"https://api.pillows.su/api/download/{mpid}"),
                    )
                )
                for label, url in m_endpoints:
                    try:
                        path, is_temp = await _stream_to_file(
                            client,
                            url,
                            base_dest,
                            headers=BROWSER_HEADERS,
                            max_bytes=MAX_INDEX_DOWNLOAD_BYTES,
                        )
                        return DownloadResult(
                            audio_path=path, source_used=label, is_temp=is_temp
                        )
                    except Exception as exc:
                        errors.append(f"{label}({mpid[:8]}): {exc}")
                continue

            code = extract_imgur_code(mirror_url)
            if not code:
                continue
            try:
                cdn_url = await resolve_imgur_cdn_url(client, code)
                path, is_temp = await _stream_to_file(
                    client,
                    cdn_url,
                    base_dest,
                    headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
                    max_bytes=MAX_INDEX_DOWNLOAD_BYTES,
                )
                return DownloadResult(
                    audio_path=path, source_used="imgur_gg", is_temp=is_temp
                )
            except Exception as exc:
                errors.append(f"imgur_gg({code}): {exc}")

    elif entry.source_key.startswith("imgur:"):
        codes = [entry.source_key.split(":", 1)[1]]
        for mirror_url in entry.fallback_urls:
            c = extract_imgur_code(mirror_url)
            if c and c not in codes:
                codes.append(c)
        for code in codes:
            try:
                cdn_url = await resolve_imgur_cdn_url(client, code)
                path, is_temp = await _stream_to_file(
                    client,
                    cdn_url,
                    base_dest,
                    headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
                    max_bytes=MAX_INDEX_DOWNLOAD_BYTES,
                )
                return DownloadResult(
                    audio_path=path, source_used="imgur_gg", is_temp=is_temp
                )
            except Exception as exc:
                errors.append(f"imgur_gg({code}): {exc}")
    elif entry.source_key.startswith("ytdlp:"):
        yt_candidates = list(
            dict.fromkeys([u for u in [entry.primary_url, *entry.fallback_urls] if u])
        )
        for yt_url in yt_candidates:
            try:
                path, is_temp = await asyncio.to_thread(
                    _download_ytdlp_to_file, yt_url, base_dest
                )
                return DownloadResult(
                    audio_path=path, source_used="ytdlp", is_temp=is_temp
                )
            except Exception as exc:
                errors.append(f"ytdlp({yt_url}): {exc}")
    else:
        errors.append(f"Unsupported source_key: {entry.source_key}")

    raise DownloadError(" | ".join(errors) or "All download sources failed")


def _download_ytdlp_to_file(
    url: str, base_dest: Path | None
) -> tuple[Path, bool]:
    """Download audio from a SoundCloud/YouTube URL via yt-dlp into a local file."""
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise DownloadError(
            "Install yt-dlp on PATH to index SoundCloud/YouTube Released links."
        )
    if base_dest is None:
        tmpdir = Path(tempfile.mkdtemp(prefix="yeatfp_ytidx_"))
        out_tmpl = str(tmpdir / "track.%(ext)s")
        is_temp = True
    else:
        base_dest.parent.mkdir(parents=True, exist_ok=True)
        out_tmpl = f"{base_dest}.%(ext)s"
        tmpdir = base_dest.parent
        is_temp = False

    cmd = [
        ytdlp,
        "--no-playlist",
        "--no-warnings",
        "-q",
        "-f",
        "bestaudio/best",
        "--max-filesize",
        "100M",
        "-o",
        out_tmpl,
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if is_temp:
        files = [
            p for p in tmpdir.iterdir() if p.is_file() and not p.name.endswith(".part")
        ]
    else:
        files = [
            p
            for p in tmpdir.glob(f"{base_dest.name}.*")
            if p.is_file() and not p.name.endswith(".part")
        ]
    if proc.returncode != 0 or not files:
        if is_temp:
            shutil.rmtree(tmpdir, ignore_errors=True)
        err = (proc.stderr or proc.stdout or "").strip()
        raise DownloadError(f"yt-dlp failed for {url}: {err or f'exit {proc.returncode}'}")

    downloaded = files[0]
    if is_temp:
        # Move into a flat temp file so DownloadResult.cleanup() deletes it cleanly
        import os

        fd, raw_tmp = tempfile.mkstemp(prefix="yeatfp_yt_", suffix=downloaded.suffix)
        os.close(fd)
        final_path = Path(raw_tmp)
        downloaded.replace(final_path)
        shutil.rmtree(tmpdir, ignore_errors=True)
        return final_path, True
    return downloaded, False


_TRACK_LEN_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")
_YT_BRACKET_RE = re.compile(r"[\[\(][^\]\)]*[\]\)]")
_YT_FORBIDDEN_WORDS = (
    r"\bslowed\b",
    r"\breverb\b",
    r"\bsped\s*up\b",
    r"\bspeed\s*up\b",
    r"\bnightcore\b",
    r"\bremix\b",
    r"\binstrumental\b",
    r"\bkaraoke\b",
    r"\b8d\b",
    r"\btype\s*beat\b",
    r"\blive\b",
    r"\bconcert\b",
    r"\breaction\b",
    r"\bsnippet\b",
    r"\bloop(?:ed)?\b",
    r"\bclean\s*version\b",
    r"\bacapella\b",
    r"\bbass\s*boosted\b",
    r"\bmashup\b",
    r"\bchopped\b",
    r"\bcover\b",
)


def parse_track_length_sec(track_length: str) -> float | None:
    """Parse a tracker 'Track Length' string (e.g. '2:34' or '1:02:05') into seconds."""
    text = (track_length or "").strip()
    if not text:
        return None
    m = _TRACK_LEN_RE.match(text)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    if seconds >= 60 or minutes >= 60:
        return None
    total = hours * 3600 + minutes * 60 + seconds
    return float(total) if total > 0 else None


def _norm_yt_text(text: str) -> str:
    return clean_plain_text(text)


def split_artist_and_title(track_name: str) -> tuple[str, str]:
    """Split 'Artist - Title [tags]' into (lead_artist, clean_title)."""
    first_line = (track_name or "").splitlines()[0].strip()
    cleaned_line = re.sub(r"^[^a-zA-Z0-9]+", "", first_line).strip()
    if " - " in cleaned_line:
        artist_part, title_part = cleaned_line.split(" - ", 1)
        lead_artist = " ".join(_YT_BRACKET_RE.sub(" ", artist_part).split())
        raw_title = " ".join(_YT_BRACKET_RE.sub(" ", title_part).split())
        raw_title = re.sub(r"^[^a-zA-Z0-9]+", "", raw_title).strip()
        if raw_title:
            return lead_artist, raw_title
    return "", clean_song_title_for_search(track_name)


def clean_song_title_for_search(track_name: str) -> str:
    """Extract clean song title from a tracker Name cell for YouTube lookup."""
    first_line = (track_name or "").splitlines()[0].strip()
    stripped = _YT_BRACKET_RE.sub(" ", first_line)
    # Remove leading non-alphanumeric prefixes (emojis like ⭐️, ✨, etc.)
    stripped = re.sub(r"^[^a-zA-Z0-9]+", "", stripped)
    return " ".join(stripped.split())


_NOISE_YT_TOKENS = frozenset(
    {
        "yeat",
        "official",
        "audio",
        "version",
        "lyric",
        "lyrics",
        "visualizer",
        "video",
        "music",
        "hd",
        "hq",
        "explicit",
        "clean",
        "topic",
        "song",
        "track",
        "feat",
        "ft",
        "with",
        "prod",
        "by",
        "x",
    }
)


def select_best_youtube_candidate(
    candidates: list[dict[str, Any]],
    track_name: str,
    expected_duration_sec: float | None,
) -> dict[str, Any] | None:
    """Pick the cleanest Official Audio / Topic YouTube candidate matching title & duration."""
    lead_artist, clean_title = split_artist_and_title(track_name)
    norm_song = _norm_yt_text(clean_title)
    if not norm_song:
        return None
    song_tokens = norm_song.split()
    song_token_set = set(song_tokens)
    all_name_tokens = set(_norm_yt_text(track_name).split())
    lead_artist_tokens = {t for t in _norm_yt_text(lead_artist).split() if len(t) >= 3}
    raw_low = (track_name or "").lower()
    raw_speed_ok = ("speed" in raw_low) or ("sped" in raw_low)

    best_cand: dict[str, Any] | None = None
    best_score = float("-inf")

    for cand in candidates:
        title = str(cand.get("title") or "").strip()
        if not title:
            continue
        title_low = title.lower()

        # Reject altered uploads unless the tracker song title itself asks for them
        blocked = False
        for pat in _YT_FORBIDDEN_WORDS:
            if re.search(pat, title_low):
                if pat in (r"\bsped\s*up\b", r"\bspeed\s*up\b") and raw_speed_ok:
                    continue
                if not re.search(pat, raw_low):
                    blocked = True
                    break
        if blocked:
            continue

        dur_raw = cand.get("duration")
        if dur_raw is None:
            continue
        try:
            dur = float(dur_raw)
        except (TypeError, ValueError):
            continue
        if dur <= 45.0 or dur >= 600.0:
            continue
        if expected_duration_sec is not None and expected_duration_sec >= 40.0:
            if abs(dur - expected_duration_sec) > 15.0:
                continue

        channel = str(cand.get("channel") or cand.get("uploader") or "").lower()
        artist = str(cand.get("artist") or "").lower()
        channel_tokens = set(_norm_yt_text(channel).split())
        artist_tokens = set(_norm_yt_text(artist).split())
        norm_cand = _norm_yt_text(title)
        cand_no_brackets = _norm_yt_text(_YT_BRACKET_RE.sub(" ", title))
        cand_tokens = set(norm_cand.split())

        # Require Yeat context or matching lead collaborator
        has_artist = (
            "yeat" in cand_tokens
            or "yeat" in channel
            or "yeat" in artist
            or bool(lead_artist_tokens & (cand_tokens | channel_tokens | artist_tokens))
        )
        if not has_artist:
            continue

        # Require all song tokens to match (or contiguous substring)
        token_hits = sum(1 for tok in song_tokens if tok in cand_tokens)
        if len(song_tokens) <= 2:
            if token_hits < len(song_tokens) and norm_song not in cand_no_brackets:
                continue
        else:
            if token_hits < len(song_tokens) and (
                token_hits / len(song_tokens) < 0.85 and norm_song not in cand_no_brackets
            ):
                continue

        # Reject candidates whose unbracketed core title introduces unrequested words
        # (e.g. "King Tonka" must NOT match "Tonka", "Tonka 2" must NOT match "Tonka")
        core_cand_tokens = (
            set(cand_no_brackets.split())
            - _NOISE_YT_TOKENS
            - (all_name_tokens - song_token_set)
            - lead_artist_tokens
        )
        if core_cand_tokens:
            precision = len(song_token_set & core_cand_tokens) / float(len(core_cand_tokens))
            min_precision = 0.8 if len(song_token_set) <= 2 else 0.65
            if precision < min_precision and norm_song != cand_no_brackets:
                continue

        score = 0.0
        if "topic" in channel and ("yeat" in channel or bool(lead_artist_tokens & channel_tokens)):
            score += 45.0
        elif "yeat" in channel or bool(lead_artist_tokens & channel_tokens):
            score += 25.0
        if "official audio" in title_low:
            score += 22.0
        elif "official" in title_low or "visualizer" in title_low:
            score += 10.0
        if norm_cand == norm_song or norm_cand == f"yeat {norm_song}":
            score += 15.0
        if expected_duration_sec is not None and expected_duration_sec >= 40.0:
            score -= abs(dur - expected_duration_sec)

        if score > best_score:
            best_score = score
            best_cand = cand

    return best_cand


def _search_youtube_json(ytdlp: str, query: str) -> tuple[list[dict[str, Any]], str]:
    search_cmd = [
        ytdlp,
        "--dump-json",
        "--no-playlist",
        "--no-warnings",
        "--ignore-errors",
        "-q",
        query,
    ]
    proc = subprocess.run(
        search_cmd, capture_output=True, text=True, timeout=35, check=False
    )
    candidates: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidates.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return candidates, proc.stderr or ""


def download_youtube_official_fallback(
    track_name: str,
    era: str = "",
    expected_duration_sec: float | None = None,
    keep_audio_dir: Path | None = None,
    *,
    dry_run: bool = False,
) -> tuple[DownloadResult | None, dict[str, Any] | None]:
    """Search YouTube via yt-dlp for clean Official Audio / Topic matching track_name."""
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise DownloadError("Install yt-dlp on PATH to search YouTube fallbacks.")

    lead_artist, clean_title = split_artist_and_title(track_name)
    if not clean_title:
        return None, None

    first_line = (track_name or "").splitlines()[0].strip()
    raw_low = first_line.lower()
    queries: list[str] = []
    if lead_artist:
        if any(k in raw_low for k in ("slowed", "reverb", "speed", "sped")):
            cleaned_full = re.sub(r"[\[\]\(\)]", " ", first_line)
            queries.append(f"ytsearch5:{' '.join(cleaned_full.split())}")
        queries.append(f"ytsearch5:{lead_artist} {clean_title} Official Audio")
        queries.append(f"ytsearch5:{lead_artist} {clean_title} Topic")
    else:
        queries.append(f"ytsearch5:Yeat {clean_title} Official Audio")
        queries.append(f"ytsearch5:Yeat {clean_title} Topic")

    chosen: dict[str, Any] | None = None
    last_stderr = ""
    had_any_candidates = False
    for q in dict.fromkeys(queries):
        candidates, stderr = _search_youtube_json(ytdlp, q)
        if candidates:
            had_any_candidates = True
        last_stderr = stderr
        chosen = select_best_youtube_candidate(
            candidates, track_name=track_name, expected_duration_sec=expected_duration_sec
        )
        if chosen is not None:
            break

    if not had_any_candidates and "bot" in last_stderr.lower():
        raise DownloadError("YouTube bot/captcha verification required")
    if chosen is None:
        return None, None

    page_url = str(
        chosen.get("webpage_url")
        or (f"https://www.youtube.com/watch?v={chosen['id']}" if chosen.get("id") else "")
    )
    if not page_url:
        return None, None

    meta = {
        "url": page_url,
        "title": chosen.get("title") or "",
        "channel": chosen.get("channel") or chosen.get("uploader") or "",
        "duration": chosen.get("duration"),
    }
    if dry_run:
        return None, meta

    safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", clean_title).strip("_")[:64] or "yt"
    base_dest = (keep_audio_dir / f"ytfb_{safe_stem}") if keep_audio_dir is not None else None
    path, is_temp = _download_ytdlp_to_file(page_url, base_dest)
    return (
        DownloadResult(audio_path=path, source_used="ytdlp_yt_fallback", is_temp=is_temp),
        meta,
    )


def decode_audio_to_pcm(
    path: Path,
    max_seconds: float | None = None,
    *,
    timeout: float | None = FFMPEG_QUERY_TIMEOUT_SEC,
) -> tuple[np.ndarray, float]:
    """Decode any audio/video file via FFmpeg into mono 11,025 Hz float32 PCM."""
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-i", str(path)]
    if max_seconds is not None and max_seconds > 0:
        cmd.extend(["-t", str(max_seconds)])
    cmd.extend(
        [
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-vn",
            "-",
        ]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DecodeError(
            f"ffmpeg timed out after {timeout}s decoding {path.name}"
        ) from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {stderr}")

    raw = proc.stdout
    usable = len(raw) - (len(raw) % 2)
    if usable < SAMPLE_RATE:  # < 0.5 seconds of s16le (2 bytes/sample)
        raise DecodeError("Decoded audio shorter than 0.5 seconds")

    pcm = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    duration_sec = float(len(pcm)) / float(SAMPLE_RATE)
    return pcm, duration_sec


def decode_bytes_to_pcm(
    data: bytes,
    suffix: str = ".bin",
    max_seconds: float | None = 45.0,
    *,
    timeout: float | None = FFMPEG_QUERY_TIMEOUT_SEC,
) -> tuple[np.ndarray, float]:
    """Write raw audio/video bytes to a temp file, decode via FFmpeg, and clean up."""
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    fd, raw_tmp = tempfile.mkstemp(prefix="yeatfp_bytes_", suffix=suffix)
    import os

    os.close(fd)
    tmp_path = Path(raw_tmp)
    try:
        tmp_path.write_bytes(data)
        return decode_audio_to_pcm(tmp_path, max_seconds=max_seconds, timeout=timeout)
    finally:
        tmp_path.unlink(missing_ok=True)


def validate_public_http_url(url: str) -> None:
    """Reject non-HTTP(S) schemes and loopback/private/link-local/reserved hosts (SSRF guard)."""
    parsed = urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise DownloadError(f"Unsupported URL scheme: {scheme or '(none)'}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise DownloadError("URL is missing a hostname.")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        raise DownloadError(f"Blocked non-public URL host: {host}")

    def _check_ip(raw_ip: str) -> None:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_global:
            raise DownloadError(f"Blocked non-public IP address for host: {host}")

    try:
        _check_ip(host)
        return
    except ValueError:
        pass

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DownloadError(f"Could not resolve URL host '{host}': {exc}") from exc
    if not infos:
        raise DownloadError(f"Could not resolve URL host '{host}'.")
    for info in infos:
        _check_ip(str(info[4][0]))


def _download_with_ytdlp(
    url: str,
    max_seconds: float | None,
    *,
    timeout: float | None = FFMPEG_QUERY_TIMEOUT_SEC,
) -> tuple[np.ndarray, float]:
    """Use yt-dlp to download audio from social media URLs and decode via FFmpeg."""
    validate_public_http_url(url)
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise DownloadError(
            "Install yt-dlp on PATH to identify social media links directly."
        )
    with tempfile.TemporaryDirectory(prefix="yeatfp_ytdlp_") as tmpdir:
        tmp_path = Path(tmpdir)
        out_tmpl = str(tmp_path / "media.%(ext)s")
        base_cmd = [
            ytdlp,
            "--no-playlist",
            "--no-warnings",
            "-q",
            "-f",
            "bestaudio/best",
            "--max-filesize",
            "50M",
            "-o",
            out_tmpl,
        ]
        attempts: list[list[str]] = []
        if max_seconds is not None and max_seconds > 0:
            clip_end = int(max_seconds) + 5
            attempts.append([*base_cmd, "--download-sections", f"*0-{clip_end}", url])
        attempts.append([*base_cmd, url])

        last_err = ""
        for cmd in attempts:
            for stale in tmp_path.iterdir():
                if stale.is_file():
                    stale.unlink(missing_ok=True)
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=45, check=False
            )
            files = [
                p
                for p in tmp_path.iterdir()
                if p.is_file() and not p.name.endswith(".part")
            ]
            if proc.returncode == 0 and files:
                return decode_audio_to_pcm(
                    files[0], max_seconds=max_seconds, timeout=timeout
                )
            last_err = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise DownloadError(f"yt-dlp failed for {url}: {last_err}")


def _is_social_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(host == dom or host.endswith(f".{dom}") for dom in _SOCIAL_HOSTS)


async def download_url_to_pcm(
    url: str,
    *,
    max_seconds: float | None = 45.0,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    timeout: float = 30.0,
    decode_timeout: float | None = FFMPEG_QUERY_TIMEOUT_SEC,
) -> tuple[np.ndarray, float]:
    """Download an audio/video URL (pillows.su, imgur.gg, direct, or social via yt-dlp)."""
    await asyncio.to_thread(validate_public_http_url, url)

    async def _guard_request(request: httpx.Request) -> None:
        await asyncio.to_thread(validate_public_http_url, str(request.url))

    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=timeout,
        http2=False,
        event_hooks={"request": [_guard_request]},
    ) as client:
        pid = extract_pillows_id(url)
        if pid:
            entry = TrackEntry(
                source_key=f"pillows:{pid}",
                sheet_row=0,
                era="",
                name="query",
                full_name_cell="query",
                notes="",
                track_length="",
                file_date="",
                first_preview="",
                leak_date="",
                og_file_leak_date="",
                track_type="",
                available_length="",
                quality="",
                primary_url=url,
            )
            dl = await download_track_audio(entry, client)
            try:
                return await asyncio.to_thread(
                    decode_audio_to_pcm,
                    dl.audio_path,
                    max_seconds,
                    timeout=decode_timeout,
                )
            finally:
                dl.cleanup()

        code = extract_imgur_code(url)
        if code:
            cdn_url = await resolve_imgur_cdn_url(client, code)
            path, is_temp = await _stream_to_file(
                client,
                cdn_url,
                None,
                headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
                max_bytes=max_bytes,
            )
            try:
                return await asyncio.to_thread(
                    decode_audio_to_pcm, path, max_seconds, timeout=decode_timeout
                )
            finally:
                if is_temp:
                    path.unlink(missing_ok=True)

        if _is_social_url(url):
            return await asyncio.to_thread(
                _download_with_ytdlp, url, max_seconds, timeout=decode_timeout
            )

        try:
            path, is_temp = await _stream_to_file(
                client,
                url,
                None,
                headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
                max_bytes=max_bytes,
            )
            try:
                return await asyncio.to_thread(
                    decode_audio_to_pcm, path, max_seconds, timeout=decode_timeout
                )
            finally:
                if is_temp:
                    path.unlink(missing_ok=True)
        except Exception:
            if shutil.which("yt-dlp"):
                return await asyncio.to_thread(
                    _download_with_ytdlp, url, max_seconds, timeout=decode_timeout
                )
            raise
