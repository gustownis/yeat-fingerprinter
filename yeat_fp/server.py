"""FastAPI HTTP API and self-hosted Web GUI for yeat_fp."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .api import YeatFingerprinter
from .config import (
    DEFAULT_SHEET_GID,
    MAX_DOWNLOAD_BYTES,
    MAX_QUERY_SECONDS,
    get_db_path,
    get_sheet_id,
    load_env,
)
from .db import build_sheet_row_url
from .downloader import (
    BROWSER_HEADERS,
    DecodeError,
    DownloadError,
    _guess_extension,
    _looks_like_non_audio,
    resolve_imgur_cdn_url,
    validate_public_http_url,
)
from .metadata import (
    build_download_filename,
    enrich_track_payload,
    extract_direct_download_urls,
)
from .sheet import (
    PreparedReleasedIndex,
    _parse_mmss_sec,
    extract_imgur_code,
    extract_pillows_id,
    fetch_unreleased_tracks,
    match_export_to_released,
)

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent / "web"
_ASSETS_DIR = _WEB_DIR / "assets"
_EXPORT_CACHE_TTL_SEC = 3600.0
_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)")
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";]+)"?')
_EXPORT_TYPE_RANK = {"master": 3, "og file": 2, "og": 1, "demo": 0}


def _extract_upstream_ext(resp: httpx.Response) -> str:
    cd = resp.headers.get("content-disposition") or ""
    raw_name = ""
    m_star = _CD_FILENAME_STAR_RE.search(cd)
    if m_star:
        raw_name = unquote(m_star.group(1).strip().strip('"'))
    else:
        m_plain = _CD_FILENAME_RE.search(cd)
        if m_plain:
            raw_name = m_plain.group(1).strip()
    if raw_name:
        suffix = Path(raw_name).suffix.lower()
        if suffix and 2 <= len(suffix) <= 6 and suffix[1:].isalnum():
            return suffix
    return _guess_extension(resp.headers.get("content-type"), str(resp.url))


def _format_content_disposition(filename: str) -> str:
    ascii_fallback = (
        filename.encode("ascii", errors="ignore").decode("ascii").replace('"', "_")
    ).strip() or "yeat_track.bin"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def _build_proxy_candidates(
    urls: list[str], *, prefer_raw: bool
) -> list[tuple[str, str, dict[str, str]]]:
    candidates: list[tuple[str, str, dict[str, str]]] = []
    for url in urls:
        pid = extract_pillows_id(url)
        if pid:
            if prefer_raw:
                candidates.append(
                    ("direct", f"https://api.pillows.su/api/download/{pid}", BROWSER_HEADERS)
                )
                candidates.append(
                    ("direct", f"https://api.pillows.su/api/get/{pid}", BROWSER_HEADERS)
                )
            else:
                candidates.append(
                    ("direct", f"https://api.pillows.su/api/get/{pid}", BROWSER_HEADERS)
                )
                candidates.append(
                    ("direct", f"https://api.pillows.su/api/download/{pid}", BROWSER_HEADERS)
                )
            continue
        code = extract_imgur_code(url)
        if code:
            candidates.append(
                ("imgur", code, {"User-Agent": BROWSER_HEADERS["User-Agent"]})
            )
    return candidates


async def _open_proxy_stream(
    urls: list[str],
    *,
    prefer_raw: bool,
    range_header: str | None = None,
    allow_partial: bool = False,
) -> tuple[httpx.AsyncClient, httpx.Response, bytes, AsyncIterator[bytes]]:
    """Open the first working direct pillows.su / imgur.gg upstream audio stream."""
    candidates = _build_proxy_candidates(urls, prefer_raw=prefer_raw)
    if not candidates:
        raise HTTPException(
            status_code=404,
            detail="No direct pillowcase or leaked master download link available for this track.",
        )

    errors: list[str] = []
    for kind, target, base_headers in candidates:
        headers = dict(base_headers)
        if range_header and allow_partial:
            headers["Range"] = range_header

        client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, read=120.0),
            http2=False,
        )
        resp: httpx.Response | None = None
        try:
            stream_url = target
            if kind == "imgur":
                stream_url = await resolve_imgur_cdn_url(client, target)
                await asyncio.to_thread(validate_public_http_url, stream_url)

            req = client.build_request("GET", stream_url, headers=headers)
            resp = await client.send(req, stream=True)
            allowed_codes = {200, 206} if allow_partial else {200}
            if resp.status_code not in allowed_codes:
                errors.append(f"{kind}: HTTP {resp.status_code}")
                await resp.aclose()
                await client.aclose()
                continue

            ct = resp.headers.get("content-type")
            if ct and _looks_like_non_audio(b"", ct):
                errors.append(f"{kind}: non-audio content-type ({ct})")
                await resp.aclose()
                await client.aclose()
                continue

            aiter = resp.aiter_bytes(chunk_size=65536)
            first_chunk = b""
            async for chunk in aiter:
                if chunk:
                    first_chunk = chunk
                    break

            if not first_chunk:
                errors.append(f"{kind}: empty response")
                await resp.aclose()
                await client.aclose()
                continue

            if _looks_like_non_audio(first_chunk, ct):
                errors.append(f"{kind}: received HTML/non-audio payload")
                await resp.aclose()
                await client.aclose()
                continue

            return client, resp, first_chunk, aiter
        except Exception as exc:
            errors.append(f"{kind}: {exc}")
            if resp is not None:
                await resp.aclose()
            await client.aclose()

    logger.warning("Upstream audio proxy failed: %s", " | ".join(errors))
    raise HTTPException(
        status_code=502,
        detail="Could not fetch audio from upstream host. All mirrors failed.",
    )


def create_app(
    db_path: Path | str | None = None,
    api_key: str | None = None,
    max_concurrent_identifies: int = 4,
    enable_live_export_lookup: bool = True,
) -> FastAPI:
    """Build a FastAPI app exposing the Web GUI, /health, /stats, /identify, and /api/*."""
    load_env()
    resolved_db = get_db_path(db_path)
    expected_key = (
        api_key if api_key is not None else os.environ.get("YEAT_FP_API_KEY", "").strip()
    )
    state: dict[str, Any] = {
        "fp": None,
        "leaked_masters": {},
        "exports_refreshed_at": 0.0,
        "exports_task": None,
    }
    fp_lock = threading.Lock()
    export_lock = asyncio.Lock()
    identify_sem = asyncio.Semaphore(max(1, max_concurrent_identifies))

    def _get_fp() -> YeatFingerprinter:
        with fp_lock:
            fp = state.get("fp")
            if fp is None:
                fp = YeatFingerprinter(resolved_db)
                state["fp"] = fp
            return fp

    async def _refresh_leaked_masters() -> dict[int, dict[str, Any]]:
        if export_lock.locked():
            return dict(state["leaked_masters"])
        async with export_lock:
            try:
                fp = _get_fp()
                rel_pairs = await asyncio.to_thread(fp.db.list_indexed_released_entries)
                if not rel_pairs:
                    state["leaked_masters"] = {}
                    state["exports_refreshed_at"] = time.monotonic()
                    return {}

                sheet_id = get_sheet_id()
                parse_res = await fetch_unreleased_tracks(
                    sheet_id=sheet_id,
                    gid=DEFAULT_SHEET_GID,
                    exclude_released_exports=True,
                )
                exports = parse_res.released_exports
                if not exports:
                    state["leaked_masters"] = {}
                    state["exports_refreshed_at"] = time.monotonic()
                    return {}

                # Group duplicate links on the same sheet row so all direct mirrors are kept
                grouped_exports: dict[str, list[Any]] = {}
                for exp in exports:
                    avail_low = (exp.available_length or "").strip().lower()
                    if avail_low in {"partial", "snippet"}:
                        continue
                    gk = exp.group_key or exp.source_key
                    grouped_exports.setdefault(gk, []).append(exp)

                rel_entries = [entry for _, entry in rel_pairs]
                entry_to_tid = {id(entry): tid for tid, entry in rel_pairs}
                prep = PreparedReleasedIndex(rel_entries)

                resolved: dict[int, tuple[tuple[int, int, float], dict[str, Any]]] = {}
                for grp in grouped_exports.values():
                    lead = grp[0]
                    direct_urls = extract_direct_download_urls(
                        lead.primary_url,
                        [u for e in grp for u in (e.primary_url, *e.all_urls) if u],
                    )
                    if not direct_urls:
                        continue
                    matched = match_export_to_released(
                        lead.full_name_cell or lead.name,
                        lead.notes,
                        lead.era,
                        rel_entries,
                        entry_track_length=lead.track_length,
                        prepared=prep,
                    )
                    if matched is None:
                        continue
                    tid = entry_to_tid.get(id(matched))
                    if tid is None:
                        continue

                    exp_dur = _parse_mmss_sec(lead.track_length or "")
                    rel_dur = _parse_mmss_sec(matched.track_length or "")
                    if exp_dur is not None and rel_dur is not None and abs(exp_dur - rel_dur) > 35.0:
                        continue

                    tt_low = (lead.track_type or "").strip().lower()
                    avail_low = (lead.available_length or "").strip().lower()
                    rank = (
                        _EXPORT_TYPE_RANK.get(tt_low, 0),
                        1 if avail_low in {"og file", "full"} else 0,
                        exp_dur or 0.0,
                    )
                    prev = resolved.get(tid)
                    if prev is not None and prev[0] >= rank:
                        continue

                    if tt_low == "master":
                        label = "Leaked Master"
                    elif lead.available_length:
                        label = f"Leaked {lead.available_length}"
                    else:
                        label = "Leaked OG File"

                    resolved[tid] = (
                        rank,
                        {
                            "url": direct_urls[0],
                            "all_urls": direct_urls,
                            "label": label,
                            "quality": lead.quality,
                            "available_length": lead.available_length,
                            "sheet_url": build_sheet_row_url(
                                sheet_id,
                                lead.sheet_gid or DEFAULT_SHEET_GID,
                                lead.sheet_row,
                                sheet_tab="Unreleased",
                            ),
                            "sheet_row": lead.sheet_row,
                            "name": lead.name,
                        },
                    )

                mapping = {tid: info for tid, (_, info) in resolved.items()}
                state["leaked_masters"] = mapping
                state["exports_refreshed_at"] = time.monotonic()
                logger.info(
                    "Resolved %d 1:1 Unreleased leaked master link(s) for Released rows",
                    len(mapping),
                )
                return dict(mapping)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Could not refresh Unreleased leaked master map: %s", exc)
                state["exports_refreshed_at"] = time.monotonic()
                return dict(state["leaked_masters"])

    def _schedule_export_refresh_if_stale() -> None:
        if not enable_live_export_lookup:
            return
        task = state.get("exports_task")
        if task is not None and not task.done():
            return
        last_ts = float(state.get("exports_refreshed_at") or 0.0)
        if last_ts > 0.0 and (time.monotonic() - last_ts) < _EXPORT_CACHE_TTL_SEC:
            return
        try:
            loop = asyncio.get_running_loop()
            state["exports_task"] = loop.create_task(_refresh_leaked_masters())
        except RuntimeError:
            pass

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        state["fp"] = YeatFingerprinter(resolved_db)
        if enable_live_export_lookup:
            state["exports_task"] = asyncio.create_task(_refresh_leaked_masters())
        try:
            yield
        finally:
            task = state.get("exports_task")
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            state["exports_task"] = None
            fp = state.pop("fp", None)
            if fp is not None:
                fp.close()

    app = FastAPI(
        title="Yeat Fingerprinter API",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.refresh_leaked_masters = _refresh_leaked_masters

    if _ASSETS_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_ASSETS_DIR)), name="assets")

    def _check_auth(x_api_key: str | None) -> None:
        if expected_key and not hmac.compare_digest(x_api_key or "", expected_key):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    def _enrich_dict(fp: YeatFingerprinter, track_dict: dict[str, Any]) -> dict[str, Any]:
        tid = int(track_dict.get("track_id") or track_dict.get("id") or 0)
        gkey = str(track_dict.get("group_key") or "")
        link_count = int(track_dict.get("link_count") or 1)
        siblings = fp.db.get_group_clips(gkey) if (gkey and link_count > 1) else []
        leaked_master = state["leaked_masters"].get(tid) if tid else None
        return enrich_track_payload(
            track_dict, sibling_clips=siblings, leaked_master=leaked_master
        )

    def _resolve_track_download_urls(
        fp: YeatFingerprinter, track_id: int, url_index: int | None
    ) -> tuple[dict[str, Any], list[str]]:
        track = fp.db.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found.")

        enriched = _enrich_dict(fp, track)
        direct_urls = extract_direct_download_urls(
            str(track.get("primary_url") or ""),
            track.get("all_urls") if isinstance(track.get("all_urls"), list) else [],
        )
        if not direct_urls:
            lm = enriched["parsed"].get("leaked_master")
            if isinstance(lm, dict):
                direct_urls = extract_direct_download_urls(
                    str(lm.get("url") or ""),
                    lm.get("all_urls") if isinstance(lm.get("all_urls"), list) else [],
                )
        if not direct_urls:
            raise HTTPException(
                status_code=404,
                detail="No direct pillowcase or leaked master download link available for this track.",
            )
        if url_index is not None:
            if url_index < 0 or url_index >= len(direct_urls):
                raise HTTPException(status_code=400, detail="Invalid url_index.")
            direct_urls = [direct_urls[url_index]]
        return enriched, direct_urls

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_path = _WEB_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Web GUI assets not found.")
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    @app.get("/health")
    def health() -> dict[str, Any]:
        st = _get_fp().stats()
        tabs = st.get("by_sheet_tab", {})
        return {
            "status": "ok",
            "unique_songs": st["unique_songs"],
            "indexed_clips": st["indexed_tracks"],
            "released_clips": tabs.get("Released", 0),
            "unreleased_clips": tabs.get("Unreleased", 0),
            "fast_index_ready": st["fast_index_ready"],
            "fast_index_version": st.get("fast_index_version"),
            "fast_index_size_mb": st.get("fast_index_size_mb", 0.0),
            "auth_required": bool(expected_key),
            "last_sync_at": st.get("sync_meta", {}).get("last_sync_at", ""),
        }

    @app.get("/stats")
    def stats(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
        _check_auth(x_api_key)
        return _get_fp().stats()

    @app.get("/api/search")
    def api_search(
        q: str = Query(default="", max_length=200),
        tab: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=100),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        _schedule_export_refresh_if_stale()
        clean_q = q.strip()
        if not clean_q:
            return {"query": "", "results": []}
        norm_tab = tab.strip().lower() if tab and tab.strip() else None
        if norm_tab not in {None, "all", "released", "unreleased"}:
            raise HTTPException(status_code=400, detail="Invalid tab filter.")
        fp = _get_fp()
        rows = fp.db.search_tracks(
            clean_q,
            tab=None if norm_tab in {None, "all"} else norm_tab,
            status="indexed",
            limit=limit,
        )
        return {
            "query": clean_q,
            "results": [_enrich_dict(fp, r) for r in rows],
        }

    @app.get("/api/tracks/{track_id}")
    def api_track_detail(
        track_id: int,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        _schedule_export_refresh_if_stale()
        fp = _get_fp()
        track = fp.db.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found.")
        return _enrich_dict(fp, track)

    @app.get("/api/tracks/{track_id}/download")
    async def api_track_download(
        track_id: int,
        url_index: int | None = Query(default=None),
        prefer_raw: bool = Query(default=True),
        x_api_key: str | None = Header(default=None),
    ) -> StreamingResponse:
        _check_auth(x_api_key)
        fp = _get_fp()
        enriched, direct_urls = _resolve_track_download_urls(fp, track_id, url_index)
        client, resp, first_chunk, aiter = await _open_proxy_stream(
            direct_urls, prefer_raw=prefer_raw, allow_partial=False
        )
        ext = _extract_upstream_ext(resp)
        filename = build_download_filename(enriched, ext)
        ct = (resp.headers.get("content-type") or "application/octet-stream").split(";", 1)[0].strip()
        out_headers = {
            "Content-Disposition": _format_content_disposition(filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        }
        content_len = resp.headers.get("content-length")
        if content_len and content_len.isdigit():
            out_headers["Content-Length"] = content_len

        async def _body() -> AsyncIterator[bytes]:
            try:
                yield first_chunk
                async for chunk in aiter:
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(_body(), media_type=ct, headers=out_headers)

    @app.get("/api/tracks/{track_id}/stream")
    async def api_track_stream(
        track_id: int,
        request: Request,
        url_index: int | None = Query(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> StreamingResponse:
        _check_auth(x_api_key)
        fp = _get_fp()
        _, direct_urls = _resolve_track_download_urls(fp, track_id, url_index)
        range_hdr = request.headers.get("range")
        client, resp, first_chunk, aiter = await _open_proxy_stream(
            direct_urls,
            prefer_raw=False,
            range_header=range_hdr,
            allow_partial=True,
        )
        ct = (resp.headers.get("content-type") or "audio/mpeg").split(";", 1)[0].strip()
        out_headers = {
            "Accept-Ranges": resp.headers.get("accept-ranges") or "bytes",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        }
        for hdr_name in ("content-length", "content-range"):
            hdr_val = resp.headers.get(hdr_name)
            if hdr_val:
                out_headers[hdr_name.title()] = hdr_val

        async def _body() -> AsyncIterator[bytes]:
            try:
                yield first_chunk
                async for chunk in aiter:
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _body(), status_code=resp.status_code, media_type=ct, headers=out_headers
        )

    @app.post("/identify")
    async def identify(
        file: UploadFile | None = File(default=None),
        url: str | None = Form(default=None),
        top_k: int = Form(default=5),
        speed_search: bool = Form(default=True),
        pitch_search: bool = Form(default=True),
        timeline: bool = Form(default=False),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        _schedule_export_refresh_if_stale()
        if file is None and not (url and url.strip()):
            raise HTTPException(
                status_code=400, detail="Provide either 'file' upload or 'url' form field."
            )

        fp = _get_fp()
        top_k = max(1, min(20, top_k))

        def _enrich_response(payload: dict[str, Any]) -> dict[str, Any]:
            if timeline:
                segs = payload.get("segments")
                if isinstance(segs, list):
                    for seg in segs:
                        if isinstance(seg, dict) and isinstance(seg.get("match"), dict):
                            seg["match"] = _enrich_dict(fp, seg["match"])
                return payload
            if isinstance(payload.get("best"), dict):
                payload["best"] = _enrich_dict(fp, payload["best"])
            cands = payload.get("candidates")
            if isinstance(cands, list):
                payload["candidates"] = [
                    _enrich_dict(fp, c) if isinstance(c, dict) else c for c in cands
                ]
            return payload

        if file is not None:
            chunks: list[bytes] = []
            total_size = 0
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > MAX_DOWNLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.",
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            suffix = Path(file.filename or "clip.bin").suffix or ".bin"
            try:
                async with identify_sem:
                    if timeline:
                        res = await asyncio.to_thread(
                            fp.identify_timeline_bytes,
                            data,
                            suffix=suffix,
                            speed_search=speed_search,
                            pitch_search=pitch_search,
                        )
                    else:
                        res = await asyncio.to_thread(
                            fp.identify_bytes,
                            data,
                            suffix=suffix,
                            top_k=top_k,
                            max_seconds=MAX_QUERY_SECONDS,
                            speed_search=speed_search,
                            pitch_search=pitch_search,
                        )
                return _enrich_response(res.to_dict())
            except (DownloadError, DecodeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as exc:
                logger.exception("Unexpected error in /identify (file upload)")
                raise HTTPException(
                    status_code=500, detail="Internal server error"
                ) from exc

        assert url is not None
        clean_url = url.strip()
        try:
            async with identify_sem:
                if timeline:
                    res = await fp.identify_timeline_url(
                        clean_url,
                        speed_search=speed_search,
                        pitch_search=pitch_search,
                    )
                else:
                    res = await fp.identify_url(
                        clean_url,
                        top_k=top_k,
                        max_seconds=MAX_QUERY_SECONDS,
                        speed_search=speed_search,
                        pitch_search=pitch_search,
                    )
            return _enrich_response(res.to_dict())
        except (DownloadError, DecodeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Unexpected error in /identify (url)")
            raise HTTPException(
                status_code=500, detail="Internal server error"
            ) from exc

    return app
