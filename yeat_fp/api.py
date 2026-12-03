"""Clean Python library interface for bot developers and scripts."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import MAX_QUERY_SECONDS, SAMPLE_RATE, SPEED_SEARCH_GRID, get_db_path
from .db import FingerprintDB, MatchResult
from .downloader import (
    decode_audio_to_pcm,
    decode_bytes_to_pcm,
    download_url_to_pcm,
)
from .fingerprint import (
    fingerprint_pcm,
    pick_highest_energy_window,
    resample_for_speed,
)


@dataclass(slots=True)
class IdentifyResponse:
    """Result returned by YeatFingerprinter identification methods."""

    matched: bool
    best: MatchResult | None
    candidates: list[MatchResult]
    query_duration_sec: float
    query_landmarks: int
    elapsed_ms: float
    speed_factor: float = 1.0
    clip_offset_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize identification response to JSON-compatible dict."""
        return {
            "matched": self.matched,
            "best": self.best.to_dict() if self.best else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "query_duration_sec": round(self.query_duration_sec, 2),
            "query_landmarks": self.query_landmarks,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "speed_factor": round(self.speed_factor, 3),
            "clip_offset_sec": round(self.clip_offset_sec, 2),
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

    def _query_slice(
        self, pcm_slice: Any, top_k: int
    ) -> tuple[bool, list[MatchResult], int]:
        landmarks = fingerprint_pcm(pcm_slice)
        candidates = self.db.identify(landmarks, top_k=top_k)
        matched = bool(candidates and candidates[0].is_confident)
        return matched, candidates, len(landmarks)

    def _identify_pcm(
        self,
        pcm: Any,
        duration_sec: float,
        top_k: int,
        *,
        speed_search: bool = True,
    ) -> IdentifyResponse:
        t0 = time.perf_counter()

        best_matched = False
        best_candidates: list[MatchResult] = []
        best_landmarks = 0
        best_offset_sec = 0.0
        best_speed = 1.0

        def _consider(
            matched: bool,
            candidates: list[MatchResult],
            lm_count: int,
            offset_sec: float,
            speed: float = 1.0,
        ) -> None:
            nonlocal best_matched, best_candidates, best_landmarks, best_offset_sec, best_speed
            if not candidates:
                if not best_candidates:
                    best_landmarks = lm_count
                return
            if not best_candidates:
                best_matched = matched
                best_candidates = candidates
                best_landmarks = lm_count
                best_offset_sec = offset_sec
                best_speed = speed
                return
            cur_top = best_candidates[0]
            new_top = candidates[0]
            new_key = (matched, new_top.accuracy_pct, new_top.aligned_hits)
            cur_key = (best_matched, cur_top.accuracy_pct, cur_top.aligned_hits)
            if new_key > cur_key:
                best_matched = matched
                best_candidates = candidates
                best_landmarks = lm_count
                best_offset_sec = offset_sec
                best_speed = speed

        if duration_sec <= 16.0:
            matched, candidates, lm_count = self._query_slice(pcm, top_k)
            _consider(matched, candidates, lm_count, 0.0)
        else:
            # 1. Fast progressive 14s check for quick identification of clean/direct clips.
            fast_end = int(14.0 * SAMPLE_RATE)
            matched, candidates, lm_count = self._query_slice(pcm[:fast_end], top_k)
            _consider(matched, candidates, lm_count, 0.0)

            # 2. Sliding-window scan when clip has a talking/silent intro or weak start.
            if not (best_matched and best_candidates[0].accuracy_pct >= 80.0):
                win_samples = int(20.0 * SAMPLE_RATE)
                stride_samples = int(15.0 * SAMPLE_RATE)
                start = 0
                while start < len(pcm):
                    end = min(len(pcm), start + win_samples)
                    if end - start < int(4.0 * SAMPLE_RATE) and start > 0:
                        break
                    m, cands, lms = self._query_slice(pcm[start:end], top_k)
                    _consider(m, cands, lms, start / float(SAMPLE_RATE))
                    if best_matched and best_candidates[0].accuracy_pct >= 80.0:
                        break
                    if end >= len(pcm):
                        break
                    start += stride_samples

        # 3. Sped-up / slowed fallback search over the highest-energy 12s window.
        if not best_matched and speed_search and duration_sec >= 3.0:
            win_pcm, win_offset = pick_highest_energy_window(pcm, 12.0)
            for speed in SPEED_SEARCH_GRID:
                adj = resample_for_speed(win_pcm, speed)
                m, cands, lms = self._query_slice(adj, top_k)
                if m and cands:
                    _consider(m, cands, lms, win_offset, speed=speed)
                    # Fine-tune ±0.02 if match isn't already high confidence
                    if cands[0].accuracy_pct < 65.0:
                        for delta in (-0.02, 0.02):
                            fine_speed = round(speed + delta, 2)
                            adj_f = resample_for_speed(win_pcm, fine_speed)
                            mf, cands_f, lms_f = self._query_slice(adj_f, top_k)
                            if mf and cands_f:
                                _consider(mf, cands_f, lms_f, win_offset, speed=fine_speed)
                    break

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        best = best_candidates[0] if best_candidates else None
        return IdentifyResponse(
            matched=best_matched,
            best=best,
            candidates=best_candidates,
            query_duration_sec=duration_sec,
            query_landmarks=best_landmarks,
            elapsed_ms=elapsed_ms,
            speed_factor=best_speed,
            clip_offset_sec=best_offset_sec,
        )

    def identify_file(
        self,
        path: Path | str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
    ) -> IdentifyResponse:
        """Identify a local audio or video file."""
        pcm, dur = decode_audio_to_pcm(Path(path), max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k, speed_search=speed_search)

    def identify_bytes(
        self,
        data: bytes,
        *,
        suffix: str = ".mp3",
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
    ) -> IdentifyResponse:
        """Identify raw audio/video bytes (e.g., from a Discord attachment)."""
        pcm, dur = decode_bytes_to_pcm(data, suffix=suffix, max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k, speed_search=speed_search)

    async def identify_url(
        self,
        url: str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
    ) -> IdentifyResponse:
        """Download and identify an audio/video URL, pillows.su, imgur.gg, or social link."""
        pcm, dur = await download_url_to_pcm(url, max_seconds=max_seconds)
        return self._identify_pcm(pcm, dur, top_k, speed_search=speed_search)

    def stats(self) -> dict[str, Any]:
        """Return fingerprint database statistics."""
        return self.db.stats()
