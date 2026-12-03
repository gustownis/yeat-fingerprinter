"""Clean Python library interface for bot developers and scripts."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import MAX_QUERY_SECONDS, get_db_path
from .db import FingerprintDB, MatchResult
from .downloader import (
    decode_audio_to_pcm,
    decode_bytes_to_pcm,
    download_url_to_pcm,
)
from .fingerprint import fingerprint_pcm


@dataclass(slots=True)
class IdentifyResponse:
    """Result returned by YeatFingerprinter identification methods."""

    matched: bool
    best: MatchResult | None
    candidates: list[MatchResult]
    query_duration_sec: float
    query_landmarks: int
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize identification response to JSON-compatible dict."""
        return {
            "matched": self.matched,
            "best": self.best.to_dict() if self.best else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "query_duration_sec": round(self.query_duration_sec, 2),
            "query_landmarks": self.query_landmarks,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


class YeatFingerprinter:
    """High-level acoustic fingerprinter ready for CLI scripts or Discord bots."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = get_db_path(db_path)
        self.db = FingerprintDB(self.db_path)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> YeatFingerprinter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _identify_pcm(
        self, pcm: Any, duration_sec: float, top_k: int
    ) -> IdentifyResponse:
        t0 = time.perf_counter()
        landmarks = fingerprint_pcm(pcm)
        candidates = self.db.identify(landmarks, top_k=top_k)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        best = candidates[0] if candidates else None
        matched = bool(best and best.is_confident)
        return IdentifyResponse(
            matched=matched,
            best=best,
            candidates=candidates,
            query_duration_sec=duration_sec,
            query_landmarks=len(landmarks),
            elapsed_ms=elapsed_ms,
        )

    def identify_file(
        self,
        path: Path | str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
    ) -> IdentifyResponse:
        """Identify a local audio or video file."""
        pcm, dur = decode_audio_to_pcm(Path(path), max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k)

    def identify_bytes(
        self,
        data: bytes,
        *,
        suffix: str = ".mp3",
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
    ) -> IdentifyResponse:
        """Identify raw audio/video bytes (e.g., from a Discord attachment)."""
        pcm, dur = decode_bytes_to_pcm(data, suffix=suffix, max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k)

    async def identify_url(
        self,
        url: str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
    ) -> IdentifyResponse:
        """Download and identify an audio/video URL, pillows.su link, or imgur.gg link."""
        pcm, dur = await download_url_to_pcm(url, max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k)

    def stats(self) -> dict[str, Any]:
        """Return fingerprint database statistics."""
        return self.db.stats()
