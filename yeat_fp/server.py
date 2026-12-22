"""FastAPI HTTP API and self-hosted Web GUI for yeat_fp."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .api import YeatFingerprinter
from .config import (
    DEFAULT_SHEET_GID,
    FFMPEG_INDEX_TIMEOUT_SEC,
    MAX_QUERY_SECONDS,
    RELEASED_SHEET_GID,
    get_db_path,
    get_sheet_id,
    load_env,
)
from .db import (
    DatabaseInUseError,
    DspVersionMismatchError,
    build_sheet_row_url,
    extract_snapshot_to_path,
    replace_database,
)
from .embeds import resolve_url_embed
from .downloader import (
    BROWSER_HEADERS,
    DecodeError,
    DownloadError,
    _guess_extension,
    _looks_like_non_audio,
    decode_audio_to_pcm,
    download_track_audio,
    normalize_input_url,
    parse_timestamp_sec,
    resolve_imgur_cdn_url,
    select_best_pillows_urls,
    validate_public_http_url,
)
from .fingerprint import fingerprint_pcm
from .metadata import (
    build_download_filename,
    enrich_track_payload,
    extract_direct_download_urls,
    resolve_era_cover,
)
from .sheet import (
    PreparedReleasedIndex,
    TrackEntry,
    _parse_mmss_sec,
    _pick_ytdlp_urls,
    build_tracker_link_maps,
    extract_imgur_code,
    extract_pillows_id,
    fetch_all_released_yeat_rows,
    fetch_all_unreleased_yeat_rows,
    fetch_unreleased_cell_notes,
    fetch_unreleased_tracks,
    is_released_file_export,
    is_tracker_entry_unavailable,
    match_export_to_released,
    match_promoted_export_key,
    released_song_key,
)
from .sync import sync_sheet
from .text_utils import clean_plain_text, matches_ignoring_spaces
from .updater import apply_update, check_for_updates

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent / "web"
_ASSETS_DIR = _WEB_DIR / "assets"
_EXPORT_CACHE_TTL_SEC = 3600.0
_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)")
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";]+)"?')
_EXPORT_TYPE_RANK = {"master": 3, "og file": 2, "og": 1, "demo": 0}


_BAD_KEY_DETAIL = "Invalid or missing X-API-Key"
# Content-Length also counts the form around the file, which the size limit doesn't.
_FORM_OVERHEAD_BYTES = 64 * 1024


def _parse_origin(value: str) -> tuple[str, str, int] | None:
    """Split 'http(s)://host[:port]' into comparable parts, or None if it is anything else."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    return parts.scheme, parts.hostname, port or (443 if parts.scheme == "https" else 80)


def _requires_key(path: str) -> bool:
    """Whether a path is behind the API key. Its route must call _check_auth as well."""
    return path in {"/identify", "/stats"} or path.startswith("/api/")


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
    max_upload_bytes: int | None = None,
    allowed_origins: Iterable[str] | None = None,
) -> FastAPI:
    """Build a FastAPI app exposing the Web GUI, /health, /stats, /identify, and /api/*.

    allowed_origins (or YEAT_FP_ALLOWED_ORIGINS, comma-separated) lists the public addresses of
    reverse proxies that change the Host header.
    """
    load_env()
    resolved_db = get_db_path(db_path)
    expected_key = (
        api_key if api_key is not None else os.environ.get("YEAT_FP_API_KEY", "").strip()
    )
    resolved_max_upload_bytes: int | None
    if max_upload_bytes is not None:
        resolved_max_upload_bytes = max_upload_bytes if max_upload_bytes > 0 else None
    else:
        raw_mb = os.environ.get("YEAT_FP_MAX_UPLOAD_MB", "").strip()
        if raw_mb:
            try:
                parsed_mb = float(raw_mb)
                resolved_max_upload_bytes = (
                    int(parsed_mb * 1024 * 1024) if parsed_mb > 0 else None
                )
            except ValueError:
                resolved_max_upload_bytes = None
        else:
            resolved_max_upload_bytes = None
    if allowed_origins is None:
        allowed_origins = os.environ.get("YEAT_FP_ALLOWED_ORIGINS", "").split(",")
    trusted_origins: set[tuple[str, str, int]] = set()
    for entry in filter(None, map(str.strip, allowed_origins)):
        origin = _parse_origin(entry)
        if origin is None:
            logger.warning("Ignoring allowed origin %r: use the form https://example.com", entry)
        else:
            trusted_origins.add(origin)
    auto_sync_default = bool(
        enable_live_export_lookup
        and os.environ.get("YEAT_FP_AUTO_SYNC", "1").strip().lower() not in {"0", "false", "no", "off"}
    )
    state: dict[str, Any] = {
        "fp": None,
        "leaked_masters": {},
        "exports_refreshed_at": 0.0,
        "exports_task": None,
        "tracker_catalog": [],
        "tracker_catalog_by_row": {},
        "tracker_catalog_by_skey": {},
        "tracker_catalog_by_gkey": {},
        "tracker_links": {"unrel_to_rel": {}, "rel_to_unrel": {}},
        "tracker_catalog_refreshed_at": 0.0,
        "tracker_catalog_source": "",
        "tracker_task": None,
        "cell_notes": None,
        "cell_notes_refreshed_at": 0.0,
        "sync_job": {
            "status": "idle",
            "phase": "idle",
            "trigger": "",
            "started_at": "",
            "finished_at": "",
            "processed": 0,
            "total": 0,
            "already_indexed": 0,
            "newly_indexed": 0,
            "failed": 0,
            "pruned_stale": 0,
            "current_name": "",
            "error": "",
            "auto_sync_enabled": auto_sync_default,
            "last_check_at": "",
            "queued": False,
        },
        "sync_task": None,
        "queued_sync_task": None,
        "sync_cancel": None,
        "auto_sync_task": None,
        "update_status": None,
        "update_checked_at": 0.0,
    }
    fp_lock = threading.Lock()
    export_lock = asyncio.Lock()
    catalog_lock = asyncio.Lock()
    db_mut_lock = asyncio.Lock()
    update_lock = asyncio.Lock()
    identify_sem = asyncio.Semaphore(max(1, max_concurrent_identifies))

    def _get_fp() -> YeatFingerprinter:
        with fp_lock:
            fp = state.get("fp")
            if fp is None:
                fp = YeatFingerprinter(resolved_db)
                state["fp"] = fp
            return fp

    def _get_cached_cell_notes() -> dict[str, dict[int, str]]:
        cn = state.get("cell_notes")
        if cn is None:
            try:
                cn = _get_fp().db.get_unreleased_cell_notes()
            except Exception:
                cn = {"K": {}, "E": {}}
            state["cell_notes"] = cn
        return cn

    def _lookup_unrel_cell_notes(sheet_row: int) -> tuple[str, str]:
        if sheet_row <= 0:
            return "", ""
        cn = _get_cached_cell_notes()
        return str((cn.get("K") or {}).get(sheet_row) or ""), str(
            (cn.get("E") or {}).get(sheet_row) or ""
        )

    async def _refresh_cell_notes(*, force_refresh: bool = False) -> None:
        try:
            notes = await fetch_unreleased_cell_notes(
                sheet_id=get_sheet_id(),
                gid=DEFAULT_SHEET_GID,
                use_cache=not force_refresh,
            )
            state["cell_notes"] = notes
            state["cell_notes_refreshed_at"] = time.monotonic()
            await asyncio.to_thread(_get_fp().db.set_unreleased_cell_notes, notes)
        except Exception as exc:
            logger.warning("Could not refresh Unreleased cell notes: %s", exc)

    async def _refresh_leaked_masters(*, force_refresh: bool = False) -> dict[int, dict[str, Any]]:
        if export_lock.locked():
            return dict(state["leaked_masters"])
        async with export_lock:
            try:
                fp = _get_fp()
                rel_pairs = await asyncio.to_thread(
                    lambda: fp.db.list_indexed_released_entries(include_with_direct_links=True)
                )
                if not rel_pairs:
                    state["leaked_masters"] = {}
                    state["exports_refreshed_at"] = time.monotonic()
                    return {}

                sheet_id = get_sheet_id()
                parse_res = await fetch_unreleased_tracks(
                    sheet_id=sheet_id,
                    gid=DEFAULT_SHEET_GID,
                    exclude_released_exports=True,
                    use_cache=not force_refresh,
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

                all_rel_entries = [entry for _, entry in rel_pairs]
                all_entry_to_tid = {id(entry): tid for tid, entry in rel_pairs}
                tids_with_direct = {
                    tid
                    for tid, entry in rel_pairs
                    if extract_direct_download_urls(entry.primary_url, entry.all_urls)
                }
                rel_tid_by_skey: dict[str, int] = {}
                for tid, entry in rel_pairs:
                    if entry.source_key and entry.source_key.startswith(("pillows:", "imgur:")):
                        rel_tid_by_skey[entry.source_key] = tid
                prep = PreparedReleasedIndex(all_rel_entries)

                resolved: dict[int, tuple[tuple[int, int, int, int, float], dict[str, Any]]] = {}
                for grp in grouped_exports.values():
                    lead = grp[0]
                    if is_tracker_entry_unavailable(
                        lead.available_length, lead.quality, "Unreleased"
                    ):
                        continue
                    direct_urls = extract_direct_download_urls(
                        lead.primary_url,
                        [u for e in grp for u in (e.primary_url, *e.all_urls) if u],
                    )
                    if not direct_urls:
                        continue
                    exact_tid: int | None = None
                    for u in direct_urls:
                        pid = extract_pillows_id(u)
                        if pid and f"pillows:{pid}" in rel_tid_by_skey:
                            exact_tid = rel_tid_by_skey[f"pillows:{pid}"]
                            break
                        code = extract_imgur_code(u)
                        if code and f"imgur:{code}" in rel_tid_by_skey:
                            exact_tid = rel_tid_by_skey[f"imgur:{code}"]
                            break
                    same_audio = exact_tid is not None
                    if exact_tid is not None:
                        tid = exact_tid
                        matched = next((e for t, e in rel_pairs if t == exact_tid), None)
                    else:
                        matched = match_export_to_released(
                            lead.full_name_cell or lead.name,
                            lead.notes,
                            lead.era,
                            all_rel_entries,
                            entry_track_length=lead.track_length,
                            prepared=prep,
                        )
                        tid = all_entry_to_tid.get(id(matched)) if matched is not None else None
                        if tid is not None and tid in tids_with_direct:
                            continue
                    if matched is None or tid is None:
                        continue

                    exp_dur = _parse_mmss_sec(lead.track_length or "")
                    rel_dur = _parse_mmss_sec(matched.track_length or "")
                    if (
                        not same_audio
                        and exp_dur is not None
                        and rel_dur is not None
                        and abs(exp_dur - rel_dur) > 35.0
                    ):
                        continue

                    tt_low = (lead.track_type or "").strip().lower()
                    avail_low = (lead.available_length or "").strip().lower()
                    is_lossless = 1 if (lead.quality or "").strip().lower() == "lossless" else 0
                    rank = (
                        1 if same_audio else 0,
                        _EXPORT_TYPE_RANK.get(tt_low, 0),
                        is_lossless,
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

                    q_note, fd_note = _lookup_unrel_cell_notes(lead.sheet_row)
                    resolved[tid] = (
                        rank,
                        {
                            "url": direct_urls[0],
                            "all_urls": direct_urls,
                            "label": label,
                            "quality": lead.quality,
                            "available_length": lead.available_length,
                            "track_type": lead.track_type,
                            "era": lead.era,
                            "sheet_url": build_sheet_row_url(
                                sheet_id,
                                lead.sheet_gid or DEFAULT_SHEET_GID,
                                lead.sheet_row,
                                sheet_tab="Unreleased",
                            ),
                            "sheet_row": lead.sheet_row,
                            "name": lead.name,
                            "same_audio": same_audio,
                            "quality_note": q_note,
                            "file_date_note": fd_note,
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

    def _update_sync_progress(payload: dict[str, Any]) -> None:
        job = state["sync_job"]
        for k in (
            "phase",
            "processed",
            "total",
            "already_indexed",
            "newly_indexed",
            "failed",
            "pruned_stale",
            "current_name",
        ):
            if k in payload:
                job[k] = payload[k]

    async def _run_sync_job(
        *, trigger: str, retry_failed: bool, cancel_ev: asyncio.Event
    ) -> None:
        job = state["sync_job"]
        try:
            async with db_mut_lock:
                fp = _get_fp()
                summary = await sync_sheet(
                    db_path=resolved_db,
                    tab="all",
                    include_ytdlp=True,
                    retry_failed=retry_failed,
                    show_progress=False,
                    db=fp.db,
                    progress_cb=_update_sync_progress,
                    cancel_event=cancel_ev,
                    use_cache=False,
                    count_missing=trigger != "refresh",
                )
                job["already_indexed"] = summary.already_indexed
                job["newly_indexed"] = summary.newly_indexed
                job["failed"] = summary.failed
                job["pruned_stale"] = summary.pruned_stale
                job["status"] = "cancelled" if summary.cancelled else "done"
                job["phase"] = "cancelled" if summary.cancelled else "done"
                job["current_name"] = ""
                job["finished_at"] = datetime.now(timezone.utc).isoformat()
                job["last_check_at"] = job["finished_at"]
            if enable_live_export_lookup:
                await _get_tracker_catalog(force_refresh=True)
                await _refresh_leaked_masters(force_refresh=True)
        except asyncio.CancelledError:
            job["status"] = "cancelled"
            job["phase"] = "cancelled"
            job["current_name"] = ""
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            raise
        except Exception as exc:
            logger.exception("Auto-sync job failed")
            job["status"] = "error"
            job["phase"] = "error"
            job["error"] = str(exc)
            job["current_name"] = ""
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
        finally:
            if state.get("sync_cancel") is cancel_ev:
                state["sync_cancel"] = None

    def _start_sync_job(*, trigger: str, retry_failed: bool = False) -> dict[str, Any]:
        cur_task = state.get("sync_task")
        if (cur_task is not None and not cur_task.done()) or db_mut_lock.locked():
            if trigger == "manual":
                raise HTTPException(
                    status_code=409,
                    detail="A database sync or import is already running.",
                )
            return dict(state["sync_job"])

        cancel_ev = asyncio.Event()
        now_iso = datetime.now(timezone.utc).isoformat()
        state["sync_job"].update(
            {
                "status": "running",
                "phase": "fetching",
                "trigger": trigger,
                "started_at": now_iso,
                "finished_at": "",
                "processed": 0,
                "total": 0,
                "already_indexed": 0,
                "newly_indexed": 0,
                "failed": 0,
                "pruned_stale": 0,
                "current_name": "",
                "error": "",
                "last_check_at": now_iso,
            }
        )
        state["sync_cancel"] = cancel_ev
        state["sync_task"] = asyncio.create_task(
            _run_sync_job(trigger=trigger, retry_failed=retry_failed, cancel_ev=cancel_ev)
        )
        return dict(state["sync_job"])

    async def _start_queued_sync() -> None:
        try:
            while db_mut_lock.locked() or (
                state["sync_task"] is not None and not state["sync_task"].done()
            ):
                await asyncio.sleep(0.25)
            _start_sync_job(trigger="refresh")
        finally:
            state["sync_job"]["queued"] = False

    def _sync_after_refresh() -> None:
        """Index links the tracker just gained, without waiting for the next auto-sync."""
        queued = state["queued_sync_task"]
        if queued is not None and not queued.done():
            return
        # A running sync may have read the tracker before the change, so run another one after it.
        cur_task = state["sync_task"]
        if db_mut_lock.locked() or (cur_task is not None and not cur_task.done()):
            state["sync_job"]["queued"] = True
            state["queued_sync_task"] = asyncio.create_task(_start_queued_sync())
        else:
            _start_sync_job(trigger="refresh")

    async def _auto_sync_loop() -> None:
        raw_interval = os.environ.get("YEAT_FP_AUTO_SYNC_INTERVAL_SEC", "900").strip()
        try:
            interval = max(60, int(raw_interval))
        except ValueError:
            interval = 900
        await asyncio.sleep(20.0)
        while True:
            try:
                job = state["sync_job"]
                if job.get("auto_sync_enabled"):
                    st = await asyncio.to_thread(lambda: _get_fp().stats())
                    cur_task = state.get("sync_task")
                    if (
                        int(st.get("indexed_tracks") or 0) > 0
                        and (cur_task is None or cur_task.done())
                        and not db_mut_lock.locked()
                    ):
                        _start_sync_job(trigger="auto", retry_failed=False)
                        task = state.get("sync_task")
                        if task is not None:
                            await task
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background auto-sync tick failed: %s", exc)
            await asyncio.sleep(float(interval))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            state["fp"] = YeatFingerprinter(resolved_db)
        except DspVersionMismatchError as exc:
            logger.critical("Server not started: %s", exc)
            raise
        if enable_live_export_lookup:
            state["exports_task"] = asyncio.create_task(_refresh_leaked_masters())
            state["tracker_task"] = asyncio.create_task(_get_tracker_catalog())
            state["auto_sync_task"] = asyncio.create_task(_auto_sync_loop())
        try:
            yield
        finally:
            cancel_ev = state.get("sync_cancel")
            if isinstance(cancel_ev, asyncio.Event):
                cancel_ev.set()
            for key in ("auto_sync_task", "queued_sync_task", "sync_task", "exports_task", "tracker_task"):
                task = state.get(key)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                state[key] = None
            fp = state.pop("fp", None)
            if fp is not None:
                fp.close()

    def _local_catalog_fallback(fp: YeatFingerprinter) -> list[TrackEntry]:
        with fp.db._lock:
            rows = fp.db.conn.execute(
                "SELECT source_key, sheet_row, era, COALESCE(recording_era, '') AS recording_era, "
                "name, full_name_cell, notes, track_length, "
                "file_date, first_preview, leak_date, og_file_leak_date, track_type, "
                "available_length, quality, primary_url, all_urls_json, group_key, "
                "COALESCE(NULLIF(sheet_tab, ''), 'Unreleased') AS sheet_tab, sheet_gid "
                "FROM tracks WHERE status = 'indexed' AND sheet_row > 0 "
                "GROUP BY sheet_tab, sheet_row ORDER BY sheet_tab, sheet_row"
            ).fetchall()
        out: list[TrackEntry] = []
        for r in rows:
            try:
                urls = json.loads(r["all_urls_json"] or "[]")
                if not isinstance(urls, list):
                    urls = []
            except json.JSONDecodeError:
                urls = []
            out.append(
                TrackEntry(
                    source_key=str(r["source_key"] or ""),
                    sheet_row=int(r["sheet_row"] or 0),
                    era=str(r["era"] or ""),
                    recording_era=str(r["recording_era"] or ""),
                    name=str(r["name"] or ""),
                    full_name_cell=str(r["full_name_cell"] or r["name"] or ""),
                    notes=str(r["notes"] or ""),
                    track_length=str(r["track_length"] or ""),
                    file_date=str(r["file_date"] or ""),
                    first_preview=str(r["first_preview"] or ""),
                    leak_date=str(r["leak_date"] or ""),
                    og_file_leak_date=str(r["og_file_leak_date"] or ""),
                    track_type=str(r["track_type"] or ""),
                    available_length=str(r["available_length"] or ""),
                    quality=str(r["quality"] or ""),
                    primary_url=str(r["primary_url"] or ""),
                    sheet_tab=str(r["sheet_tab"] or "Unreleased"),
                    sheet_gid=str(
                        r["sheet_gid"]
                        or (RELEASED_SHEET_GID if r["sheet_tab"] == "Released" else DEFAULT_SHEET_GID)
                    ),
                    group_key=str(r["group_key"] or ""),
                    all_urls=[u for u in urls if isinstance(u, str)],
                )
            )
        return out

    def _rebuild_tracker_links(
        catalog: list[TrackEntry], by_skey: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        unrel_rows = [e for e in catalog if (e.sheet_tab or "Unreleased") != "Released"]
        rel_rows = [e for e in catalog if (e.sheet_tab or "Unreleased") == "Released"]
        by_row = {(e.sheet_tab or "Unreleased", e.sheet_row): e for e in catalog}
        cat_by_skey: dict[str, TrackEntry] = {}
        cat_by_gkey: dict[str, TrackEntry] = {}
        for e in catalog:
            etab = e.sheet_tab or "Unreleased"
            if etab == "Released" and e.group_key:
                cat_by_gkey.setdefault(e.group_key, e)
            if not is_tracker_entry_unavailable(e.available_length, e.quality, etab):
                for u in (e.primary_url, *e.all_urls):
                    if not u:
                        continue
                    pid = extract_pillows_id(u)
                    if pid:
                        sk = f"pillows:{pid}"
                        if sk not in cat_by_skey or (
                            etab == "Released" and cat_by_skey[sk].sheet_tab != "Released"
                        ):
                            cat_by_skey[sk] = e
                        continue
                    code = extract_imgur_code(u)
                    if code:
                        sk = f"imgur:{code}"
                        if sk not in cat_by_skey or (
                            etab == "Released" and cat_by_skey[sk].sheet_tab != "Released"
                        ):
                            cat_by_skey[sk] = e
        links = build_tracker_link_maps(unrel_rows, rel_rows, db_by_source_key=by_skey)
        state["tracker_catalog_by_row"] = by_row
        state["tracker_catalog_by_skey"] = cat_by_skey
        state["tracker_catalog_by_gkey"] = cat_by_gkey
        state["tracker_links"] = links
        return links

    async def _get_tracker_catalog(*, force_refresh: bool = False) -> tuple[list[TrackEntry], str]:
        now = time.monotonic()
        cached = state.get("tracker_catalog") or []
        last_ts = float(state.get("tracker_catalog_refreshed_at") or 0.0)
        if cached and not force_refresh and (now - last_ts) < 300.0:
            return cached, str(state.get("tracker_catalog_source") or "live")

        async with catalog_lock:
            now = time.monotonic()
            cached = state.get("tracker_catalog") or []
            last_ts = float(state.get("tracker_catalog_refreshed_at") or 0.0)
            if cached and not force_refresh and (now - last_ts) < 300.0:
                return cached, str(state.get("tracker_catalog_source") or "live")
            fp = _get_fp()
            _, by_skey = await asyncio.to_thread(fp.db.list_indexed_lookup)
            try:
                sheet_id = get_sheet_id()
                unrel_rows, rel_rows = await asyncio.gather(
                    fetch_all_unreleased_yeat_rows(
                        sheet_id=sheet_id, gid=DEFAULT_SHEET_GID, use_cache=not force_refresh
                    ),
                    fetch_all_released_yeat_rows(
                        sheet_id=sheet_id, gid=RELEASED_SHEET_GID, use_cache=not force_refresh
                    ),
                )
                combined = [*unrel_rows, *rel_rows]
                await asyncio.to_thread(_rebuild_tracker_links, combined, by_skey)
                state["tracker_catalog"] = combined
                state["tracker_catalog_refreshed_at"] = time.monotonic()
                state["tracker_catalog_source"] = "live"
                return combined, "live"
            except Exception as exc:
                if cached and state.get("tracker_catalog_source") == "live":
                    logger.warning("Could not refresh tracker catalog (%s); keeping the loaded one", exc)
                    await asyncio.to_thread(_rebuild_tracker_links, cached, by_skey)
                    state["tracker_catalog_refreshed_at"] = time.monotonic() - 240.0  # retry in 60 s
                    return cached, "stale"
                logger.warning("Could not fetch live tracker catalog (%s); falling back to local DB", exc)
                local_rows = await asyncio.to_thread(_local_catalog_fallback, fp)
                await asyncio.to_thread(_rebuild_tracker_links, local_rows, by_skey)
                state["tracker_catalog"] = local_rows
                state["tracker_catalog_refreshed_at"] = time.monotonic()
                state["tracker_catalog_source"] = "local"
                return local_rows, "local"

    app = FastAPI(
        title="Yeat Fingerprinter API",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.refresh_leaked_masters = _refresh_leaked_masters

    @app.middleware("http")
    async def _check_before_reading_body(request: Request, call_next: Any) -> Any:
        # FastAPI saves uploads to disk before a route runs, so its own checks come too late.
        path = request.scope["path"]
        if request.method != "OPTIONS" and _requires_key(path):
            if not _key_is_valid(request.headers.get("x-api-key")):
                return JSONResponse({"detail": _BAD_KEY_DETAIL}, status_code=401)
        if request.method == "POST" and path == "/identify" and resolved_max_upload_bytes is not None:
            length = request.headers.get("content-length") or ""
            if (
                length.isascii()
                and length.isdigit()
                and int(length) > resolved_max_upload_bytes + _FORM_OVERHEAD_BYTES
            ):
                return JSONResponse({"detail": _too_large_detail()}, status_code=413)
        return await call_next(request)

    @app.middleware("http")
    async def _block_cross_site_writes(request: Request, call_next: Any) -> Any:
        # Browsers set these headers themselves; scripts, bots and curl don't send them.
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            fetch_site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            if fetch_site == "cross-site":
                return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
            # Over plain HTTP, except on localhost, browsers only send Origin.
            if fetch_site is None and origin is not None:
                if not _is_own_origin(origin, request.headers.get("host") or ""):
                    return JSONResponse(
                        {
                            "detail": "Cross-site request blocked. If this server is behind a "
                            "proxy, add the proxy's address to YEAT_FP_ALLOWED_ORIGINS."
                        },
                        status_code=403,
                    )
        return await call_next(request)

    def _is_own_origin(origin: str, host: str) -> bool:
        parsed = _parse_origin(origin)
        if parsed is None:
            return False
        # A proxy may handle HTTPS, so take the scheme from the browser's side.
        return parsed in trusted_origins or parsed == _parse_origin(f"{parsed[0]}://{host}")

    if _ASSETS_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_ASSETS_DIR)), name="assets")

    def _key_is_valid(x_api_key: str | None) -> bool:
        return not expected_key or hmac.compare_digest(
            (x_api_key or "").encode(), expected_key.encode()
        )

    def _check_auth(x_api_key: str | None) -> None:
        if not _key_is_valid(x_api_key):
            raise HTTPException(status_code=401, detail=_BAD_KEY_DETAIL)

    def _too_large_detail() -> str:
        return f"File exceeds {(resolved_max_upload_bytes or 0) // (1024 * 1024)} MB limit."

    def _find_released_db_by_entry_urls(
        entry: TrackEntry, by_skey: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        for u in (entry.primary_url, *entry.all_urls):
            if not u:
                continue
            pid = extract_pillows_id(u)
            if pid:
                hit = by_skey.get(f"pillows:{pid}")
                if hit and str(hit.get("sheet_tab") or "").lower() == "released":
                    return hit
                continue
            code = extract_imgur_code(u)
            if code:
                hit = by_skey.get(f"imgur:{code}")
                if hit and str(hit.get("sheet_tab") or "").lower() == "released":
                    return hit
        return None

    def _classify_catalog_entry(
        entry: TrackEntry,
        by_row: dict[tuple[str, int], dict[str, Any]],
        by_skey: dict[str, dict[str, Any]],
        links_map: dict[str, Any],
    ) -> tuple[str, bool, bool, int, bool]:
        """Return (db_state, in_db, can_fetch, linked_track_id, same_audio_release)."""
        etab = entry.sheet_tab or "Unreleased"
        own = by_row.get((etab, entry.sheet_row))
        if own is not None:
            return ("in_db", True, False, int(own["track_id"]), False)
        if is_tracker_entry_unavailable(entry.available_length, entry.quality, etab):
            return ("unavailable", False, False, 0, False)
        if etab == "Unreleased":
            rel_by_url = _find_released_db_by_entry_urls(entry, by_skey)
            if rel_by_url is not None:
                return ("linked_in_db", True, False, int(rel_by_url["track_id"]), True)
            if is_released_file_export(
                entry.track_type,
                entry.notes,
                source_key=match_promoted_export_key(entry.source_key, entry.all_urls),
            ):
                lk = (links_map.get("unrel_to_rel") or {}).get(entry.sheet_row)
                if lk:
                    rel_db = by_row.get(("Released", int(lk["rel_row"])))
                    if rel_db is not None:
                        return ("linked_in_db", True, False, int(rel_db["track_id"]), False)
        can_fetch = bool(
            extract_direct_download_urls(entry.primary_url, entry.all_urls)
            or _pick_ytdlp_urls(entry.all_urls)
        )
        return ("not_in_db", False, can_fetch, 0, False)

    def _build_link_payloads_for_row(
        sheet_tab: str,
        sheet_row: int,
        by_row: dict[tuple[str, int], dict[str, Any]],
        by_skey: dict[str, dict[str, Any]],
        *,
        sheet_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        catalog_by_row: dict[tuple[str, int], TrackEntry] = state.get("tracker_catalog_by_row") or {}
        links_map: dict[str, Any] = state.get("tracker_links") or {}
        if not catalog_by_row or not links_map or sheet_row <= 0:
            return [], []
        sid = sheet_id or get_sheet_id()

        def _entry_summary(
            target_entry: TrackEntry,
            *,
            relation: str,
            exact_audio: bool,
        ) -> dict[str, Any]:
            t_tab = target_entry.sheet_tab or "Unreleased"
            db_state, in_db, _, linked_tid, _ = _classify_catalog_entry(
                target_entry, by_row, by_skey, links_map
            )
            own = by_row.get((t_tab, target_entry.sheet_row))
            return {
                "sheet_tab": t_tab,
                "sheet_row": target_entry.sheet_row,
                "name": target_entry.name,
                "era": target_entry.era,
                "recording_era": target_entry.recording_era if t_tab == "Released" else "",
                "track_type": target_entry.track_type,
                "available_length": target_entry.available_length,
                "quality": target_entry.quality,
                "relation": relation,
                "exact_audio": exact_audio,
                "db_state": db_state,
                "in_db": in_db,
                "track_id": int(own["track_id"]) if own is not None else 0,
                "linked_track_id": linked_tid,
                "cover_url": resolve_era_cover(target_entry.era)
                or (
                    resolve_era_cover(target_entry.recording_era)
                    if (t_tab == "Released" and target_entry.recording_era)
                    else ""
                ),
                "sheet_url": build_sheet_row_url(
                    sid,
                    target_entry.sheet_gid
                    or (RELEASED_SHEET_GID if t_tab == "Released" else DEFAULT_SHEET_GID),
                    target_entry.sheet_row,
                    sheet_tab=t_tab,
                ),
            }

        if (sheet_tab or "Unreleased") == "Released":
            rel_items = (links_map.get("rel_to_unrel") or {}).get(sheet_row) or []
            out_unrel: list[dict[str, Any]] = []
            for it in rel_items:
                u_entry = catalog_by_row.get(("Unreleased", int(it["unrel_row"])))
                if u_entry is None:
                    continue
                out_unrel.append(
                    _entry_summary(
                        u_entry,
                        relation=str(it.get("relation") or "alt_version"),
                        exact_audio=bool(it.get("exact_audio")),
                    )
                )
            return [], out_unrel

        lk_list = (links_map.get("unrel_to_rels") or {}).get(sheet_row)
        if not lk_list:
            single = (links_map.get("unrel_to_rel") or {}).get(sheet_row)
            lk_list = [single] if single else []
        out_rels: list[dict[str, Any]] = []
        for lk in lk_list:
            r_entry = catalog_by_row.get(("Released", int(lk["rel_row"])))
            if r_entry is None:
                continue
            out_rels.append(
                _entry_summary(
                    r_entry,
                    relation=str(lk.get("relation") or "alt_version"),
                    exact_audio=bool(lk.get("exact_audio")),
                )
            )
        return out_rels, []

    def _match_catalog_entry(
        entry: TrackEntry,
        clean_q: str,
        norm_q: str,
        q_tokens: list[str],
        target_row: int | None,
    ) -> int | None:
        if target_row is not None and entry.sheet_row == target_row:
            return 100
        if not norm_q:
            return None
        name_norm = clean_plain_text(entry.name)
        full_norm = clean_plain_text(entry.full_name_cell)
        era_norm = clean_plain_text(f"{entry.era} {entry.recording_era}".strip())
        notes_norm = clean_plain_text(entry.notes)
        if name_norm == norm_q:
            return 90
        if name_norm.startswith(norm_q):
            return 75
        if norm_q in name_norm:
            return 60
        if matches_ignoring_spaces(norm_q, name_norm):
            return 55
        if norm_q in full_norm:
            return 45
        if matches_ignoring_spaces(norm_q, full_norm):
            return 40
        if norm_q in era_norm:
            return 35
        if notes_norm:
            if len(norm_q) <= 5:
                if re.search(rf"\b{re.escape(norm_q)}\b", notes_norm):
                    return 20
            elif norm_q in notes_norm:
                return 20
        if len(q_tokens) >= 2:
            primary_hay = f"{name_norm} {full_norm} {era_norm}"
            for tok in q_tokens:
                if len(tok) <= 2:
                    if not re.search(rf"\b{re.escape(tok)}\b", primary_hay):
                        return None
                elif tok not in primary_hay:
                    return None
            return 30
        return None

    def _catalog_entry_payload(
        entry: TrackEntry,
        *,
        sheet_id: str,
        by_row: dict[tuple[str, int], dict[str, Any]],
        by_skey: dict[str, dict[str, Any]],
        links_map: dict[str, Any],
    ) -> dict[str, Any]:
        etab = entry.sheet_tab or "Unreleased"
        db_state, in_db, can_fetch, linked_tid, same_audio = _classify_catalog_entry(
            entry, by_row, by_skey, links_map
        )
        linked_releases, related_unreleased = _build_link_payloads_for_row(
            etab, entry.sheet_row, by_row, by_skey, sheet_id=sheet_id
        )
        q_note = ""
        fd_note = ""
        if etab == "Unreleased":
            q_note, fd_note = _lookup_unrel_cell_notes(entry.sheet_row)
            q_note = q_note or entry.quality_note
            fd_note = fd_note or entry.file_date_note
        payload = {
            "track_id": 0,
            "sheet_tab": etab,
            "sheet_row": entry.sheet_row,
            "name": entry.name,
            "full_name_cell": entry.full_name_cell,
            "era": entry.era,
            "recording_era": entry.recording_era if etab == "Released" else "",
            "notes": entry.notes,
            "track_length": entry.track_length,
            "file_date": entry.file_date,
            "first_preview": entry.first_preview,
            "leak_date": entry.leak_date,
            "og_file_leak_date": entry.og_file_leak_date,
            "track_type": entry.track_type,
            "available_length": entry.available_length,
            "quality": entry.quality,
            "quality_note": q_note,
            "file_date_note": fd_note,
            "primary_url": entry.primary_url,
            "all_urls": list(entry.all_urls),
            "sheet_url": build_sheet_row_url(
                sheet_id,
                entry.sheet_gid
                or (RELEASED_SHEET_GID if etab == "Released" else DEFAULT_SHEET_GID),
                entry.sheet_row,
                sheet_tab=etab,
            ),
            "db_state": db_state,
            "in_db": in_db,
            "clip_count": 0,
            "can_fetch": can_fetch,
            "linked_track_id": linked_tid,
            "same_audio_release": same_audio,
        }
        enriched = enrich_track_payload(
            payload,
            linked_release=linked_releases[0] if linked_releases else None,
            linked_releases=linked_releases,
            related_unreleased=related_unreleased,
        )
        if db_state == "linked_in_db" and same_audio and linked_tid > 0:
            enriched["parsed"]["downloadable"] = True
            enriched["parsed"]["streamable"] = True
        return enriched

    def _overlay_live_catalog_metadata(track_dict: dict[str, Any]) -> dict[str, Any]:
        catalog_by_row: dict[tuple[str, int], TrackEntry] = state.get("tracker_catalog_by_row") or {}
        if not catalog_by_row:
            return track_dict
        tab = str(track_dict.get("sheet_tab") or "Unreleased")
        srow = int(track_dict.get("sheet_row") or 0)
        gkey = str(track_dict.get("group_key") or "")
        skey = str(track_dict.get("source_key") or "")
        live = catalog_by_row.get((tab, srow)) if srow > 0 else None
        if live is None and tab == "Released" and gkey:
            cand = (state.get("tracker_catalog_by_gkey") or {}).get(gkey)
            if cand is not None:
                live = cand
        if live is None and skey:
            cand = (state.get("tracker_catalog_by_skey") or {}).get(skey)
            if cand is not None and (cand.sheet_tab or "Unreleased") == tab:
                if clean_plain_text(cand.name) == clean_plain_text(str(track_dict.get("name") or "")):
                    live = cand
        if live is None:
            return track_dict
        # Guard row-shift mismatch when row numbers changed before a DB sync
        db_name_norm = clean_plain_text(str(track_dict.get("name") or ""))
        live_name_norm = clean_plain_text(live.name)
        db_urls = (
            [u for u in track_dict.get("all_urls", []) if isinstance(u, str)]
            if isinstance(track_dict.get("all_urls"), list)
            else []
        )
        shared_url = bool(set(u.strip().lower() for u in db_urls) & set(u.strip().lower() for u in live.all_urls))
        if db_name_norm and live_name_norm and db_name_norm != live_name_norm and not shared_url:
            return track_dict

        out = dict(track_dict)
        out["era"] = live.era
        out["recording_era"] = live.recording_era if tab == "Released" else ""
        out["name"] = live.name
        out["full_name_cell"] = live.full_name_cell or live.name
        out["notes"] = live.notes
        out["track_length"] = live.track_length
        out["file_date"] = live.file_date
        out["first_preview"] = live.first_preview
        out["leak_date"] = live.leak_date
        out["og_file_leak_date"] = live.og_file_leak_date
        out["track_type"] = live.track_type
        out["available_length"] = "Released" if tab == "Released" else live.available_length
        out["quality"] = live.quality
        if tab == "Unreleased":
            q_note, fd_note = _lookup_unrel_cell_notes(live.sheet_row)
            if q_note:
                out["quality_note"] = q_note
            if fd_note:
                out["file_date_note"] = fd_note
        out["sheet_row"] = live.sheet_row
        out["sheet_url"] = build_sheet_row_url(
            get_sheet_id(),
            live.sheet_gid or (RELEASED_SHEET_GID if tab == "Released" else DEFAULT_SHEET_GID),
            live.sheet_row,
            sheet_tab=tab,
        )
        out["all_urls"] = list(dict.fromkeys([*db_urls, *live.all_urls]))
        return out

    def _enrich_dict(
        fp: YeatFingerprinter,
        track_dict: dict[str, Any],
        *,
        by_row: dict[tuple[str, int], dict[str, Any]] | None = None,
        by_skey: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        track_dict = _overlay_live_catalog_metadata(track_dict)
        tid = int(track_dict.get("track_id") or track_dict.get("id") or 0)
        gkey = str(track_dict.get("group_key") or "")
        link_count = int(track_dict.get("link_count") or 1)
        siblings = fp.db.get_group_clips(gkey) if (gkey and link_count > 1) else []
        leaked_master = state["leaked_masters"].get(tid) if tid else None
        linked_releases: list[dict[str, Any]] = []
        related_unreleased: list[dict[str, Any]] = []
        if state.get("tracker_catalog_by_row") and state.get("tracker_links"):
            if by_row is None or by_skey is None:
                by_row, by_skey = fp.db.list_indexed_lookup()
            linked_releases, related_unreleased = _build_link_payloads_for_row(
                str(track_dict.get("sheet_tab") or "Unreleased"),
                int(track_dict.get("sheet_row") or 0),
                by_row,
                by_skey,
            )
        return enrich_track_payload(
            track_dict,
            sibling_clips=siblings,
            leaked_master=leaked_master,
            linked_release=linked_releases[0] if linked_releases else None,
            linked_releases=linked_releases,
            related_unreleased=related_unreleased,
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
    async def api_search(
        q: str = Query(default="", max_length=200),
        tab: str | None = Query(default=None),
        db_status: str | None = Query(default=None),
        limit: int = Query(default=300, ge=1, le=300),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        _schedule_export_refresh_if_stale()
        clean_q = q.strip()
        if not clean_q:
            return {"query": "", "total": 0, "results": []}
        norm_tab = tab.strip().lower() if tab and tab.strip() else None
        if norm_tab not in {None, "all", "released", "unreleased"}:
            raise HTTPException(status_code=400, detail="Invalid tab filter.")
        norm_db_status = db_status.strip().lower() if db_status and db_status.strip() else None
        if norm_db_status not in {None, "all", "in_db", "not_in_db", "unavailable"}:
            raise HTTPException(status_code=400, detail="Invalid db_status filter.")

        fp = _get_fp()
        tab_arg = None if norm_tab in {None, "all"} else norm_tab
        norm_q = clean_plain_text(clean_q)
        q_tokens = norm_q.split()
        raw_num = clean_q.lstrip("#")
        target_row = int(raw_num) if raw_num.isdecimal() else None
        sheet_id = get_sheet_id()
        state_rank_map = {"in_db": 3, "linked_in_db": 2, "not_in_db": 1, "unavailable": 0}

        def _score_item(
            item: dict[str, Any], db_state: str, base_score: int | None = None
        ) -> tuple[int, int, int]:
            srow = int(item.get("sheet_row") or 0)
            if base_score is None:
                title_norm = clean_plain_text(str(item.get("name") or ""))
                score = 0
                if target_row is not None and srow == target_row:
                    score = 100
                elif title_norm == norm_q:
                    score = 90
                elif norm_q and title_norm.startswith(norm_q):
                    score = 75
                elif norm_q and norm_q in title_norm:
                    score = 60
                elif matches_ignoring_spaces(norm_q, title_norm):
                    score = 55
                else:
                    score = 35
            else:
                score = base_score
            return (score, state_rank_map.get(db_state, 0), -srow)

        ranked_results: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        seen_row_keys: set[tuple[str, int]] = set()
        by_row, by_skey = await asyncio.to_thread(fp.db.list_indexed_lookup)
        should_check_catalog = (
            enable_live_export_lookup
            or norm_db_status in {"not_in_db", "unavailable"}
            or bool(state.get("tracker_catalog"))
        )
        catalog: list[TrackEntry] = []
        if should_check_catalog:
            catalog, _ = await _get_tracker_catalog()

        # 1. Indexed DB tracks grouped by song ((sheet_tab, sheet_row) or group_key fallback)
        if norm_db_status in {None, "all", "in_db"}:
            raw_rows = await asyncio.to_thread(
                lambda: fp.db.search_tracks(
                    clean_q, tab=tab_arg, status="indexed", limit=200
                )
            )
            groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
            for r in raw_rows:
                rtab = str(r.get("sheet_tab") or "Unreleased")
                srow = int(r.get("sheet_row") or 0)
                if srow > 0:
                    seen_row_keys.add((rtab, srow))
                    gkey_tup: tuple[Any, ...] = ("row", rtab, srow)
                else:
                    gkey_tup = ("gk", str(r.get("group_key") or r.get("source_key") or r.get("id")))
                groups.setdefault(gkey_tup, []).append(r)

            for grp in groups.values():
                grp_sorted = sorted(
                    grp,
                    key=lambda x: (
                        int(x.get("link_index") or 1),
                        -float(x.get("duration_sec") or 0.0),
                        int(x.get("id") or 0),
                    ),
                )
                primary = grp_sorted[0]
                tid = int(primary.get("track_id") or primary.get("id") or 0)
                gkey = str(primary.get("group_key") or "")
                db_siblings = (
                    fp.db.get_group_clips(gkey)
                    if gkey and int(primary.get("link_count") or 1) > 1
                    else []
                )
                clip_by_id: dict[int, dict[str, Any]] = {}
                for c in [*grp_sorted, *db_siblings]:
                    cid = int(c.get("track_id") or c.get("id") or 0)
                    if cid > 0 and cid not in clip_by_id:
                        clip_by_id[cid] = c
                merged_clips = sorted(
                    clip_by_id.values(),
                    key=lambda x: (int(x.get("link_index") or 1), int(x.get("track_id") or x.get("id") or 0)),
                )
                lm = state["leaked_masters"].get(tid) if tid else None
                overlaid = _overlay_live_catalog_metadata(primary)
                linked_releases, related_unreleased = _build_link_payloads_for_row(
                    str(overlaid.get("sheet_tab") or "Unreleased"),
                    int(overlaid.get("sheet_row") or 0),
                    by_row,
                    by_skey,
                    sheet_id=sheet_id,
                )
                enriched = enrich_track_payload(
                    overlaid,
                    sibling_clips=merged_clips,
                    leaked_master=lm,
                    linked_release=linked_releases[0] if linked_releases else None,
                    linked_releases=linked_releases,
                    related_unreleased=related_unreleased,
                )
                enriched["db_state"] = "in_db"
                enriched["in_db"] = True
                enriched["clip_count"] = max(1, len(merged_clips))
                enriched["can_fetch"] = False
                enriched["linked_track_id"] = tid
                enriched["same_audio_release"] = False
                ranked_results.append((_score_item(enriched, "in_db"), enriched))

        # 2. Live/cached tracker entries (plus indexed rows matching newly updated live era/metadata)
        if should_check_catalog:
            links_map = state.get("tracker_links") or {}
            for entry in catalog:
                etab = entry.sheet_tab or "Unreleased"
                if tab_arg and etab.lower() != tab_arg:
                    continue
                rk = (etab, entry.sheet_row)
                if rk in seen_row_keys:
                    continue
                match_score = _match_catalog_entry(entry, clean_q, norm_q, q_tokens, target_row)
                if match_score is None:
                    continue
                if rk in by_row:
                    if norm_db_status in {None, "all", "in_db"}:
                        own_tid = int(by_row[rk]["track_id"])
                        track_row = fp.db.get_track_by_id(own_tid)
                        if track_row is not None:
                            seen_row_keys.add(rk)
                            enriched = _enrich_dict(fp, track_row, by_row=by_row, by_skey=by_skey)
                            enriched["db_state"] = "in_db"
                            enriched["in_db"] = True
                            enriched["clip_count"] = max(1, len(enriched.get("parsed", {}).get("clips") or []))
                            enriched["can_fetch"] = False
                            enriched["linked_track_id"] = own_tid
                            enriched["same_audio_release"] = False
                            ranked_results.append((_score_item(enriched, "in_db", match_score), enriched))
                    continue
                db_state, _, _, _, _ = _classify_catalog_entry(
                    entry, by_row, by_skey, links_map
                )
                if norm_db_status == "in_db" and db_state != "linked_in_db":
                    continue
                if norm_db_status == "not_in_db" and db_state != "not_in_db":
                    continue
                if norm_db_status == "unavailable" and db_state != "unavailable":
                    continue
                seen_row_keys.add(rk)
                enriched = _catalog_entry_payload(
                    entry,
                    sheet_id=sheet_id,
                    by_row=by_row,
                    by_skey=by_skey,
                    links_map=links_map,
                )
                ranked_results.append((_score_item(enriched, db_state, match_score), enriched))

        ranked_results.sort(key=lambda pair: pair[0], reverse=True)
        return {
            "query": clean_q,
            "total": len(ranked_results),
            "results": [item for _, item in ranked_results[:limit]],
        }

    @app.get("/api/tracker/entry")
    async def api_tracker_entry(
        tab: str = Query(...),
        row: int = Query(..., ge=1),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        norm_tab = tab.strip().title()
        if norm_tab not in {"Released", "Unreleased"}:
            raise HTTPException(status_code=400, detail="Invalid tab parameter.")
        fp = _get_fp()
        by_row, by_skey = await asyncio.to_thread(fp.db.list_indexed_lookup)
        own = by_row.get((norm_tab, row))
        if own is not None:
            track = fp.db.get_track_by_id(int(own["track_id"]))
            if track is not None:
                enriched = _enrich_dict(fp, track, by_row=by_row, by_skey=by_skey)
                enriched["db_state"] = "in_db"
                enriched["in_db"] = True
                enriched["can_fetch"] = False
                enriched["linked_track_id"] = int(own["track_id"])
                enriched["same_audio_release"] = False
                return enriched

        await _get_tracker_catalog()
        entry = (state.get("tracker_catalog_by_row") or {}).get((norm_tab, row))
        if entry is None:
            raise HTTPException(
                status_code=404, detail=f"Tracker entry {norm_tab} #{row} was not found."
            )
        return _catalog_entry_payload(
            entry,
            sheet_id=get_sheet_id(),
            by_row=by_row,
            by_skey=by_skey,
            links_map=state.get("tracker_links") or {},
        )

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

    @app.get("/api/tracker/entries")
    async def api_tracker_entries(
        q: str = Query(default="", max_length=200),
        tab: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=60),
        refresh: bool = Query(default=False),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        norm_tab = tab.strip().lower() if tab and tab.strip() else None
        if norm_tab not in {None, "all", "released", "unreleased"}:
            raise HTTPException(status_code=400, detail="Invalid tab filter.")
        catalog, src = await _get_tracker_catalog(force_refresh=refresh)
        clean_q = clean_plain_text(q)
        if not clean_q:
            return {
                "query": "",
                "source": src,
                "total_catalog": len(catalog),
                "results": [],
            }

        q_tokens = clean_q.split()
        raw_num = q.strip().lstrip("#")
        target_row = int(raw_num) if raw_num.isdecimal() else None

        fp = _get_fp()
        by_row, by_skey = await asyncio.to_thread(fp.db.list_indexed_lookup)
        links_map = state.get("tracker_links") or {}
        sheet_id = get_sheet_id()
        state_rank_map = {"not_in_db": 3, "unavailable": 2, "linked_in_db": 1, "in_db": 0}

        scored: list[tuple[int, int, int, TrackEntry]] = []
        for entry in catalog:
            etab_low = (entry.sheet_tab or "Unreleased").lower()
            if norm_tab in {"released", "unreleased"} and etab_low != norm_tab:
                continue
            match_score = _match_catalog_entry(entry, q.strip(), clean_q, q_tokens, target_row)
            if match_score is None:
                continue
            db_state, _, _, _, _ = _classify_catalog_entry(
                entry, by_row, by_skey, links_map
            )
            scored.append(
                (match_score, state_rank_map.get(db_state, 0), -entry.sheet_row, entry)
            )

        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        out = [
            _catalog_entry_payload(
                entry,
                sheet_id=sheet_id,
                by_row=by_row,
                by_skey=by_skey,
                links_map=links_map,
            )
            for _, _, _, entry in scored[:limit]
        ]

        return {
            "query": q.strip(),
            "source": src,
            "total_catalog": len(catalog),
            "results": out,
        }

    @app.post("/api/tracker/refresh")
    async def api_tracker_refresh(
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        catalog, src = await _get_tracker_catalog(force_refresh=True)
        if enable_live_export_lookup:
            await _refresh_cell_notes(force_refresh=True)
            await _refresh_leaked_masters(force_refresh=True)
            # Like auto-sync, don't start a full download into an empty database.
            stats = await asyncio.to_thread(lambda: _get_fp().stats())
            if src == "live" and int(stats.get("indexed_tracks") or 0) > 0:
                _sync_after_refresh()
        return {
            "status": "ok",
            "sync": dict(state["sync_job"]),
            "total_catalog": len(catalog),
            "source": src,
            "refreshed_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.post("/api/database/sync/start")
    async def api_database_sync_start(
        retry_failed: bool = Form(default=False),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        job = _start_sync_job(trigger="manual", retry_failed=retry_failed)
        return {"status": "started", "sync": job}

    @app.get("/api/database/sync/status")
    def api_database_sync_status(
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        return {"sync": dict(state["sync_job"]), "health": health()}

    @app.post("/api/database/sync/cancel")
    def api_database_sync_cancel(
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        queued = state["queued_sync_task"]
        if queued is not None and not queued.done():
            queued.cancel()
            state["sync_job"]["queued"] = False
        cancel_ev = state.get("sync_cancel")
        cur_task = state.get("sync_task")
        if cur_task is not None and not cur_task.done() and isinstance(cancel_ev, asyncio.Event):
            cancel_ev.set()
            state["sync_job"]["phase"] = "cancelling"
            return {"status": "cancelling", "sync": dict(state["sync_job"])}
        return {"status": "idle", "sync": dict(state["sync_job"])}

    @app.post("/api/database/auto-sync")
    def api_database_auto_sync(
        enabled: bool = Form(...),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        state["sync_job"]["auto_sync_enabled"] = bool(enabled)
        return {"auto_sync_enabled": bool(enabled)}

    @app.post("/api/database/import")
    async def api_database_import(
        file: UploadFile | None = File(default=None),
        url: str | None = Form(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        clean_url = (url or "").strip()
        if file is None and not clean_url:
            raise HTTPException(
                status_code=400,
                detail="Provide a snapshot file (.db.xz, .zip, or .db) or a direct URL.",
            )

        async with db_mut_lock:
            raw_tmp: Path | None = None
            staged_db = resolved_db.with_suffix(".import.tmp")
            original_name = ""
            try:
                if file is not None:
                    original_name = file.filename or "snapshot.bin"
                    raw_suffix = Path(original_name).suffix
                    suffix = raw_suffix if re.match(r"^\.[a-zA-Z0-9]{1,8}$", raw_suffix) else ".bin"
                    with tempfile.NamedTemporaryFile(
                        prefix="yeatfp_dbimp_", suffix=suffix, delete=False
                    ) as tf:
                        raw_tmp = Path(tf.name)
                        while True:
                            chunk = await file.read(1024 * 1024)
                            if not chunk:
                                break
                            tf.write(chunk)
                else:
                    await asyncio.to_thread(validate_public_http_url, clean_url)

                    async def _guard_req(req: httpx.Request) -> None:
                        await asyncio.to_thread(validate_public_http_url, str(req.url))

                    low_url = clean_url.lower().split("?", 1)[0]
                    original_name = Path(low_url).name or "snapshot.bin"
                    raw_suffix = Path(original_name).suffix
                    suffix = raw_suffix if re.match(r"^\.[a-zA-Z0-9]{1,8}$", raw_suffix) else ".bin"
                    fd, tmp_name = tempfile.mkstemp(prefix="yeatfp_dburl_", suffix=suffix)
                    os.close(fd)
                    raw_tmp = Path(tmp_name)
                    async with httpx.AsyncClient(
                        follow_redirects=True,
                        timeout=httpx.Timeout(120.0, connect=20.0),
                        event_hooks={"request": [_guard_req]},
                    ) as client:
                        async with client.stream("GET", clean_url) as resp:
                            resp.raise_for_status()
                            with raw_tmp.open("wb") as out_f:
                                async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                                    if chunk:
                                        out_f.write(chunk)

                # Extract & validate into staged_db BEFORE closing or modifying live DB.
                await asyncio.to_thread(
                    extract_snapshot_to_path,
                    raw_tmp,
                    staged_db,
                    original_name=original_name,
                )

                def _open_new() -> YeatFingerprinter:
                    new_fp = YeatFingerprinter(resolved_db)
                    try:
                        new_fp.db.build_fast_index()
                    except BaseException:
                        new_fp.close()
                        raise
                    return new_fp

                def _swap_and_rebuild() -> dict[str, Any]:
                    with fp_lock:
                        old_fp = state.get("fp")
                        if old_fp is not None:
                            old_fp.close()
                            state["fp"] = None
                        resolved_db.parent.mkdir(parents=True, exist_ok=True)
                        new_fp = replace_database(staged_db, resolved_db, _open_new)
                        state["fp"] = new_fp
                        state["leaked_masters"] = {}
                        state["exports_refreshed_at"] = 0.0
                        if state.get("tracker_catalog"):
                            _, new_by_skey = new_fp.db.list_indexed_lookup()
                            _rebuild_tracker_links(state["tracker_catalog"], new_by_skey)
                        return new_fp.stats()

                st = await asyncio.to_thread(_swap_and_rebuild)
                _schedule_export_refresh_if_stale()
                tabs = st.get("by_sheet_tab", {})
                return {
                    "status": "ok",
                    "stats": {
                        "status": "ok",
                        "auth_required": bool(expected_key),
                        "unique_songs": st["unique_songs"],
                        "indexed_clips": st["indexed_tracks"],
                        "released_clips": tabs.get("Released", 0),
                        "unreleased_clips": tabs.get("Unreleased", 0),
                        "fast_index_ready": st["fast_index_ready"],
                        "fast_index_version": st.get("fast_index_version"),
                        "fast_index_size_mb": st.get("fast_index_size_mb", 0.0),
                        "last_sync_at": st.get("sync_meta", {}).get("last_sync_at", ""),
                    },
                }
            except (ValueError, DownloadError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except DatabaseInUseError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=502, detail=f"Could not download snapshot URL: {exc}"
                ) from exc
            except HTTPException:
                raise
            except Exception as exc:
                logger.exception("Unexpected error in /api/database/import")
                raise HTTPException(
                    status_code=500, detail="Internal server error while importing database."
                ) from exc
            finally:
                if raw_tmp is not None:
                    raw_tmp.unlink(missing_ok=True)
                staged_db.unlink(missing_ok=True)
                if file is not None:
                    await file.close()

    @app.post("/api/database/add-track")
    async def api_database_add_track(
        file: UploadFile = File(...),
        sheet_tab: str = Form(...),
        sheet_row: int = Form(...),
        replace_existing: bool = Form(default=True),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        norm_tab = sheet_tab.strip().title()
        if norm_tab not in {"Released", "Unreleased"} or sheet_row <= 0:
            raise HTTPException(
                status_code=400,
                detail="Provide a valid sheet_tab ('Released' or 'Unreleased') and positive sheet_row.",
            )

        catalog, _ = await _get_tracker_catalog()
        matched_entry = next(
            (e for e in catalog if e.sheet_tab == norm_tab and e.sheet_row == sheet_row),
            None,
        )
        if matched_entry is None:
            raise HTTPException(
                status_code=404,
                detail=f"Tracker entry {norm_tab} #{sheet_row} was not found.",
            )

        if is_tracker_entry_unavailable(
            matched_entry.available_length, matched_entry.quality, norm_tab
        ):
            raise HTTPException(
                status_code=422,
                detail="This track isn't out on the tracker (Confirmed, Rumored, Not Available, or Lost), so attaching a file doesn't make sense.",
            )

        fp_add = _get_fp()
        by_row_add, by_skey_add = await asyncio.to_thread(fp_add.db.list_indexed_lookup)
        add_state, _, _, _, _ = _classify_catalog_entry(
            matched_entry, by_row_add, by_skey_add, state.get("tracker_links") or {}
        )
        if add_state in {"in_db", "linked_in_db"}:
            raise HTTPException(
                status_code=409,
                detail="This tracker entry is already in your database.",
            )

        raw_suffix = Path(file.filename or "track.bin").suffix
        suffix = raw_suffix if re.match(r"^\.[a-zA-Z0-9]{1,8}$", raw_suffix) else ".bin"
        tmp_path: Path | None = None
        hasher = hashlib.sha1()
        try:
            with tempfile.NamedTemporaryFile(
                prefix="yeatfp_add_", suffix=suffix, delete=False
            ) as tf:
                tmp_path = Path(tf.name)
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    tf.write(chunk)
            file_digest = hasher.hexdigest()[:16]

            async with db_mut_lock:
                pcm, duration_sec = await asyncio.to_thread(
                    decode_audio_to_pcm,
                    tmp_path,
                    None,
                    timeout=FFMPEG_INDEX_TIMEOUT_SEC,
                )
                landmarks = await asyncio.to_thread(fingerprint_pcm, pcm)
                if not landmarks:
                    raise DecodeError("Extracted 0 fingerprint landmarks from this file.")

                def _insert_and_rebuild() -> tuple[int, dict[str, Any] | None]:
                    fp = _get_fp()
                    if norm_tab == "Released":
                        stable_gk = released_song_key(
                            matched_entry.era, matched_entry.name, matched_entry.track_type
                        )
                        idx_entry = dc_replace(
                            matched_entry,
                            source_key=f"local:{stable_gk}",
                            group_key=stable_gk,
                            link_index=1,
                            link_count=1,
                            available_length="Released",
                        )
                        added_count = fp.db.upsert_indexed_track(
                            idx_entry, "local_rip", duration_sec, landmarks
                        )
                        if replace_existing:
                            fp.db.dedupe_released_rows()
                    else:
                        new_source_key = f"local:unreleased:{file_digest}"
                        with fp.db._lock:
                            existing_rows = fp.db.conn.execute(
                                "SELECT id, group_key, link_index FROM tracks "
                                "WHERE status = 'indexed' AND sheet_tab = 'Unreleased' AND sheet_row = ?",
                                (sheet_row,),
                            ).fetchall()
                        if replace_existing:
                            del_ids = {int(r["id"]) for r in existing_rows}
                            if del_ids:
                                fp.db.delete_tracks_bulk(del_ids)
                            idx_entry = dc_replace(
                                matched_entry,
                                source_key=new_source_key,
                                group_key=matched_entry.group_key or new_source_key,
                                link_index=1,
                                link_count=1,
                            )
                        else:
                            if existing_rows:
                                grp_key = str(
                                    existing_rows[0]["group_key"]
                                    or matched_entry.group_key
                                    or new_source_key
                                )
                                next_idx = max(int(r["link_index"] or 1) for r in existing_rows) + 1
                                new_count = len(existing_rows) + 1
                                with fp.db._lock, fp.db.conn:
                                    fp.db.conn.execute(
                                        "UPDATE tracks SET link_count = ? WHERE group_key = ?",
                                        (new_count, grp_key),
                                    )
                                    fp.db._write_gen += 1
                            else:
                                grp_key = matched_entry.group_key or new_source_key
                                next_idx = 1
                                new_count = 1
                            idx_entry = dc_replace(
                                matched_entry,
                                source_key=new_source_key,
                                group_key=grp_key,
                                link_index=next_idx,
                                link_count=new_count,
                            )
                        added_count = fp.db.upsert_indexed_track(
                            idx_entry, "local_rip", duration_sec, landmarks
                        )

                    fp.db.build_fast_index()
                    with fp.db._lock:
                        row = fp.db.conn.execute(
                            "SELECT id FROM tracks WHERE source_key = ?",
                            (idx_entry.source_key,),
                        ).fetchone()
                    saved_track = fp.db.get_track_by_id(int(row["id"])) if row else None
                    return added_count, saved_track

                added, saved = await asyncio.to_thread(_insert_and_rebuild)
                enriched_saved = _enrich_dict(_get_fp(), saved) if saved else None
                return {
                    "status": "ok",
                    "track": enriched_saved,
                    "landmarks_added": added,
                    "duration_sec": round(duration_sec, 2),
                    "health": health(),
                }
        except (DownloadError, DecodeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Unexpected error in /api/database/add-track")
            raise HTTPException(
                status_code=500, detail="Internal server error while indexing track."
            ) from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            await file.close()

    @app.post("/api/database/fetch-track")
    async def api_database_fetch_track(
        sheet_tab: str = Form(...),
        sheet_row: int = Form(...),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        norm_tab = sheet_tab.strip().title()
        if norm_tab not in {"Released", "Unreleased"} or sheet_row <= 0:
            raise HTTPException(
                status_code=400,
                detail="Provide a valid sheet_tab ('Released' or 'Unreleased') and positive sheet_row.",
            )

        catalog, _ = await _get_tracker_catalog()
        matched_entry = next(
            (e for e in catalog if e.sheet_tab == norm_tab and e.sheet_row == sheet_row),
            None,
        )
        if matched_entry is None:
            raise HTTPException(
                status_code=404,
                detail=f"Tracker entry {norm_tab} #{sheet_row} was not found.",
            )

        if is_tracker_entry_unavailable(
            matched_entry.available_length, matched_entry.quality, norm_tab
        ):
            raise HTTPException(
                status_code=422,
                detail="This tracker entry is marked Confirmed, Rumored, Not Available, or Lost and has no downloadable audio.",
            )

        fp_guard = _get_fp()
        by_row_guard, by_skey_guard = await asyncio.to_thread(fp_guard.db.list_indexed_lookup)
        if norm_tab == "Unreleased":
            rel_by_url = _find_released_db_by_entry_urls(matched_entry, by_skey_guard)
            if rel_by_url is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"This export's audio is already indexed under Released: {rel_by_url['name']} (#{rel_by_url['sheet_row']}).",
                )
            if is_released_file_export(
                matched_entry.track_type,
                matched_entry.notes,
                source_key=match_promoted_export_key(
                    matched_entry.source_key, matched_entry.all_urls
                ),
            ):
                lk = ((state.get("tracker_links") or {}).get("unrel_to_rel") or {}).get(
                    matched_entry.sheet_row
                )
                if lk:
                    rel_db = by_row_guard.get(("Released", int(lk["rel_row"])))
                    if rel_db is not None:
                        raise HTTPException(
                            status_code=409,
                            detail=f"This export's audio is already indexed under Released: {rel_db['name']} (#{rel_db['sheet_row']}).",
                        )

        ordered_urls = list(
            dict.fromkeys([u for u in (matched_entry.primary_url, *matched_entry.all_urls) if u])
        )
        pillows_ids = list(
            dict.fromkeys(pid for u in ordered_urls if (pid := extract_pillows_id(u)) is not None)
        )
        imgur_codes = list(
            dict.fromkeys(code for u in ordered_urls if (code := extract_imgur_code(u)) is not None)
        )
        yt_urls = _pick_ytdlp_urls(ordered_urls)

        candidates: list[TrackEntry] = []
        if norm_tab == "Released":
            stable_gk = released_song_key(
                matched_entry.era, matched_entry.name, matched_entry.track_type
            )
            if pillows_ids:
                if len(pillows_ids) >= 2:
                    ordered_urls = await select_best_pillows_urls(
                        ordered_urls,
                        notes=matched_entry.notes,
                        track_length=matched_entry.track_length,
                        quality=matched_entry.quality,
                    )
                    pillows_ids = list(
                        dict.fromkeys(
                            pid for u in ordered_urls if (pid := extract_pillows_id(u)) is not None
                        )
                    )
                    imgur_codes = list(
                        dict.fromkeys(
                            code for u in ordered_urls if (code := extract_imgur_code(u)) is not None
                        )
                    )
                candidates.append(
                    dc_replace(
                        matched_entry,
                        source_key=f"pillows:{pillows_ids[0]}",
                        primary_url=f"https://pillows.su/f/{pillows_ids[0]}",
                        group_key=stable_gk,
                        link_index=1,
                        link_count=1,
                        fallback_urls=[
                            *[f"https://pillows.su/f/{p}" for p in pillows_ids[1:]],
                            *[f"https://imgur.gg/f/{c}" for c in imgur_codes],
                        ],
                        all_urls=ordered_urls,
                    )
                )
            elif imgur_codes:
                candidates.append(
                    dc_replace(
                        matched_entry,
                        source_key=f"imgur:{imgur_codes[0]}",
                        primary_url=f"https://imgur.gg/f/{imgur_codes[0]}",
                        group_key=stable_gk,
                        link_index=1,
                        link_count=1,
                        fallback_urls=[f"https://imgur.gg/f/{c}" for c in imgur_codes[1:]],
                        all_urls=ordered_urls,
                    )
                )
            elif yt_urls:
                digest = hashlib.sha1(yt_urls[0].encode("utf-8")).hexdigest()[:16]
                candidates.append(
                    dc_replace(
                        matched_entry,
                        source_key=f"ytdlp:{digest}",
                        primary_url=yt_urls[0],
                        group_key=stable_gk,
                        link_index=1,
                        link_count=1,
                        fallback_urls=yt_urls[1:],
                        all_urls=ordered_urls,
                    )
                )
        else:
            if pillows_ids:
                grp_key = f"song:pillows:{pillows_ids[0]}"
                imgur_urls = [f"https://imgur.gg/f/{c}" for c in imgur_codes]
                for idx, pid in enumerate(pillows_ids, start=1):
                    candidates.append(
                        dc_replace(
                            matched_entry,
                            source_key=f"pillows:{pid}",
                            primary_url=f"https://pillows.su/f/{pid}",
                            group_key=grp_key,
                            link_index=idx,
                            link_count=len(pillows_ids),
                            fallback_urls=list(imgur_urls),
                            all_urls=ordered_urls,
                        )
                    )
            elif imgur_codes:
                grp_key = f"song:imgur:{imgur_codes[0]}"
                for idx, code in enumerate(imgur_codes, start=1):
                    candidates.append(
                        dc_replace(
                            matched_entry,
                            source_key=f"imgur:{code}",
                            primary_url=f"https://imgur.gg/f/{code}",
                            group_key=grp_key,
                            link_index=idx,
                            link_count=len(imgur_codes),
                            fallback_urls=[],
                            all_urls=ordered_urls,
                        )
                    )
            elif yt_urls:
                digest = hashlib.sha1(yt_urls[0].encode("utf-8")).hexdigest()[:16]
                candidates.append(
                    dc_replace(
                        matched_entry,
                        source_key=f"ytdlp:{digest}",
                        primary_url=yt_urls[0],
                        group_key=f"song:ytdlp:{digest}",
                        link_index=1,
                        link_count=1,
                        fallback_urls=yt_urls[1:],
                        all_urls=ordered_urls,
                    )
                )

        if not candidates:
            raise HTTPException(
                status_code=422,
                detail="This tracker entry has no supported downloadable audio link (pillows.su, imgur.gg, SoundCloud, or YouTube). Use Upload Local File instead.",
            )

        async with db_mut_lock:
            errors: list[str] = []
            clips_added = 0
            total_landmarks = 0
            first_source_key = ""
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(60.0, connect=15.0),
                http2=False,
            ) as client:
                for cand in candidates:
                    try:
                        dl = await download_track_audio(cand, client)
                        try:
                            pcm, dur_sec = await asyncio.to_thread(
                                decode_audio_to_pcm,
                                dl.audio_path,
                                None,
                                timeout=FFMPEG_INDEX_TIMEOUT_SEC,
                            )
                            lms = await asyncio.to_thread(fingerprint_pcm, pcm)
                            if not lms:
                                errors.append(f"{cand.source_key}: extracted 0 landmarks")
                                continue
                            fp = _get_fp()
                            added = await asyncio.to_thread(
                                fp.db.upsert_indexed_track,
                                cand,
                                dl.source_used,
                                dur_sec,
                                lms,
                            )
                            clips_added += 1
                            total_landmarks += added
                            if not first_source_key:
                                first_source_key = cand.source_key
                        finally:
                            dl.cleanup()
                    except Exception as exc:
                        errors.append(f"{cand.source_key}: {exc}")

            if clips_added == 0:
                msg = errors[0] if errors else "Download failed."
                raise HTTPException(
                    status_code=422,
                    detail=f"Could not download/index audio for this entry: {msg}",
                )

            def _finalize() -> dict[str, Any] | None:
                fp = _get_fp()
                if norm_tab == "Released":
                    fp.db.dedupe_released_rows()
                fp.db.build_fast_index()
                with fp.db._lock:
                    row = fp.db.conn.execute(
                        "SELECT id FROM tracks WHERE source_key = ?",
                        (first_source_key,),
                    ).fetchone()
                return fp.db.get_track_by_id(int(row["id"])) if row else None

            saved = await asyncio.to_thread(_finalize)
            enriched = _enrich_dict(_get_fp(), saved) if saved else None
            if enriched is not None:
                enriched["in_db"] = True
                enriched["clip_count"] = max(clips_added, len(enriched.get("parsed", {}).get("clips") or []))
                enriched["can_fetch"] = False
            return {
                "status": "ok",
                "track": enriched,
                "clips_added": clips_added,
                "landmarks_added": total_landmarks,
                "errors": errors,
                "health": health(),
            }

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

    @app.get("/api/url-embed")
    async def api_url_embed(
        url: str = Query(..., min_length=1),
        start_sec: float = Query(default=0.0, ge=0.0),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        try:
            return await resolve_url_embed(url, start_sec=start_sec)
        except (ValueError, DownloadError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/preview-url")
    async def api_preview_url(
        request: Request,
        url: str = Query(..., min_length=1),
        x_api_key: str | None = Header(default=None),
    ) -> StreamingResponse:
        _check_auth(x_api_key)
        clean = normalize_input_url(url)
        if not (extract_pillows_id(clean) or extract_imgur_code(clean)):
            raise HTTPException(
                status_code=400,
                detail="Only pillows.su and imgur.gg URLs are supported for proxied preview.",
            )
        range_hdr = request.headers.get("range")
        client, resp, first_chunk, aiter = await _open_proxy_stream(
            [clean],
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

    @app.get("/api/app/update-status")
    async def api_app_update_status(
        force: bool = Query(default=False),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        now = time.monotonic()
        cached = state.get("update_status")
        if (
            not force
            and isinstance(cached, dict)
            and (now - float(state.get("update_checked_at") or 0.0)) < 1800.0
        ):
            return cached
        async with update_lock:
            now = time.monotonic()
            cached = state.get("update_status")
            if (
                not force
                and isinstance(cached, dict)
                and (now - float(state.get("update_checked_at") or 0.0)) < 1800.0
            ):
                return cached
            status = await asyncio.to_thread(check_for_updates)
            payload = status.to_dict()
            state["update_status"] = payload
            state["update_checked_at"] = time.monotonic()
            return payload

    @app.post("/api/app/update")
    async def api_app_update(
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(x_api_key)
        async with update_lock:
            result = await asyncio.to_thread(apply_update)
            state["update_status"] = None
            state["update_checked_at"] = 0.0
            return result.to_dict()

    @app.post("/identify")
    async def identify(
        file: UploadFile | None = File(default=None),
        url: str | None = Form(default=None),
        top_k: int = Form(default=5),
        timestamp: str | None = Form(default=None),
        start_sec: str | None = Form(default=None),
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

        raw_ts = timestamp if timestamp is not None else start_sec
        try:
            parsed_start = parse_timestamp_sec(raw_ts)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
            raw_suffix = Path(file.filename or "clip.bin").suffix
            suffix = raw_suffix if re.match(r"^\.[a-zA-Z0-9]{1,8}$", raw_suffix) else ".bin"
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="yeatfp_up_", suffix=suffix, delete=False
                ) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    total_size = 0
                    while True:
                        chunk = await file.read(1024 * 1024)
                        if not chunk:
                            break
                        total_size += len(chunk)
                        if (
                            resolved_max_upload_bytes is not None
                            and total_size > resolved_max_upload_bytes
                        ):
                            raise HTTPException(
                                status_code=413,
                                detail=_too_large_detail(),
                            )
                        tmp_file.write(chunk)

                async with identify_sem:
                    if timeline:
                        res = await asyncio.to_thread(
                            fp.identify_timeline_file,
                            tmp_path,
                            start_sec=parsed_start,
                            speed_search=speed_search,
                            pitch_search=pitch_search,
                        )
                    else:
                        res = await asyncio.to_thread(
                            fp.identify_file,
                            tmp_path,
                            top_k=top_k,
                            max_seconds=MAX_QUERY_SECONDS,
                            start_sec=parsed_start,
                            speed_search=speed_search,
                            pitch_search=pitch_search,
                        )
                return _enrich_response(res.to_dict())
            except HTTPException:
                raise
            except (DownloadError, DecodeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as exc:
                logger.exception("Unexpected error in /identify (file upload)")
                raise HTTPException(
                    status_code=500, detail="Internal server error"
                ) from exc
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                await file.close()

        assert url is not None
        try:
            clean_url = normalize_input_url(url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid URL: {exc}") from exc
        try:
            async with identify_sem:
                if timeline:
                    res = await fp.identify_timeline_url(
                        clean_url,
                        start_sec=parsed_start,
                        speed_search=speed_search,
                        pitch_search=pitch_search,
                    )
                else:
                    res = await fp.identify_url(
                        clean_url,
                        top_k=top_k,
                        max_seconds=MAX_QUERY_SECONDS,
                        start_sec=parsed_start,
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
