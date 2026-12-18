"""Lightweight FastAPI HTTP API for non-Python bots (discord.js, Go, etc.)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile

from .api import YeatFingerprinter
from .config import MAX_DOWNLOAD_BYTES, MAX_QUERY_SECONDS, get_db_path, load_env
from .downloader import DecodeError, DownloadError

logger = logging.getLogger(__name__)


def create_app(
    db_path: Path | str | None = None,
    api_key: str | None = None,
    max_concurrent_identifies: int = 4,
) -> FastAPI:
    """Build a FastAPI app exposing /health, /stats, and /identify."""
    load_env()
    resolved_db = get_db_path(db_path)
    expected_key = (
        api_key if api_key is not None else os.environ.get("YEAT_FP_API_KEY", "").strip()
    )
    state: dict[str, YeatFingerprinter] = {}
    fp_lock = threading.Lock()
    identify_sem = asyncio.Semaphore(max(1, max_concurrent_identifies))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        state["fp"] = YeatFingerprinter(resolved_db)
        try:
            yield
        finally:
            fp = state.pop("fp", None)
            if fp is not None:
                fp.close()

    app = FastAPI(
        title="Yeat Fingerprinter API",
        version="0.1.0",
        lifespan=lifespan,
    )

    def _check_auth(x_api_key: str | None) -> None:
        if expected_key and not hmac.compare_digest(x_api_key or "", expected_key):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    def _get_fp() -> YeatFingerprinter:
        with fp_lock:
            fp = state.get("fp")
            if fp is None:
                fp = YeatFingerprinter(resolved_db)
                state["fp"] = fp
            return fp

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
        }

    @app.get("/stats")
    def stats(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
        _check_auth(x_api_key)
        return _get_fp().stats()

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
        if file is None and not (url and url.strip()):
            raise HTTPException(
                status_code=400, detail="Provide either 'file' upload or 'url' form field."
            )

        fp = _get_fp()
        top_k = max(1, min(20, top_k))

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
                return res.to_dict()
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
            return res.to_dict()
        except (DownloadError, DecodeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Unexpected error in /identify (url)")
            raise HTTPException(
                status_code=500, detail="Internal server error"
            ) from exc

    return app
