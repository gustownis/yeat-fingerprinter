"""Audio downloading (pillows.su API + imgur.gg fallback) and FFmpeg decoding."""

from __future__ import annotations

import asyncio
import random
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import numpy as np

from .config import MAX_DOWNLOAD_BYTES, MAX_INDEX_DOWNLOAD_BYTES, SAMPLE_RATE
from .sheet import TrackEntry, extract_imgur_code, extract_pillows_id

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pillows.su/",
}

_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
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
        code = entry.source_key.split(":", 1)[1]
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
        try:
            path, is_temp = await asyncio.to_thread(
                _download_ytdlp_to_file, entry.primary_url, base_dest
            )
            return DownloadResult(
                audio_path=path, source_used="ytdlp", is_temp=is_temp
            )
        except Exception as exc:
            errors.append(f"ytdlp: {exc}")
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


def decode_audio_to_pcm(
    path: Path, max_seconds: float | None = None
) -> tuple[np.ndarray, float]:
    """Decode any audio/video file via FFmpeg into mono 11,025 Hz float32 PCM."""
    cmd = ["ffmpeg", "-hide_banner", "-v", "error"]
    if max_seconds is not None and max_seconds > 0:
        cmd.extend(["-t", str(max_seconds)])
    cmd.extend(
        [
            "-i",
            str(path),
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
    proc = subprocess.run(cmd, capture_output=True, check=False)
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
    data: bytes, suffix: str = ".bin", max_seconds: float | None = 45.0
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
        return decode_audio_to_pcm(tmp_path, max_seconds=max_seconds)
    finally:
        tmp_path.unlink(missing_ok=True)


def _download_with_ytdlp(url: str, max_seconds: float | None) -> tuple[np.ndarray, float]:
    """Use yt-dlp to download audio from social media URLs and decode via FFmpeg."""
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise DownloadError(
            "Install yt-dlp on PATH to identify social media links directly."
        )
    with tempfile.TemporaryDirectory(prefix="yeatfp_ytdlp_") as tmpdir:
        out_tmpl = str(Path(tmpdir) / "media.%(ext)s")
        cmd = [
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
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
        files = [p for p in Path(tmpdir).iterdir() if p.is_file() and not p.name.endswith(".part")]
        if proc.returncode != 0 or not files:
            err = (proc.stderr or proc.stdout or "").strip()
            raise DownloadError(f"yt-dlp failed for {url}: {err or f'exit {proc.returncode}'}")
        return decode_audio_to_pcm(files[0], max_seconds=max_seconds)


def _is_social_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(host == dom or host.endswith(f".{dom}") for dom in _SOCIAL_HOSTS)


async def download_url_to_pcm(
    url: str,
    *,
    max_seconds: float | None = 45.0,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    timeout: float = 30.0,
) -> tuple[np.ndarray, float]:
    """Download an audio/video URL (pillows.su, imgur.gg, direct, or social via yt-dlp)."""
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=timeout, http2=False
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
                    decode_audio_to_pcm, dl.audio_path, max_seconds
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
                    decode_audio_to_pcm, path, max_seconds
                )
            finally:
                if is_temp:
                    path.unlink(missing_ok=True)

        if _is_social_url(url):
            return await asyncio.to_thread(_download_with_ytdlp, url, max_seconds)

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
                    decode_audio_to_pcm, path, max_seconds
                )
            finally:
                if is_temp:
                    path.unlink(missing_ok=True)
        except Exception:
            if shutil.which("yt-dlp"):
                return await asyncio.to_thread(_download_with_ytdlp, url, max_seconds)
            raise
