"""Clean Python library interface for bot developers, HTTP servers, and scripts."""

from __future__ import annotations

import asyncio
import bisect
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from .config import (
    FAN_OUT,
    FFMPEG_INDEX_TIMEOUT_SEC,
    HOP_LENGTH,
    MAX_QUERY_SECONDS,
    PITCH_SEARCH_SEMITONES,
    PRESCREEN_MAX_POSTING,
    SAMPLE_RATE,
    SPEED_SEARCH_GRID,
    SPEED_SEARCH_WAVE1,
    SPEED_SEARCH_WAVE2,
    get_db_path,
)
from .db import FingerprintDB, MatchResult
from .downloader import (
    SourceInfo,
    decode_audio_to_pcm,
    decode_bytes_to_pcm,
    download_url_to_pcm,
)
from .fingerprint import (
    extract_peaks,
    extract_peaks_multiphase,
    fingerprint_pcm,
    generate_landmarks,
    generate_landmarks_pitch_shifted,
    generate_landmarks_speed_scaled,
    normalize_quiet_pcm,
    pick_highest_energy_window,
    pick_top_energy_windows,
    preemphasize_pcm,
    resample_for_speed,
)
from .text_utils import shares_song_identity_text

_TIMELINE_COARSE_SPEEDS = (
    1.15,
    0.85,
    1.10,
    0.90,
    1.20,
    0.80,
    1.25,
    0.75,
    1.05,
    0.95,
    1.30,
)
_ULTRA_SHORT_SPEED_FALLBACK = (
    1.10,
    1.15,
    1.20,
    0.90,
    0.85,
    1.05,
    0.95,
    1.25,
    0.80,
    0.75,
    1.30,
)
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
    landmarks: list[tuple[int, int]],
    start_frame: int,
    end_frame: int,
    lm_times: list[int] | None = None,
) -> list[tuple[int, int]]:
    """Slice precomputed (hash, frame) landmarks and rebase frames to start_frame=0."""
    if lm_times is not None:
        i0 = bisect.bisect_left(lm_times, start_frame)
        i1 = bisect.bisect_left(lm_times, end_frame, i0)
        return [(h, t - start_frame) for h, t in landmarks[i0:i1]]
    return [
        (h, t - start_frame)
        for h, t in landmarks
        if start_frame <= t < end_frame
    ]


def _with_song_offset(match: MatchResult, offset_sec: float) -> MatchResult:
    """Copy match with its song position moved to offset_sec."""
    return replace(match, raw_offset_sec=offset_sec, match_time_sec=max(0.0, offset_sec))


def _top2_other_song_hits(candidates: list[MatchResult]) -> int:
    """Return aligned_hits of the best candidate representing a different song."""
    if len(candidates) < 2:
        return 0
    top1 = candidates[0]
    g1 = top1.group_key or top1.source_key
    for cand in candidates[1:]:
        if (cand.group_key or cand.source_key) == g1:
            continue
        if shares_song_identity_text(
            top1.name, top1.full_name_cell, cand.name, cand.full_name_cell
        ):
            continue
        return cand.aligned_hits
    return 0


def _screen_gate(q: int, *, min_hits: int = 8, nf_mult: float = 1.6) -> int:
    nf = max(4.0, 0.0022 * max(1, q))
    return max(min_hits, int(nf * nf_mult))


def _clears_screen(
    h1: int, h2: int, q: int, *, min_hits: int = 8, nf_mult: float = 1.6
) -> bool:
    gate = _screen_gate(q, min_hits=min_hits, nf_mult=nf_mult)
    return h1 >= gate and (h1 / max(1, h2) >= 1.35 or h1 >= gate + 8)


def _consolidate_sibling_timeline_windows(
    win_results: list[tuple[float, float, MatchResult | None, float, float]],
    win_cands: list[list[MatchResult]],
    merge_gap_sec: float,
) -> list[tuple[float, float, MatchResult | None, float, float]]:
    """Collapse ping-ponging sibling versions (e.g. Released vs OG) inside a contiguous run."""
    out = list(win_results)
    matched_idxs = [i for i, w in enumerate(out) if w[2] is not None]
    if len(matched_idxs) < 2:
        return out

    def _gk(m: MatchResult) -> str:
        return m.group_key or m.source_key

    def _is_sibling(a: MatchResult, b: MatchResult) -> bool:
        if _gk(a) == _gk(b):
            return True
        return shares_song_identity_text(
            a.name, a.full_name_cell, b.name, b.full_name_cell
        )

    runs: list[list[int]] = [[matched_idxs[0]]]
    for idx in matched_idxs[1:]:
        prev_idx = runs[-1][-1]
        ps, pe, pm, pspd, ppit = out[prev_idx]
        cs, ce, cm, cspd, cpit = out[idx]
        assert pm is not None and cm is not None
        if (
            cs <= pe + merge_gap_sec
            and abs(cspd - pspd) <= 0.03
            and abs(cpit - ppit) <= 0.25
            and _is_sibling(pm, cm)
        ):
            runs[-1].append(idx)
        else:
            runs.append([idx])

    for run in runs:
        run_gks = [_gk(out[i][2]) for i in run if out[i][2] is not None]
        uniq_gks = set(run_gks)
        if len(uniq_gks) <= 1:
            continue

        transitions = sum(1 for a, b in zip(run_gks, run_gks[1:]) if a != b)
        close_overlap_windows = 0
        for i in run:
            cands = win_cands[i] if i < len(win_cands) else []
            by_g: dict[str, MatchResult] = {}
            for c in cands:
                cgk = _gk(c)
                if cgk in uniq_gks and (
                    cgk not in by_g or c.aligned_hits > by_g[cgk].aligned_hits
                ):
                    by_g[cgk] = c
            if len(by_g) >= 2:
                top_hits = max(c.aligned_hits for c in by_g.values())
                second_hits = sorted(
                    (c.aligned_hits for c in by_g.values()), reverse=True
                )[1]
                if second_hits >= max(15, int(0.55 * top_hits)):
                    close_overlap_windows += 1

        if transitions < 2 and close_overlap_windows < max(1, len(run) // 2):
            continue

        stats: dict[str, dict[str, Any]] = {}
        for i in run:
            top_m = out[i][2]
            assert top_m is not None
            top_gk = _gk(top_m)
            cands = win_cands[i] if (i < len(win_cands) and win_cands[i]) else [top_m]
            best_in_win: dict[str, MatchResult] = {}
            for c in cands:
                cgk = _gk(c)
                if cgk not in uniq_gks:
                    continue
                if cgk not in best_in_win or c.aligned_hits > best_in_win[cgk].aligned_hits:
                    best_in_win[cgk] = c
            if top_gk not in best_in_win:
                best_in_win[top_gk] = top_m

            for cgk, c in best_in_win.items():
                st = stats.get(cgk)
                if st is None:
                    st = {
                        "gk": cgk,
                        "wins": 0,
                        "conf_windows": 0,
                        "total_hits": 0,
                        "best_cand": c,
                        "best_ws": out[i][0],
                        "is_released": 1 if (c.sheet_tab or "").strip() == "Released" else 0,
                    }
                    stats[cgk] = st
                if cgk == top_gk:
                    st["wins"] += 1
                if c.is_confident:
                    st["conf_windows"] += 1
                st["total_hits"] += c.aligned_hits
                prev_best: MatchResult = st["best_cand"]
                if (c.accuracy_pct, c.aligned_hits) > (
                    prev_best.accuracy_pct,
                    prev_best.aligned_hits,
                ):
                    st["best_cand"] = c
                    st["best_ws"] = out[i][0]

        rel_stats = [s for s in stats.values() if s["is_released"] == 1]
        unrel_stats = [s for s in stats.values() if s["is_released"] == 0]
        rank_key = lambda s: (s["conf_windows"], s["wins"], s["total_hits"])
        if rel_stats and unrel_stats:
            best_rel = max(rel_stats, key=rank_key)
            best_unrel = max(unrel_stats, key=rank_key)
            rel_wins = (
                (
                    best_rel["conf_windows"] > best_unrel["conf_windows"]
                    and best_rel["total_hits"] >= 0.78 * best_unrel["total_hits"]
                )
                or (
                    best_rel["conf_windows"] == best_unrel["conf_windows"]
                    and best_rel["wins"] >= best_unrel["wins"]
                    and best_rel["total_hits"] >= 0.85 * best_unrel["total_hits"]
                )
                or (
                    best_rel["conf_windows"] == best_unrel["conf_windows"]
                    and best_rel["total_hits"] >= 0.90 * best_unrel["total_hits"]
                )
            )
            winner_gk = best_rel["gk"] if rel_wins else best_unrel["gk"]
        else:
            winner_gk = max(stats.values(), key=rank_key)["gk"]

        fallback_cand: MatchResult = stats[winner_gk]["best_cand"]
        fallback_ws: float = stats[winner_gk]["best_ws"]
        for i in run:
            ws, we, _, wspd, wpit = out[i]
            replacement = next(
                (c for c in (win_cands[i] if i < len(win_cands) else []) if _gk(c) == winner_gk),
                None,
            )
            if replacement is None:  # borrowed from another window, so move its position too
                moved = fallback_cand.raw_offset_sec + (ws - fallback_ws) * wspd
                replacement = _with_song_offset(fallback_cand, max(0.0, moved))
            out[i] = (ws, we, replacement, wspd, wpit)

    return out


def _source_fields(resp: IdentifyResponse | TimelineResponse) -> dict[str, Any]:
    full = resp.source_duration_sec
    return {
        "truncated": resp.truncated,
        "source_duration_sec": round(full, 2) if full is not None else None,
    }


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
    start_sec: float = 0.0
    truncated: bool = False  # the audio went on after the part that was scanned
    source_duration_sec: float | None = None  # its full length, if truncated and known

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
            "start_sec": round(self.start_sec, 2),
            **_source_fields(self),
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
    start_sec: float = 0.0
    truncated: bool = False
    source_duration_sec: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration_sec": round(self.duration_sec, 2),
            "segments": [s.to_dict() for s in self.segments],
            "elapsed_ms": round(self.elapsed_ms, 1),
            "start_sec": round(self.start_sec, 2),
            **_source_fields(self),
        }


class YeatFingerprinter:
    """High-level acoustic fingerprinter ready for CLI scripts, HTTP APIs, or Discord bots."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = get_db_path(db_path)
        self.db = FingerprintDB(self.db_path)
        self._pool: ThreadPoolExecutor | None = None
        self._pool_lock = threading.Lock()

    def _get_pool(self) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="yeatfp"
                )
            return self._pool

    def close(self) -> None:
        with self._pool_lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=True)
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

        has_fast_idx = self.db.has_fast_index()
        if duration_sec <= 20.0:
            matched, candidates, lm_count = self._query_slice(pcm, top_k)
            _consider(matched, candidates, lm_count, 0.0)
        else:
            # 1. Extract peaks & landmarks ONCE, then scan non-redundant time windows.
            all_peaks = extract_peaks(pcm)
            all_landmarks = generate_landmarks(all_peaks)
            lm_times = [t for _, t in all_landmarks]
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
                top2_hits = _top2_other_song_hits(best_candidates)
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
                lm_times=lm_times,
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
                            lm_times=lm_times,
                        ),
                    )
                    for ws, we in windows[1:]
                ]
                non_empty = [item for item in rest_slices if item[2]]
                if len(non_empty) >= 2 and has_fast_idx:
                    batch_cands = list(
                        self._get_pool().map(
                            lambda it: self.db.identify(it[2], top_k=top_k),
                            non_empty,
                        )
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
                    span_lms = _slice_landmarks(
                        all_landmarks, f0, f1, lm_times=lm_times
                    )
                    if span_lms:
                        span_cands = self.db.identify(span_lms, top_k=top_k)
                        span_matched = bool(span_cands and span_cands[0].is_confident)
                        _consider(span_matched, span_cands, len(span_lms), span_start)

        # 2b. Query-only peak normalization retry for faint phone/IG Live recordings.
        work_pcm = pcm
        if not best_matched:
            norm_pcm = normalize_quiet_pcm(pcm)
            if norm_pcm is not None:
                work_pcm = norm_pcm
                if duration_sec <= 20.0:
                    nm, ncands, nlm = self._query_slice(work_pcm, top_k)
                    _consider(nm, ncands, nlm, 0.0)
                else:
                    n_win, n_off = pick_highest_energy_window(work_pcm, 16.0)
                    nm, ncands, nlm = self._query_slice(n_win, top_k)
                    _consider(nm, ncands, nlm, n_off)

        # 3. Query-only single-pass sub-hop multi-phase + dense peak / pre-emphasis recovery.
        def _is_strict_match(cands: list[MatchResult]) -> bool:
            t1 = cands[0]
            t2 = _top2_other_song_hits(cands)
            return t1.is_confident and (
                t1.accuracy_pct >= 35.0
                or (t1.aligned_hits >= 16 and t1.aligned_hits / max(1, t2) >= 2.2)
            )

        def _identify_batch_screened(
            batch_lms: list[list[tuple[int, int]]],
            win_offset: float,
            *,
            strict_only: bool,
            min_hits: int = 8,
        ) -> bool:
            non_empty_lms = [lms for lms in batch_lms if lms]
            if not non_empty_lms:
                return False
            if has_fast_idx and len(non_empty_lms) >= 2:
                scores = list(
                    self._get_pool().map(
                        lambda lms: self.db.screen_landmarks(
                            lms, max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                        ),
                        non_empty_lms,
                    )
                )
                ranked: list[tuple[int, list[tuple[int, int]]]] = []
                best_fallback: tuple[int, list[tuple[int, int]]] | None = None
                for lms, (h1, h2, q, _) in zip(non_empty_lms, scores):
                    if _clears_screen(h1, h2, q, min_hits=min_hits):
                        ranked.append((h1, lms))
                    elif h1 > 0 and (best_fallback is None or h1 > best_fallback[0]):
                        best_fallback = (h1, lms)
                ranked.sort(key=lambda item: item[0], reverse=True)
                to_check = [lms for _, lms in ranked]
                if not to_check and not best_candidates and best_fallback is not None:
                    to_check = [best_fallback[1]]
            elif has_fast_idx:
                h1, h2, q, _ = self.db.screen_landmarks(
                    non_empty_lms[0], max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                )
                if not _clears_screen(h1, h2, q, min_hits=min_hits) and best_candidates:
                    return False
                to_check = non_empty_lms
            else:
                to_check = non_empty_lms

            for lms in to_check:
                cands = self.db.identify(lms, top_k=top_k)
                if not cands:
                    continue
                is_m = _is_strict_match(cands) if strict_only else bool(cands[0].is_confident)
                _consider(is_m, cands, len(lms), win_offset)
                if best_matched:
                    return True
            return False

        def _run_short_multiphase(
            win_pcm: Any,
            win_offset: float,
            *,
            strict_only: bool = False,
            full_phases: bool = True,
        ) -> None:
            phases = _SHORT_CLIP_PHASES if full_phases else _QUARTER_HOP_PHASES
            peaks_map = extract_peaks_multiphase(
                win_pcm, phases, peak_percentile=55.0, neighborhood=(7, 9)
            )
            quarter_lms = [
                generate_landmarks(peaks_map[ph], fan_out=8)
                for ph in _QUARTER_HOP_PHASES
            ]
            raw_union: list[tuple[int, int]] = []
            for lms in quarter_lms:
                if lms:
                    raw_union.extend(lms)
            if _identify_batch_screened(quarter_lms, win_offset, strict_only=strict_only):
                return

            if full_phases:
                eighth_phases = [
                    ph for ph in _SHORT_CLIP_PHASES if ph not in _QUARTER_HOP_PHASES
                ]
                eighth_lms = [
                    generate_landmarks(peaks_map[ph], fan_out=8)
                    for ph in eighth_phases
                ]
                if _identify_batch_screened(eighth_lms, win_offset, strict_only=strict_only):
                    return

            pe_pcm = preemphasize_pcm(win_pcm)
            pe_peaks_map = extract_peaks_multiphase(
                pe_pcm, _QUARTER_HOP_PHASES, peak_percentile=55.0, neighborhood=(7, 9)
            )
            pe_lms_batch = [
                generate_landmarks(pe_peaks_map[ph], fan_out=8)
                for ph in _QUARTER_HOP_PHASES
            ]
            pe_union: list[tuple[int, int]] = []
            for lms in pe_lms_batch:
                if lms:
                    pe_union.extend(lms)
            if _identify_batch_screened(pe_lms_batch, win_offset, strict_only=strict_only):
                return

            # Pool coherent weak hits across quarter-hop phases (strict confirmation).
            for union_lms in (raw_union, pe_union):
                if not union_lms:
                    continue
                if has_fast_idx:
                    h1, h2, q, _ = self.db.screen_landmarks(
                        union_lms, max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                    )
                    if not _clears_screen(h1, h2, q, min_hits=10):
                        continue
                u_cands = self.db.identify(union_lms, top_k=top_k)
                if not u_cands:
                    continue
                _consider(_is_strict_match(u_cands), u_cands, len(union_lms), win_offset)
                if best_matched:
                    return

        fallback_windows: list[tuple[Any, float]] = []
        if not best_matched and duration_sec >= 0.5:
            max_fb_win = 2 if duration_sec >= 28.0 else 1
            fallback_windows = pick_top_energy_windows(work_pcm, 14.0, max_windows=max_fb_win)
            is_short = duration_sec <= 8.0
            for win_pcm, win_offset in fallback_windows:
                if is_short:
                    _run_short_multiphase(win_pcm, win_offset)
                    if best_matched:
                        break
                else:
                    fb_phases = (HOP_LENGTH // 2, HOP_LENGTH // 4, (3 * HOP_LENGTH) // 4)
                    fb_peaks_map = extract_peaks_multiphase(
                        win_pcm, fb_phases, peak_percentile=60.0, neighborhood=(9, 11)
                    )
                    fb_batch = [
                        generate_landmarks(fb_peaks_map[ph], fan_out=7)
                        for ph in fb_phases
                    ]
                    pe_peaks = extract_peaks(preemphasize_pcm(win_pcm), peak_percentile=60.0)
                    fb_batch.append(generate_landmarks(pe_peaks, fan_out=7))
                    if _identify_batch_screened(fb_batch, win_offset, strict_only=False):
                        break

        # 3b. Recover short music snippets buried inside talking/intro clips (8s-25s).
        if not best_matched and 8.0 < duration_sec <= 25.0:
            buried_windows = pick_top_energy_windows(work_pcm, 4.0, max_windows=2)
            for idx_w, (b_pcm, b_offset) in enumerate(buried_windows):
                rms = float(np.sqrt(np.mean(b_pcm * b_pcm))) if b_pcm.size else 0.0
                if rms < 0.018:
                    continue
                _run_short_multiphase(
                    b_pcm,
                    b_offset,
                    strict_only=True,
                    full_phases=False,
                )
                if best_matched:
                    break

        # 4. Sped-up / slowed fallback search via 2-wave peak-space pre-screening + exact verification.
        speed_windows: list[tuple[Any, float]] = []
        cached_win_peaks: list[Any] = []
        if not best_matched and (speed_search or pitch_search) and duration_sec >= 1.5:
            max_sp_win = 2 if duration_sec >= 28.0 else 1
            speed_windows = pick_top_energy_windows(work_pcm, 12.0, max_windows=max_sp_win)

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
                    t2 = _top2_other_song_hits(cands)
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

        def _verify_speed(win_pcm: Any, win_offset: float, cand_speed: float) -> bool:
            adj = resample_for_speed(win_pcm, cand_speed)
            m, cands, lms = _query_speed_slice(adj)
            if not (m and cands):
                return False
            _consider(m, cands, lms, win_offset, speed=cand_speed)
            if cands[0].accuracy_pct < 65.0:
                for delta in (-0.01, 0.01):
                    fine_speed = round(cand_speed + delta, 2)
                    adj_f = resample_for_speed(win_pcm, fine_speed)
                    mf, cands_f, lms_f = _query_speed_slice(adj_f)
                    if mf and cands_f:
                        _consider(mf, cands_f, lms_f, win_offset, speed=fine_speed)
            return True

        if not best_matched and (speed_search or pitch_search) and speed_windows:
            for win_pcm, _ in speed_windows:
                cached_win_peaks.append(
                    extract_peaks(win_pcm, peak_percentile=60.0, neighborhood=(7, 9))
                    if short_mod_guard
                    else extract_peaks(win_pcm)
                )

        if not best_matched and speed_search and speed_windows:
            max_verify = 4 if short_mod_guard else 3
            for (win_pcm, win_offset), win_peaks in zip(speed_windows, cached_win_peaks):
                min_prescreen_hits = 8 if (short_mod_guard or len(win_peaks) < 280) else 10
                tried_speeds: set[float] = set()

                def _try_candidates(prescreen_list: list[tuple[int, int, float, float]]) -> bool:
                    prescreen_list.sort(reverse=True)
                    raw_verify = [
                        (hits, sp)
                        for is_conf, hits, _, sp in prescreen_list[:max_verify]
                        if is_conf == 1 or hits >= min_prescreen_hits
                    ]
                    verify_speeds: list[float] = []
                    # If two top peak-space candidates bracket an odd 0.01 speed (e.g. 1.14 & 1.16 -> 1.15),
                    # test their exact midpoint first.
                    if (
                        len(raw_verify) >= 2
                        and abs(raw_verify[0][1] - raw_verify[1][1]) <= 0.025
                    ):
                        mid = round((raw_verify[0][1] + raw_verify[1][1]) / 2.0, 2)
                        verify_speeds.append(mid)
                    for _, sp in raw_verify:
                        if sp not in verify_speeds:
                            verify_speeds.append(sp)
                    for cand_speed in verify_speeds:
                        if cand_speed in tried_speeds:
                            continue
                        tried_speeds.add(cand_speed)
                        if _verify_speed(win_pcm, win_offset, cand_speed):
                            return True
                    # If top peak-space candidate was slightly off-grid (±0.01), try immediate neighbors.
                    if raw_verify and raw_verify[0][0] >= min_prescreen_hits + 2:
                        top_sp = raw_verify[0][1]
                        for delta in (-0.01, 0.01):
                            nbr = round(top_sp + delta, 2)
                            if nbr not in tried_speeds:
                                tried_speeds.add(nbr)
                                if _verify_speed(win_pcm, win_offset, nbr):
                                    return True
                    return False

                if has_fast_idx:
                    def _score_speed_fast(sp: float) -> tuple[int, int, float, float]:
                        ps_lms = generate_landmarks_speed_scaled(win_peaks, sp)
                        if not ps_lms:
                            return (0, 0, 0.0, sp)
                        h1, h2, q, _ = self.db.screen_landmarks(
                            ps_lms, max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                        )
                        if h1 <= 0 or q <= 0:
                            return (0, 0, 0.0, sp)
                        nf = max(4.0, 0.0022 * q)
                        is_conf = (
                            1
                            if (h1 >= max(14, int(nf * 2.5)) and h1 / max(1, h2) >= 2.0)
                            else 0
                        )
                        return (is_conf, h1, float(h1) / float(q), sp)

                    pool = self._get_pool()
                    wave1 = [
                        item
                        for item in pool.map(_score_speed_fast, SPEED_SEARCH_WAVE1)
                        if item[1] > 0
                    ]
                    if _try_candidates(wave1):
                        break

                    wave2 = [
                        item
                        for item in pool.map(_score_speed_fast, SPEED_SEARCH_WAVE2)
                        if item[1] > 0
                    ]
                    if _try_candidates([*wave1, *wave2]):
                        break
                else:
                    prescreen: list[tuple[int, int, float, float]] = []
                    for speed in SPEED_SEARCH_GRID:
                        ps_lms = generate_landmarks_speed_scaled(win_peaks, speed)
                        if not ps_lms:
                            continue
                        ps_cands = self.db.identify(ps_lms, top_k=2)
                        if not ps_cands:
                            continue
                        p_top = ps_cands[0]
                        is_conf = 1 if p_top.is_confident else 0
                        prescreen.append((is_conf, p_top.aligned_hits, p_top.accuracy_pct, speed))
                        if is_conf and p_top.accuracy_pct >= 55.0:
                            tried_speeds.add(speed)
                            if _verify_speed(win_pcm, win_offset, speed):
                                break
                    if best_matched:
                        break
                    if _try_candidates(prescreen):
                        break

                # Ultra-short (<2.5s) clips have coarser peak-grid quantization; keep compact direct check.
                if duration_sec < 2.5:
                    for cand_speed in _ULTRA_SHORT_SPEED_FALLBACK:
                        if cand_speed in tried_speeds:
                            continue
                        tried_speeds.add(cand_speed)
                        if _verify_speed(win_pcm, win_offset, cand_speed):
                            break
                    if best_matched:
                        break

        # 5. Pitch-only shift fallback (copyright-evasion uploads without tempo change).
        if not best_matched and pitch_search and speed_windows:
            for (win_pcm, win_offset), win_peaks in zip(speed_windows, cached_win_peaks):
                if has_fast_idx:
                    pitch_lms = [
                        (st, lm)
                        for st in PITCH_SEARCH_SEMITONES
                        if (lm := generate_landmarks_pitch_shifted(win_peaks, st))
                    ]
                    if pitch_lms:
                        p_scores = list(
                            self._get_pool().map(
                                lambda item: self.db.screen_landmarks(
                                    item[1], max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                                ),
                                pitch_lms,
                            )
                        )
                        p_ranked = [
                            (h1, st, lm)
                            for (st, lm), (h1, h2, q, _) in zip(pitch_lms, p_scores)
                            if _clears_screen(h1, h2, q, min_hits=8)
                        ]
                        p_ranked.sort(key=lambda item: item[0], reverse=True)
                        for _, st, lm in p_ranked:
                            cands = self.db.identify(lm, top_k=top_k)
                            if cands and cands[0].is_confident:
                                if short_mod_guard:
                                    t1 = cands[0]
                                    t2 = _top2_other_song_hits(cands)
                                    if not (
                                        t1.accuracy_pct >= 35.0
                                        or (
                                            t1.aligned_hits >= 14
                                            and t1.aligned_hits / max(1, t2) >= 2.2
                                        )
                                    ):
                                        continue
                                _consider(True, cands, len(lm), win_offset, pitch=st)
                                break
                else:
                    for st in PITCH_SEARCH_SEMITONES:
                        lm = generate_landmarks_pitch_shifted(win_peaks, st)
                        if not lm:
                            continue
                        cands = self.db.identify(lm, top_k=top_k)
                        if cands and cands[0].is_confident:
                            if short_mod_guard:
                                t1 = cands[0]
                                t2 = _top2_other_song_hits(cands)
                                if not (
                                    t1.accuracy_pct >= 35.0
                                    or (
                                        t1.aligned_hits >= 14
                                        and t1.aligned_hits / max(1, t2) >= 2.2
                                    )
                                ):
                                    continue
                            _consider(True, cands, len(lm), win_offset, pitch=st)
                            break
                if best_matched:
                    break

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        best = best_candidates[0] if best_candidates else None
        if best_matched and best is not None and best.raw_offset_sec < 0.0:
            # The song begins partway through the clip: point at where it starts.
            best_offset_sec -= best.raw_offset_sec / best_speed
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
        lm_times = [t for _, t in all_landmarks]
        has_fast_idx = self.db.has_fast_index()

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
        win_cands: list[list[MatchResult]] = [[] for _ in windows]
        active_tasks: list[tuple[int, list[tuple[int, int]]]] = []
        for idx, (s_samp, e_samp, start_s, end_s, f0, f1) in enumerate(windows):
            seg = pcm[s_samp:e_samp]
            rms = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
            if rms < 0.008:
                continue
            win_lms = _slice_landmarks(all_landmarks, f0, f1, lm_times=lm_times)
            if len(win_lms) < 40 and rms >= 0.015:
                win_lms = fingerprint_pcm(seg)
            if win_lms:
                active_tasks.append((idx, win_lms))

        if len(active_tasks) >= 4 and has_fast_idx:
            batch_cands = list(
                self._get_pool().map(
                    lambda it: self.db.identify(it[1], top_k=3), active_tasks
                )
            )
            for (idx, _), cands in zip(active_tasks, batch_cands):
                if cands and cands[0].is_confident:
                    start_s, end_s = windows[idx][2], windows[idx][3]
                    win_results[idx] = (start_s, end_s, cands[0], 1.0, 0.0)
                    win_cands[idx] = cands
        else:
            for idx, win_lms in active_tasks:
                cands = self.db.identify(win_lms, top_k=3)
                if cands and cands[0].is_confident:
                    start_s, end_s = windows[idx][2], windows[idx][3]
                    win_results[idx] = (start_s, end_s, cands[0], 1.0, 0.0)
                    win_cands[idx] = cands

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
                        ) or shares_song_identity_text(
                            prev_m.name, prev_m.full_name_cell, next_m.name, next_m.full_name_cell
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

                ps_fan_out = 3 if (has_fast_idx and len(win_peaks) >= 400) else FAN_OUT
                if speed_search:
                    best_ps: tuple[int, int, int, float] | None = None
                    for spd in _TIMELINE_COARSE_SPEEDS:
                        ps_lms = generate_landmarks_speed_scaled(
                            win_peaks, spd, fan_out=ps_fan_out
                        )
                        if not ps_lms:
                            continue
                        if has_fast_idx:
                            h1, h2, q, _ = self.db.screen_landmarks(
                                ps_lms, max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                            )
                            if h1 <= 0 or q <= 0:
                                continue
                            nf = max(4.0, 0.0022 * q)
                            is_c = (
                                1
                                if (h1 >= max(14, int(nf * 2.5)) and h1 / max(1, h2) >= 2.0)
                                else 0
                            )
                            score = (is_c, h1, h2)
                        else:
                            ps_cands = self.db.identify(ps_lms, top_k=2)
                            if not ps_cands:
                                continue
                            score = (
                                1 if ps_cands[0].is_confident else 0,
                                ps_cands[0].aligned_hits,
                                _top2_other_song_hits(ps_cands),
                            )
                        if best_ps is None or (score[0], score[1]) > (best_ps[0], best_ps[1]):
                            best_ps = (score[0], score[1], score[2], spd)
                    if best_ps is not None and (
                        best_ps[0] == 1
                        or (best_ps[1] >= 12 and best_ps[1] / max(1, best_ps[2]) >= 1.4)
                    ):
                        cand_spd = best_ps[3]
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
                        p_lms = generate_landmarks_pitch_shifted(
                            win_peaks, st, fan_out=ps_fan_out
                        )
                        if not p_lms:
                            continue
                        if has_fast_idx:
                            h1, h2, q, _ = self.db.screen_landmarks(
                                p_lms, max_posting=PRESCREEN_MAX_POSTING, raw_limit=6
                            )
                            if not (
                                h1 >= _screen_gate(q, min_hits=10, nf_mult=2.0)
                                and h1 / max(1, h2) >= 1.35
                            ):
                                continue
                        p_cands = self.db.identify(p_lms, top_k=2)
                        if p_cands and p_cands[0].is_confident:
                            best_cand = p_cands[0]
                            best_pit = st
                            break

                return idx, start_s, end_s, best_cand, best_spd, best_pit

            if len(pass2_jobs) >= 2 and has_fast_idx:
                p2_out = list(self._get_pool().map(_scan_pass2_job, pass2_jobs))
            else:
                p2_out = [_scan_pass2_job(job) for job in pass2_jobs]

            for idx, start_s, end_s, best_cand, best_spd, best_pit in p2_out:
                if best_cand is not None:
                    win_results[idx] = (start_s, end_s, best_cand, best_spd, best_pit)
                    win_cands[idx] = [best_cand]

        win_results = _consolidate_sibling_timeline_windows(
            win_results, win_cands, merge_gap_sec
        )

        segments: list[TimelineSegment] = []
        for start_s, end_s, cand, spd, pit in win_results:
            if cand is None:
                continue
            if cand.raw_offset_sec < 0.0:
                # The song begins partway through this window: start the segment there.
                start_s = min(end_s, start_s - cand.raw_offset_sec / spd)
                cand = _with_song_offset(cand, 0.0)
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
                    # Keep the song position that belongs to the segment's start.
                    if cand.track_id == prev.match.track_id:
                        offset = prev.match.raw_offset_sec
                    else:
                        offset = max(0.0, cand.raw_offset_sec - (start_s - prev.start_sec) * spd)
                    prev.match = _with_song_offset(cand, offset)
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
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Identify a local audio or video file starting at start_sec."""
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = decode_audio_to_pcm(
            Path(path), max_seconds=max_seconds, start_sec=clean_start, source_info=source
        )
        resp = self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )
        resp.start_sec = clean_start
        resp.truncated, resp.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            resp.clip_offset_sec += clean_start
        return resp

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
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Identify raw audio/video bytes starting at start_sec."""
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = decode_bytes_to_pcm(
            data, suffix=suffix, max_seconds=max_seconds, start_sec=clean_start, source_info=source
        )
        resp = self._identify_pcm(
            pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )
        resp.start_sec = clean_start
        resp.truncated, resp.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            resp.clip_offset_sec += clean_start
        return resp

    async def identify_url(
        self,
        url: str,
        *,
        top_k: int = 5,
        max_seconds: float | None = MAX_QUERY_SECONDS,
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> IdentifyResponse:
        """Download and identify an audio/video URL starting at start_sec."""
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = await download_url_to_pcm(
            url, max_seconds=max_seconds, start_sec=clean_start, source_info=source
        )
        resp = await asyncio.to_thread(
            self._identify_pcm, pcm, dur, top_k, speed_search=speed_search, pitch_search=pitch_search
        )
        resp.start_sec = clean_start
        resp.truncated, resp.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            resp.clip_offset_sec += clean_start
        return resp

    def identify_timeline_file(
        self,
        path: Path | str,
        *,
        max_seconds: float | None = 600.0,
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = decode_audio_to_pcm(
            Path(path),
            max_seconds=max_seconds,
            start_sec=clean_start,
            source_info=source,
            timeout=FFMPEG_INDEX_TIMEOUT_SEC,
        )
        tl = self.identify_timeline_pcm(
            pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )
        tl.start_sec = clean_start
        tl.truncated, tl.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            for seg in tl.segments:
                seg.start_sec += clean_start
                seg.end_sec += clean_start
        return tl

    def identify_timeline_bytes(
        self,
        data: bytes,
        *,
        suffix: str = ".mp3",
        max_seconds: float | None = 600.0,
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = decode_bytes_to_pcm(
            data,
            suffix=suffix,
            max_seconds=max_seconds,
            start_sec=clean_start,
            source_info=source,
            timeout=FFMPEG_INDEX_TIMEOUT_SEC,
        )
        tl = self.identify_timeline_pcm(
            pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )
        tl.start_sec = clean_start
        tl.truncated, tl.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            for seg in tl.segments:
                seg.start_sec += clean_start
                seg.end_sec += clean_start
        return tl

    async def identify_timeline_url(
        self,
        url: str,
        *,
        max_seconds: float | None = 600.0,
        start_sec: float = 0.0,
        speed_search: bool = True,
        pitch_search: bool = True,
    ) -> TimelineResponse:
        clean_start = max(0.0, float(start_sec or 0.0))
        source = SourceInfo()
        pcm, dur = await download_url_to_pcm(
            url,
            max_seconds=max_seconds,
            start_sec=clean_start,
            source_info=source,
            decode_timeout=FFMPEG_INDEX_TIMEOUT_SEC,
        )
        tl = await asyncio.to_thread(
            self.identify_timeline_pcm, pcm, dur, speed_search=speed_search, pitch_search=pitch_search
        )
        tl.start_sec = clean_start
        tl.truncated, tl.source_duration_sec = source.truncated, source.duration_sec
        if clean_start > 0.0:
            for seg in tl.segments:
                seg.start_sec += clean_start
                seg.end_sec += clean_start
        return tl

    def stats(self) -> dict[str, Any]:
        """Return fingerprint database statistics."""
        return self.db.stats()
