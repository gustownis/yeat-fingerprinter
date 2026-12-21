"""Safe server-side URL embed resolution for inline Web GUI previews."""

from __future__ import annotations

import asyncio
import html
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse, urlunparse

import httpx

from .downloader import (
    BROWSER_HEADERS,
    normalize_input_url,
    validate_public_http_url,
)
from .sheet import extract_imgur_code, extract_pillows_id

_SHORT_LINK_HOSTS = frozenset(
    {
        "vm.tiktok.com",
        "vt.tiktok.com",
        "on.soundcloud.com",
        "t.co",
    }
)
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".m4v"})

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TIKTOK_VIDEO_RE = re.compile(r"/video/(\d{8,25})")
_IG_PATH_RE = re.compile(r"^/(reel|reels|p|tv)/([A-Za-z0-9_-]+)", re.IGNORECASE)
_STREAMABLE_RE = re.compile(r"^/(?:e/|o/)?([A-Za-z0-9]{4,16})(?:/|$)")
_IFRAME_SRC_RE = re.compile(r'\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)

_ALLOWED_SC_PLAYER_HOSTS = frozenset({"w.soundcloud.com"})
_PROVIDER_LABELS = (
    ("x.com", "X"),
    ("twitter.com", "X"),
    ("reddit.com", "Reddit"),
    ("redd.it", "Reddit"),
    ("twitch.tv", "Twitch"),
    ("tiktok.com", "TikTok"),
    ("instagram.com", "Instagram"),
    ("soundcloud.com", "SoundCloud"),
    ("youtube.com", "YouTube"),
    ("youtu.be", "YouTube"),
    ("streamable.com", "Streamable"),
)


def _strip_www(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _is_short_link(url: str) -> bool:
    parsed = urlparse(url)
    host = _strip_www(parsed.hostname or "")
    if host in _SHORT_LINK_HOSTS:
        return True
    if _host_matches(host, "tiktok.com") and parsed.path.startswith("/t/"):
        return True
    return False


def _provider_label_for_host(host: str) -> str:
    if host in {"cdn.discordapp.com", "media.discordapp.net"}:
        return "Discord"
    if _host_matches(host, "catbox.moe"):
        return "Catbox"
    for domain, label in _PROVIDER_LABELS:
        if _host_matches(host, domain):
            return label
    return host or "Link"


def _extract_youtube_id(url: str) -> tuple[str | None, bool]:
    parsed = urlparse(url)
    host = _strip_www(parsed.hostname or "")
    path = parsed.path or ""
    parts = [p for p in path.split("/") if p]
    is_short = False
    vid: str | None = None

    if host == "youtu.be" and parts:
        vid = parts[0]
    elif host in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
        if path == "/watch":
            qs = parse_qs(parsed.query)
            vid = (qs.get("v") or [None])[0]
        elif len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"}:
            vid = parts[1]
            is_short = parts[0] == "shorts"

    if vid and _YT_ID_RE.match(vid):
        return vid, is_short
    return None, False


def _build_soundcloud_player_url(
    track_or_page_url: str, *, secret_token: str | None = None
) -> str:
    params: dict[str, str] = {
        "url": track_or_page_url,
        "color": "#8901b9",
        "auto_play": "false",
        "hide_related": "true",
        "show_comments": "false",
        "show_user": "true",
        "show_reposts": "false",
        "show_teaser": "false",
        "show_artwork": "true",
        "visual": "false",
    }
    if secret_token:
        params["secret_token"] = secret_token
    return "https://w.soundcloud.com/player/?" + urlencode(params)


def _rewrite_soundcloud_iframe_src(raw_html: str, fallback_url: str) -> str:
    m = _IFRAME_SRC_RE.search(raw_html or "")
    if m:
        src = html.unescape(m.group(1)).strip()
        parsed = urlparse(src)
        if parsed.scheme == "https" and _strip_www(parsed.hostname or "") in _ALLOWED_SC_PLAYER_HOSTS:
            qs = parse_qs(parsed.query)
            api_url = (qs.get("url") or [fallback_url])[0]
            secret = (qs.get("secret_token") or [None])[0]
            return _build_soundcloud_player_url(api_url, secret_token=secret)
    return _build_soundcloud_player_url(fallback_url)


def _is_soundcloud_track_path(path: str) -> bool:
    parts = [p for p in (path or "").split("/") if p]
    if len(parts) < 2:
        return False
    if parts[0].lower() in {
        "discover",
        "feed",
        "search",
        "stream",
        "you",
        "upload",
        "settings",
        "terms-of-use",
        "pages",
    }:
        return False
    return True


def _direct_media_info(url: str, host: str) -> dict[str, Any] | None:
    parsed = urlparse(url)
    ext = Path(unquote(parsed.path)).suffix.lower()
    if ext not in _AUDIO_EXTS and ext not in _VIDEO_EXTS:
        return None
    filename = Path(unquote(parsed.path)).name
    is_audio = ext in _AUDIO_EXTS
    return {
        "embeddable": True,
        "provider": _provider_label_for_host(host),
        "kind": "audio" if is_audio else "video",
        "embed_url": url,
        "canonical_url": url,
        "title": filename,
        "author": "",
        "aspect": "audio" if is_audio else "16:9",
        "needs_auth_stream": False,
    }


async def _fetch_json_safe(
    client: httpx.AsyncClient, url: str, *, timeout: float = 4.5
) -> dict[str, Any] | None:
    try:
        resp = await client.get(
            url,
            headers={"User-Agent": BROWSER_HEADERS["User-Agent"], "Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def _expand_short_url(client: httpx.AsyncClient, url: str) -> str:
    try:
        resp = await client.head(
            url,
            headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
            timeout=6.0,
        )
        if resp.status_code in {403, 405, 400}:
            async with client.stream(
                "GET",
                url,
                headers={"User-Agent": BROWSER_HEADERS["User-Agent"]},
                timeout=6.0,
            ) as g_resp:
                return str(g_resp.url)
        return str(resp.url)
    except Exception:
        return url


def _clean_canonical_url(url: str) -> str:
    p = urlparse(url)
    return urlunparse((p.scheme, p.netloc, p.path, p.params, p.query, ""))


async def resolve_url_embed(
    raw_url: str,
    *,
    start_sec: float = 0.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Resolve a public media URL into a safe inline preview descriptor."""
    clean = normalize_input_url(raw_url)
    if not clean:
        raise ValueError("URL is required.")
    await asyncio.to_thread(validate_public_http_url, clean)

    async def _guard_request(request: httpx.Request) -> None:
        await asyncio.to_thread(validate_public_http_url, str(request.url))

    owns_client = client is None
    http = client or httpx.AsyncClient(
        follow_redirects=True,
        max_redirects=5,
        timeout=6.0,
        http2=False,
        event_hooks={"request": [_guard_request]},
    )
    try:
        canonical = _clean_canonical_url(
            await _expand_short_url(http, clean) if _is_short_link(clean) else clean
        )
        await asyncio.to_thread(validate_public_http_url, canonical)
        parsed = urlparse(canonical)
        host = _strip_www(parsed.hostname or "")

        # pillows.su / imgur.gg -> proxied native <audio> stream (needs server Referer)
        if extract_pillows_id(clean) or extract_imgur_code(clean):
            provider = "pillows.su" if extract_pillows_id(clean) else "imgur.gg"
            return {
                "embeddable": True,
                "provider": provider,
                "kind": "audio",
                "embed_url": f"./api/preview-url?url={quote(clean, safe='')}",
                "canonical_url": clean,
                "title": "",
                "author": "",
                "aspect": "audio",
                "needs_auth_stream": True,
            }

        # YouTube (watch, youtu.be, shorts, live, music)
        yt_id, is_short = _extract_youtube_id(canonical)
        if yt_id:
            embed_url = f"https://www.youtube-nocookie.com/embed/{yt_id}?rel=0"
            if start_sec >= 1.0:
                embed_url += f"&start={int(start_sec)}"
            oe = await _fetch_json_safe(
                http,
                f"https://www.youtube.com/oembed?format=json&url={quote(canonical, safe='')}",
                timeout=4.0,
            )
            return {
                "embeddable": True,
                "provider": "YouTube Shorts" if is_short else "YouTube",
                "kind": "iframe",
                "embed_url": embed_url,
                "canonical_url": canonical,
                "title": str(oe.get("title") or "") if oe else "",
                "author": str(oe.get("author_name") or "") if oe else "",
                "aspect": "9:16" if is_short else "16:9",
                "needs_auth_stream": False,
            }

        # SoundCloud (including private /s-... links via oEmbed secret_token)
        if host in {"soundcloud.com", "m.soundcloud.com"} and _is_soundcloud_track_path(parsed.path):
            oe = await _fetch_json_safe(
                http,
                f"https://soundcloud.com/oembed?format=json&url={quote(canonical, safe='')}",
                timeout=5.0,
            )
            if oe and isinstance(oe.get("html"), str):
                embed_url = _rewrite_soundcloud_iframe_src(oe["html"], canonical)
                title = str(oe.get("title") or "")
                author = str(oe.get("author_name") or "")
            else:
                embed_url = _build_soundcloud_player_url(canonical)
                title = ""
                author = ""
            return {
                "embeddable": True,
                "provider": "SoundCloud",
                "kind": "iframe",
                "embed_url": embed_url,
                "canonical_url": canonical,
                "title": title,
                "author": author,
                "aspect": "audio",
                "needs_auth_stream": False,
            }

        # TikTok canonical video URL (short links expanded above)
        if _host_matches(host, "tiktok.com"):
            m_tt = _TIKTOK_VIDEO_RE.search(parsed.path)
            if m_tt:
                vid = m_tt.group(1)
                embed_url = (
                    f"https://www.tiktok.com/player/v1/{vid}"
                    "?music_info=1&description=0&autoplay=0"
                )
                oe = await _fetch_json_safe(
                    http,
                    f"https://www.tiktok.com/oembed?url={quote(canonical, safe='')}",
                    timeout=4.0,
                )
                return {
                    "embeddable": True,
                    "provider": "TikTok",
                    "kind": "iframe",
                    "embed_url": embed_url,
                    "canonical_url": canonical,
                    "title": str(oe.get("title") or "") if oe else "",
                    "author": str(oe.get("author_name") or "") if oe else "",
                    "aspect": "9:16",
                    "needs_auth_stream": False,
                }

        # Instagram reels/posts/tv
        if host == "instagram.com":
            m_ig = _IG_PATH_RE.match(parsed.path)
            if m_ig:
                seg = "reel" if m_ig.group(1).lower() == "reels" else m_ig.group(1).lower()
                code = m_ig.group(2)
                return {
                    "embeddable": True,
                    "provider": "Instagram",
                    "kind": "iframe",
                    "embed_url": f"https://www.instagram.com/{seg}/{code}/embed/",
                    "canonical_url": canonical,
                    "title": "",
                    "author": "",
                    "aspect": "9:16",
                    "needs_auth_stream": False,
                }

        # Streamable
        if host == "streamable.com":
            m_st = _STREAMABLE_RE.match(parsed.path)
            if m_st:
                code = m_st.group(1)
                return {
                    "embeddable": True,
                    "provider": "Streamable",
                    "kind": "iframe",
                    "embed_url": f"https://streamable.com/e/{code}",
                    "canonical_url": canonical,
                    "title": "",
                    "author": "",
                    "aspect": "16:9",
                    "needs_auth_stream": False,
                }

        # Direct audio/video URLs (Discord CDN, Catbox, raw media)
        direct = _direct_media_info(canonical, host)
        if direct is not None:
            return direct

        return {
            "embeddable": False,
            "provider": _provider_label_for_host(host),
            "kind": "none",
            "embed_url": "",
            "canonical_url": canonical,
            "title": "",
            "author": "",
            "aspect": "none",
            "needs_auth_stream": False,
        }
    finally:
        if owns_client:
            await http.aclose()
