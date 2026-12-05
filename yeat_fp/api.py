"""Clean Python library interface for bot developers, HTTP servers, and scripts."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .config import (
    HOP_LENGTH,
    MAX_QUERY_SECONDS,
    PITCH_SEARCH_SEMITONES,
    SAMPLE_RATE,
    SPEED_SEARCH_GRID,
    get_db_path,
)
from .db import FingerprintDB, MatchResult
from .downloader import (
    decode_audio_to_pcm,
    decode_bytes_to_pcm,
    download_url_to_pcm,
)
from .fingerprint import (
    extract_peaks,
    fingerprint_pcm,
    fingerprint_pcm_half_hop,
    fingerprint_pcm_phase,
    generate_landmarks,
    generate_landmarks_pitch_shifted,
    generate_landmarks_speed_scaled,
    pick_highest_energy_window,
    pick_top_energy_windows,
    preemphasize_pcm,
    resample_for_speed,
)

_TIMELINE_COARSE_SPEEDS = (1.15, 0.85, 1.10, 0.90, 1.20, 1.05, 0.95, 1.12)
# Van der Corput ordering over HOP_LENGTH=512: tries half-hop, quarter-hops, then eighth-hops.
_SHORT_CLIP_PHASES = (
    HOP_LENGTH // 2,
    HOP_LENGTH // 4,
    (3 * HOP_LENGTH) // 4,
    0,
    HOP_LENGTH // 8,
    (3 * HOP_LENGTH) // 8,
    (5 * HOP_LENGTH) // 8,
    (7 * HOP_LENGTH) // 8,
)
_QUARTER_HOP_PHASES = (
    HOP_LENGTH // 2,
    HOP_LENGTH // 4,
    (3 * HOP_LENGTH) // 4,
    0,
)


def _slice_landmarks(
    landmarks: list[tuple[int, int]], start_frame: int, end_frame: int
) -> list[tuple[int, int]]:
    """Slice precomputed (hash, frame) landmarks and rebase frames to start_frame=0."""
    return [
        (h, t - start_frame)
        for h, t in landmarks
        if start_frame <= t < end_frame
    ]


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
    pitch_semitones: float = 0.0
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
            "pitch_semitones": round(self.pitch_semitones, 2),
            "clip_offset_sec": round(self.clip_offset_sec, 2),
        }


@dataclass(slots=True)
class TimelineSegment:
    """Identified song segment inside a multi-song live stream or compilation."""

    start_sec: float
    end_sec: float
    match: MatchResult
    speed_factor: float = 1.0
    pitch_semitones: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_sec": round(self.start_sec, 1),
            "end_sec": round(self.end_sec, 1),
            "match": self.match.to_dict(),
            "speed_factor": round(self.speed_factor, 3),
            "pitch_semitones": round(self.pitch_semitones, 2),
        }


@dataclass(slots=True)
class TimelineResponse:
    """All matched song segments across a long audio/video recording."""

    duration_sec: float
    segments: list[TimelineSegment]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration_sec": round(self.duration_sec, 2),
            "segments": [s.to_dict() for s in self.segments],
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


class YeatFingerprinter:
    """High-level acoustic fingerprinter ready for CLI scripts, HTTP APIs, or Discord bots."""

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
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        t0 = time.perf_counter()

        best_matched = False
        best_candidates: list[MatchResult] = []
        best_landmarks = 0
        best_offset_sec = 0.0
        best_speed = 1.0
        best_pitch = 0.0

        def _consider(
            matched: bool,
            candidates: list[MatchResult],
            lm_count: int,
            offset_sec: float,
            speed: float = 1.0,
            pitch: float = 0.0,
        ) -> None:
            nonlocal best_matched, best_candidates, best_landmarks, best_offset_sec, best_speed, best_pitch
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
                best_pitch = pitch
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
                best_pitch = pitch

        if duration_sec <= 20.0:
            matched, candidates, lm_count = self._query_slice(pcm, top_k)
            _consider(matched, candidates, lm_count, 0.0)
        else:
            # 1. Extract peaks & landmarks ONCE, then scan non-redundant time windows.
            all_peaks = extract_peaks(pcm)
            all_landmarks = generate_landmarks(all_peaks)
            frames_per_sec = float(SAMPLE_RATE) / float(HOP_LENGTH)

            windows: list[tuple[float, float]] = [(0.0, min(duration_sec, 16.0))]
            w_start = 15.0
            while w_start < duration_sec:
                w_end = min(duration_sec, w_start + 20.0)
                if w_end - w_start < 4.0:
                    break
                windows.append((w_start, w_end))
                if w_end >= duration_sec:
                    break
                w_start += 15.0

            def _strong_enough() -> bool:
                if not (best_matched and best_candidates):
                    return False
                top1 = best_candidates[0]
                top2_hits = best_candidates[1].aligned_hits if len(best_candidates) > 1 else 0
                return top1.accuracy_pct >= 75.0 or (
                    top1.aligned_hits >= 35
                    and top1.aligned_hits / max(1, top2_hits) >= 4.5
                )

            window_hits: list[tuple[float, float, MatchResult]] = []
            # Check initial [0..16s] window first for immediate exit on normal clips.
            ws0, we0 = windows[0]
            lms0 = _slice_landmarks(
                all_landmarks,
                int(round(ws0 * frames_per_sec)),
                int(round(we0 * frames_per_sec)),
            )
            if lms0:
                cands0 = self.db.identify(lms0, top_k=top_k)
                m0 = bool(cands0 and cands0[0].is_confident)
                _consider(m0, cands0, len(lms0), ws0)
                if cands0:
                    window_hits.append((ws0, we0, cands0[0]))

            if not _strong_enough() and len(windows) > 1:
                rest_slices = [
                    (
                        ws,
                        we,
                        _slice_landmarks(
                            all_landmarks,
                            int(round(ws * frames_per_sec)),
                            int(round(we * frames_per_sec)),
                        ),
                    )
                    for ws, we in windows[1:]
                ]
                non_empty = [item for item in rest_slices if item[2]]
                if len(non_empty) >= 2 and self.db._get_fast_index() is not None:
                    with ThreadPoolExecutor(max_workers=min(4, len(non_empty))) as ex:
                        batch_cands = list(
                            ex.map(lambda it: self.db.identify(it[2], top_k=top_k), non_empty)
                        )
                    for (ws, we, win_lms), cands in zip(non_empty, batch_cands):
                        m = bool(cands and cands[0].is_confident)
                        _consider(m, cands, len(win_lms), ws)
                        if cands:
                            window_hits.append((ws, we, cands[0]))
                else:
                    for ws, we, win_lms in non_empty:
                        cands = self.db.identify(win_lms, top_k=top_k)
                        m = bool(cands and cands[0].is_confident)
                        _consider(m, cands, len(win_lms), ws)
                        if cands:
                            window_hits.append((ws, we, cands[0]))
                        if _strong_enough():
                            break

            # 2. Multi-window offset consensus fusion using signed unclamped offsets.
            if (
                len(window_hits) >= 2
                and best_candidates
                and best_candidates[0].accuracy_pct < 75.0
            ):
                anchor_cand = best_candidates[0]
                anchor_key = anchor_cand.group_key or anchor_cand.source_key
                anchor_global_off = anchor_cand.raw_offset_sec - best_offset_sec
                agreeing = [
                    (ws, we)
                    for ws, we, cand in window_hits
                    if (cand.group_key or cand.source_key) == anchor_key
                    and abs((cand.raw_offset_sec - ws) - anchor_global_off) <= 0.6
                ]
                if len(agreeing) >= 2:
                    span_start = min(ws for ws, _ in agreeing)
                    span_end = max(we for _, we in agreeing)
                    f0 = int(round(span_start * frames_per_sec))
                    f1 = int(round(span_end * frames_per_sec))
                    span_lms = _slice_landmarks(all_landmarks, f0, f1)
                    if span_lms:
                        span_cands = self.db.identify(span_lms, top_k=top_k)
                        span_matched = bool(span_cands and span_cands[0].is_confident)
                        _consider(span_matched, span_cands, len(span_lms), span_start)

        # 3. Query-only sub-hop multi-phase + dense peak / pre-emphasis recovery.
        fallback_windows: list[tuple[Any, float]] = []
        if not best_matched and duration_sec >= 0.5:
            max_fb_win = 2 if duration_sec >= 28.0 else 1
            fallback_windows = pick_top_energy_windows(pcm, 14.0, max_windows=max_fb_win)
            is_short = duration_sec <= 8.0
            for win_pcm, win_offset in fallback_windows:
                if is_short:
                    raw_union: list[tuple[int, int]] = []
                    quarter_set = set(_QUARTER_HOP_PHASES)
                    for ph in _SHORT_CLIP_PHASES:
                        ph_lms = fingerprint_pcm_phase(
                            win_pcm,
                            ph,
                            peak_percentile=55.0,
                            neighborhood=(7, 9),
                            fan_out=8,
                        )
                        if not ph_lms:
                            continue
                        if ph in quarter_set:
                            raw_union.extend(ph_lms)
                        ph_cands = self.db.identify(ph_lms, top_k=top_k)
                        ph_matched = bool(ph_cands and ph_cands[0].is_confident)
                        _consider(ph_matched, ph_cands, len(ph_lms), win_offset)
                        if best_matched:
                            break
                    if best_matched:
                        break

                    pe_pcm = preemphasize_pcm(win_pcm)
                    pe_union: list[tuple[int, int]] = []
                    for ph in _QUARTER_HOP_PHASES:
                        pe_lms = fingerprint_pcm_phase(
                            pe_pcm,
                            ph,
                            peak_percentile=55.0,
                            neighborhood=(7, 9),
                            fan_out=8,
                        )
                        if not pe_lms:
                            continue
                        pe_union.extend(pe_lms)
                        pe_cands = self.db.identify(pe_lms, top_k=top_k)
                        pe_matched = bool(pe_cands and pe_cands[0].is_confident)
                        _consider(pe_matched, pe_cands, len(pe_lms), win_offset)
                        if best_matched:
                            break
                    if best_matched:
                        break

                    # Pool coherent weak hits across quarter-hop phases (strict confirmation).
                    for union_lms in (raw_union, pe_union):
                        if not union_lms:
                            continue
                        u_cands = self.db.identify(union_lms, top_k=top_k)
                        if not u_cands:
                            continue
                        u_top = u_cands[0]
                        u_t2 = u_cands[1].aligned_hits if len(u_cands) > 1 else 0
                        u_ratio = u_top.aligned_hits / max(1, u_t2)
                        u_strict_ok = u_top.is_confident and (
                            u_top.accuracy_pct >= 35.0
                            or (u_top.aligned_hits >= 16 and u_ratio >= 2.2)
                        )
                        _consider(u_strict_ok, u_cands, len(union_lms), win_offset)
                        if best_matched:
                            break
                    if best_matched:
                        break
                else:
                    for ph in (HOP_LENGTH // 2, HOP_LENGTH // 4, (3 * HOP_LENGTH) // 4):
                        hh_lms = (
                            fingerprint_pcm_half_hop(win_pcm)
                            if ph == HOP_LENGTH // 2
                            else fingerprint_pcm_phase(
                                win_pcm,
                                ph,
                                peak_percentile=60.0,
                                neighborhood=(9, 11),
                                fan_out=7,
                            )
                        )
                        if hh_lms:
                            hh_cands = self.db.identify(hh_lms, top_k=top_k)
                            hh_matched = bool(hh_cands and hh_cands[0].is_confident)
                            _consider(hh_matched, hh_cands, len(hh_lms), win_offset)
                        if best_matched:
                            break
                    if best_matched:
                        break
                    pe_peaks = extract_peaks(preemphasize_pcm(win_pcm), peak_percentile=60.0)
                    pe_lms = generate_landmarks(pe_peaks, fan_out=7)
                    if pe_lms:
                        pe_cands = self.db.identify(pe_lms, top_k=top_k)
                        pe_matched = bool(pe_cands and pe_cands[0].is_confident)
                        _consider(pe_matched, pe_cands, len(pe_lms), win_offset)
                    if best_matched:
                        break

        # 4. Sped-up / slowed fallback search over up to 2 non-overlapping candidate windows.
        speed_windows: list[tuple[Any, float]] = []
        if not best_matched and (speed_search or pitch_search) and duration_sec >= 1.5:
            max_sp_win = 2 if duration_sec >= 28.0 else 1
            speed_windows = pick_top_energy_windows(pcm, 12.0, max_windows=max_sp_win)

        short_mod_guard = duration_sec < 4.0

        def _query_speed_slice(adj_pcm: Any) -> tuple[bool, list[MatchResult], int]:
            if short_mod_guard:
                best_m = False
                best_c: list[MatchResult] = []
                best_n = 0
                for ph in (0, HOP_LENGTH // 2):
                    sub = adj_pcm[ph:] if (ph > 0 and len(adj_pcm) > ph + 1024) else adj_pcm
                    lms = fingerprint_pcm(sub)
                    cands = self.db.identify(lms, top_k=top_k)
                    if not cands:
                        continue
                    t1 = cands[0]
                    t2 = cands[1].aligned_hits if len(cands) > 1 else 0
                    strict_ok = t1.is_confident and (
                        t1.accuracy_pct >= 35.0
                        or (t1.aligned_hits >= 14 and t1.aligned_hits / max(1, t2) >= 2.2)
                    )
                    if not best_c or (strict_ok, t1.accuracy_pct, t1.aligned_hits) > (
                        best_m,
                        best_c[0].accuracy_pct,
                        best_c[0].aligned_hits,
                    ):
                        best_m, best_c, best_n = strict_ok, cands, len(lms)
                    if best_m:
                        break
                return best_m, best_c, best_n
            return self._query_slice(adj_pcm, top_k)

        if not best_matched and speed_search and speed_windows:
            for win_pcm, win_offset in speed_windows:
                for speed in SPEED_SEARCH_GRID:
                    adj = resample_for_speed(win_pcm, speed)
                    m, cands, lms = _query_speed_slice(adj)
                    if m and cands:
                        _consider(m, cands, lms, win_offset, speed=speed)
                        if cands[0].accuracy_pct < 65.0:
                            for delta in (-0.02, 0.02):
                                fine_speed = round(speed + delta, 2)
                                adj_f = resample_for_speed(win_pcm, fine_speed)
                                mf, cands_f, lms_f = _query_speed_slice(adj_f)
                                if mf and cands_f:
                                    _consider(
                                        mf, cands_f, lms_f, win_offset, speed=fine_speed
                                    )
                        break
                if best_matched:
                    break

        # 5. Pitch-only shift fallback (copyright-evasion uploads without tempo change).
        if not best_matched and pitch_search and speed_windows:
            for win_pcm, win_offset in speed_windows:
                win_peaks = (
                    extract_peaks(win_pcm, peak_percentile=60.0, neighborhood=(7, 9))
                    if short_mod_guard
                    else extract_peaks(win_pcm)
                )
                for st in PITCH_SEARCH_SEMITONES:
                    lm = generate_landmarks_pitch_shifted(win_peaks, st)
                    if not lm:
                        continue
                    cands = self.db.identify(lm, top_k=top_k)
                    if cands and cands[0].is_confident:
                        if short_mod_guard:
                            t1 = cands[0]
                            t2 = cands[1].aligned_hits if len(cands) > 1 else 0
                            if not (
                                t1.accuracy_pct >= 35.0
                                or (t1.aligned_hits >= 14 and t1.aligned_hits / max(1, t2) >= 2.2)
                            ):
                                continue
                        _consider(True, cands, len(lm), win_offset, pitch=st)
                        break
                if best_matched:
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
            pitch_semitones=best_pitch,
            clip_offset_sec=best_offset_sec,
        )

    def identify_timeline_pcm(
        self,
        pcm: Any,
        duration_sec: float,
        *,
        window_sec: float = 18.0,
        step_sec: float = 10.0,
        merge_gap_sec: float = 25.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        """Scan a long recording once via single-pass STFT + peak-space speed gating."""
        t0 = time.perf_counter()
        win_samples = int(round(window_sec * SAMPLE_RATE))
        step_samples = max(SAMPLE_RATE, int(round(step_sec * SAMPLE_RATE)))
        frames_per_sec = float(SAMPLE_RATE) / float(HOP_LENGTH)

        all_peaks = extract_peaks(pcm)
        all_landmarks = generate_landmarks(all_peaks)

        windows: list[tuple[int, int, float, float, int, int]] = []
        start = 0
        while start < len(pcm):
            end = min(len(pcm), start + win_samples)
            seg_dur = (end - start) / float(SAMPLE_RATE)
            if seg_dur < 3.0 and start > 0:
                break
            start_s = start / float(SAMPLE_RATE)
            end_s = end / float(SAMPLE_RATE)
            f0 = int(round(start_s * frames_per_sec))
            f1 = int(round(end_s * frames_per_sec))
            windows.append((start, end, start_s, end_s, f0, f1))
            if end >= len(pcm):
                break
            start += step_samples

        # Pass 1: single-pass 1.0x matching across all windows (parallel on fast mmap index).
        win_results: list[tuple[float, float, MatchResult | None, float, float]] = [
            (start_s, end_s, None, 1.0, 0.0) for _, _, start_s, end_s, _, _ in windows
        ]
        active_tasks: list[tuple[int, list[tuple[int, int]]]] = []
        for idx, (s_samp, e_samp, start_s, end_s, f0, f1) in enumerate(windows):
            seg = pcm[s_samp:e_samp]
            rms = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
            if rms < 0.008:
                continue
            win_lms = _slice_landmarks(all_landmarks, f0, f1)
            if len(win_lms) < 40 and rms >= 0.015:
                win_lms = fingerprint_pcm(seg)
            if win_lms:
                active_tasks.append((idx, win_lms))

        if len(active_tasks) >= 4 and self.db._get_fast_index() is not None:
            with ThreadPoolExecutor(max_workers=min(4, len(active_tasks))) as ex:
                batch_cands = list(
                    ex.map(lambda it: self.db.identify(it[1], top_k=2), active_tasks)
                )
            for (idx, _), cands in zip(active_tasks, batch_cands):
                if cands and cands[0].is_confident:
                    start_s, end_s = windows[idx][2], windows[idx][3]
                    win_results[idx] = (start_s, end_s, cands[0], 1.0, 0.0)
        else:
            for idx, win_lms in active_tasks:
                cands = self.db.identify(win_lms, top_k=2)
                if cands and cands[0].is_confident:
                    start_s, end_s = windows[idx][2], windows[idx][3]
                    win_results[idx] = (start_s, end_s, cands[0], 1.0, 0.0)

        # Pass 2: tonality-gated peak-space coarse fallback only on unmatched music windows.
        if speed_search or pitch_search:
            has_peaks = len(all_peaks) > 0
            peak_times = all_peaks[:, 0] if has_peaks else np.empty((0,), dtype=np.int32)
            pass2_jobs: list[tuple[int, float, float, Any, Any]] = []
            for idx, (s_samp, e_samp, start_s, end_s, f0, f1) in enumerate(windows):
                if win_results[idx][2] is not None:
                    continue
                # Only skip if BOTH neighbors matched the exact same 1.0x song (internal pause).
                if idx > 0 and idx + 1 < len(win_results):
                    prev_m = win_results[idx - 1][2]
                    next_m = win_results[idx + 1][2]
                    if prev_m is not None and next_m is not None:
                        if (prev_m.group_key or prev_m.source_key) == (
                            next_m.group_key or next_m.source_key
                        ):
                            continue

                seg = pcm[s_samp:e_samp]
                rms = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
                if rms < 0.02:
                    continue

                if has_peaks:
                    pmask = (peak_times >= f0) & (peak_times < f1)
                    win_peaks = all_peaks[pmask].copy()
                    if len(win_peaks):
                        win_peaks[:, 0] -= f0
                else:
                    win_peaks = np.empty((0, 2), dtype=np.int32)
                if len(win_peaks) < 60:
                    win_peaks = extract_peaks(seg)
                if len(win_peaks) < 55:
                    continue
                pass2_jobs.append((idx, start_s, end_s, seg, win_peaks))

            def _scan_pass2_job(
                job: tuple[int, float, float, Any, Any],
            ) -> tuple[int, float, float, MatchResult | None, float, float]:
                idx, start_s, end_s, seg, win_peaks = job
                best_cand: MatchResult | None = None
                best_spd = 1.0
                best_pit = 0.0

                if speed_search:
                    best_ps: tuple[int, int, float, MatchResult] | None = None
                    for spd in _TIMELINE_COARSE_SPEEDS:
                        ps_lms = generate_landmarks_speed_scaled(win_peaks, spd)
                        if not ps_lms:
                            continue
                        ps_cands = self.db.identify(ps_lms, top_k=2)
                        if ps_cands:
                            score = (1 if ps_cands[0].is_confident else 0, ps_cands[0].aligned_hits)
                            if best_ps is None or score > (best_ps[0], best_ps[1]):
                                best_ps = (score[0], score[1], spd, ps_cands[0])
                    if best_ps is not None and (best_ps[0] == 1 or best_ps[1] >= 14):
                        cand_spd = best_ps[2]
                        adj = resample_for_speed(seg, cand_spd)
                        m, pcm_cands, _ = self._query_slice(adj, 2)
                        if m and pcm_cands:
                            best_cand = pcm_cands[0]
                            best_spd = cand_spd
                            if best_cand.accuracy_pct < 65.0:
                                for delta in (-0.02, 0.02):
                                    fine_spd = round(cand_spd + delta, 2)
                                    adj_f = resample_for_speed(seg, fine_spd)
                                    mf, fcands, _ = self._query_slice(adj_f, 2)
                                    if mf and fcands and (
                                        fcands[0].accuracy_pct,
                                        fcands[0].aligned_hits,
                                    ) > (best_cand.accuracy_pct, best_cand.aligned_hits):
                                        best_cand = fcands[0]
                                        best_spd = fine_spd

                if best_cand is None and pitch_search:
                    for st in PITCH_SEARCH_SEMITONES:
                        p_lms = generate_landmarks_pitch_shifted(win_peaks, st)
                        if not p_lms:
                            continue
                        p_cands = self.db.identify(p_lms, top_k=2)
                        if p_cands and p_cands[0].is_confident:
                            best_cand = p_cands[0]
                            best_pit = st
                            break

                return idx, start_s, end_s, best_cand, best_spd, best_pit

            if len(pass2_jobs) >= 2 and self.db._get_fast_index() is not None:
                with ThreadPoolExecutor(max_workers=min(4, len(pass2_jobs))) as ex:
                    p2_out = list(ex.map(_scan_pass2_job, pass2_jobs))
            else:
                p2_out = [_scan_pass2_job(job) for job in pass2_jobs]

            for idx, start_s, end_s, best_cand, best_spd, best_pit in p2_out:
                if best_cand is not None:
                    win_results[idx] = (start_s, end_s, best_cand, best_spd, best_pit)

        segments: list[TimelineSegment] = []
        for start_s, end_s, cand, spd, pit in win_results:
            if cand is None:
                continue
            gkey = cand.group_key or cand.source_key
            if segments and (
                (segments[-1].match.group_key or segments[-1].match.source_key) == gkey
                and start_s <= segments[-1].end_sec + merge_gap_sec
            ):
                prev = segments[-1]
                prev.end_sec = max(prev.end_sec, end_s)
                if (cand.accuracy_pct, cand.aligned_hits) > (
                    prev.match.accuracy_pct,
                    prev.match.aligned_hits,
                ):
                    prev.match = cand
                    prev.speed_factor = spd
                    prev.pitch_semitones = pit
            else:
                segments.append(
                    TimelineSegment(
                        start_sec=start_s,
                        end_sec=end_s,
                        match=cand,
                        speed_factor=spd,
                        pitch_semitones=pit,
                    )
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return TimelineResponse(
            duration_sec=duration_sec, segments=segments, elapsed_ms=elapsed_ms
        )

    def identify_file(
        self,
        path: Path | str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Identify a local audio or video file."""
        pcm, dur = decode_audio_to_pcm(Path(path), max_seconds=max_seconds)
        return self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )

    def identify_pcm(
        self,
        pcm: Any,
        duration_sec: float | None = None,
        *,
        top_k: int = 5,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Identify raw mono 11,025 Hz float32 PCM samples."""
        dur = (
            float(duration_sec)
            if duration_sec is not None
            else float(len(pcm)) / float(SAMPLE_RATE)
        )
        return self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )

    def identify_bytes(
        self,
        data: bytes,
        *,
        suffix: str = ".mp3",
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Identify raw audio/video bytes (e.g., from a Discord attachment)."""
        pcm, dur = decode_bytes_to_pcm(data, suffix=suffix, max_seconds=max_seconds)
        return self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )

    async def identify_url(
        self,
        url: str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Download and identify an audio/video URL, pillows.su, imgur.gg, or social link."""
        pcm, dur = await download_url_to_pcm(url, max_seconds=max_seconds)
        return self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )

    def identify_timeline_file(
        self,
        path: Path | str,
        *,
        max_seconds: float | None = 600.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        pcm, dur = decode_audio_to_pcm(Path(path), max_seconds=max_seconds)
        return self.identify_timeline_pcm(
            pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )

    def identify_timeline_bytes(
        self,
        data: bytes,
        *,
        suffix: str = ".mp3",
        max_seconds: float | None = 600.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        pcm, dur = decode_bytes_to_pcm(data, suffix=suffix, max_seconds=max_seconds)
        return self.identify_timeline_pcm(
            pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )

    async def identify_timeline_url(
        self,
        url: str,
        *,
        max_seconds: float | None = 600.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        pcm, dur = await download_url_to_pcm(url, max_seconds=max_seconds)
        return self.identify_timeline_pcm(
            pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )

    def stats(self) -> dict[str, Any]:
        """Return fingerprint database statistics."""
        return self.db.stats()
