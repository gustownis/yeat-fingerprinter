"""Shazam-style 2D spectrogram constellation landmark fingerprinting."""

from __future__ import annotations

import math

import numpy as np
from scipy import ndimage, signal

from .config import (
    DT_MAX,
    DT_MIN,
    FAN_OUT,
    FREQ_BANDS,
    FREQ_MAX_BIN,
    FREQ_MIN_BIN,
    HOP_LENGTH,
    MAX_DF,
    N_FFT,
    PEAK_MIN_MAG,
    PEAK_NEIGHBORHOOD,
    PEAK_PERCENTILE,
    SAMPLE_RATE,
)


def _peaks_from_spec(
    spec: np.ndarray,
    *,
    peak_percentile: float = PEAK_PERCENTILE,
    neighborhood: tuple[int, int] = PEAK_NEIGHBORHOOD,
) -> np.ndarray:
    """Extract sorted (time_frame, freq_bin) peaks from a log-magnitude STFT slice."""
    if spec.shape[1] == 0:
        return np.empty((0, 2), dtype=np.int32)

    local_max = ndimage.maximum_filter(spec, size=neighborhood, mode="constant")
    is_max = (spec == local_max) & (spec > 0.0)
    frame_idx = np.arange(spec.shape[1], dtype=np.int32)

    band_peaks: list[np.ndarray] = []
    for band_start, band_end in FREQ_BANDS:
        rel_start = band_start - FREQ_MIN_BIN
        rel_end = band_end - FREQ_MIN_BIN
        band_spec = spec[rel_start:rel_end, :]
        band_mask = is_max[rel_start:rel_end, :]

        floor = max(float(np.percentile(band_spec, peak_percentile)), PEAK_MIN_MAG)
        valid_mask = band_mask & (band_spec > floor)
        if not np.any(valid_mask):
            continue

        # Keep at most the strongest peak per frame in each band to balance density.
        masked_vals = np.where(valid_mask, band_spec, -1.0)
        best_rel_bins = np.argmax(masked_vals, axis=0)
        best_vals = masked_vals[best_rel_bins, frame_idx]
        frames = np.flatnonzero(best_vals > 0.0)
        if frames.size:
            band_peaks.append(
                np.column_stack(
                    (
                        frames.astype(np.int32),
                        best_rel_bins[frames].astype(np.int32) + np.int32(band_start),
                    )
                )
            )

    if not band_peaks:
        return np.empty((0, 2), dtype=np.int32)

    peaks = band_peaks[0] if len(band_peaks) == 1 else np.vstack(band_peaks)
    order = np.lexsort((peaks[:, 1], peaks[:, 0]))
    return peaks[order]


def extract_peaks(
    pcm: np.ndarray,
    *,
    peak_percentile: float = PEAK_PERCENTILE,
    neighborhood: tuple[int, int] = PEAK_NEIGHBORHOOD,
) -> np.ndarray:
    """Extract sorted (time_frame, freq_bin) spectral peaks across 6 log bands."""
    if pcm.size < N_FFT:
        return np.empty((0, 2), dtype=np.int32)

    _, _, zxx = signal.stft(
        pcm,
        fs=SAMPLE_RATE,
        window="hann",
        nperseg=N_FFT,
        noverlap=N_FFT - HOP_LENGTH,
        boundary=None,
        padded=False,
    )
    if zxx.shape[1] == 0:
        return np.empty((0, 2), dtype=np.int32)

    spec = np.log1p(np.abs(zxx[FREQ_MIN_BIN:FREQ_MAX_BIN, :]) * 100.0)
    return _peaks_from_spec(
        spec, peak_percentile=peak_percentile, neighborhood=neighborhood
    )


def extract_peaks_multiphase(
    pcm: np.ndarray,
    phases: tuple[int, ...],
    *,
    peak_percentile: float = 55.0,
    neighborhood: tuple[int, int] = (7, 9),
) -> dict[int, np.ndarray]:
    """Compute one fine-hop STFT and extract peaks for every requested sub-hop phase."""
    if not phases:
        return {}
    if pcm.size < N_FFT:
        empty = np.empty((0, 2), dtype=np.int32)
        return {ph: empty for ph in phases}

    base_hop = math.gcd(HOP_LENGTH, *[ph for ph in phases if ph > 0])
    stride = HOP_LENGTH // base_hop

    _, _, zxx = signal.stft(
        pcm,
        fs=SAMPLE_RATE,
        window="hann",
        nperseg=N_FFT,
        noverlap=N_FFT - base_hop,
        boundary=None,
        padded=False,
    )
    if zxx.shape[1] == 0:
        empty = np.empty((0, 2), dtype=np.int32)
        return {ph: empty for ph in phases}

    full_spec = np.log1p(np.abs(zxx[FREQ_MIN_BIN:FREQ_MAX_BIN, :]) * 100.0)
    out: dict[int, np.ndarray] = {}
    cached_zero: np.ndarray | None = None
    for ph in phases:
        if ph <= 0 or pcm.size <= ph + N_FFT:
            if cached_zero is None:
                cached_zero = _peaks_from_spec(
                    full_spec[:, 0::stride],
                    peak_percentile=peak_percentile,
                    neighborhood=neighborhood,
                )
            out[ph] = cached_zero
        else:
            k = ph // base_hop
            out[ph] = _peaks_from_spec(
                full_spec[:, k::stride],
                peak_percentile=peak_percentile,
                neighborhood=neighborhood,
            )
    return out


def generate_landmarks(
    peaks: np.ndarray, *, fan_out: int = FAN_OUT
) -> list[tuple[int, int]]:
    """Pair constellation peaks into 25-bit (hash, anchor_time_frame) landmarks."""
    n = len(peaks)
    if n < 2:
        return []

    times = peaks[:, 0].tolist()
    freqs = peaks[:, 1].tolist()
    landmarks: list[tuple[int, int]] = []

    for i in range(n):
        t1 = times[i]
        if t1 > 0xFFFF:
            break
        f1 = freqs[i]
        paired = 0
        for j in range(i + 1, n):
            dt = times[j] - t1
            if dt < DT_MIN:
                continue
            if dt > DT_MAX:
                break
            f2 = freqs[j]
            if abs(f2 - f1) > MAX_DF:
                continue
            h = (f1 << 16) | (f2 << 7) | dt
            landmarks.append((h, t1))
            paired += 1
            if paired >= fan_out:
                break

    return landmarks


def generate_landmarks_speed_scaled(
    peaks: np.ndarray, speed: float, *, fan_out: int = FAN_OUT
) -> list[tuple[int, int]]:
    """Approximate speed compensation in peak-space before PCM resampling."""
    if len(peaks) < 2 or abs(speed - 1.0) < 1e-4:
        return generate_landmarks(peaks, fan_out=fan_out)
    t_new = np.rint(peaks[:, 0].astype(np.float64) * speed).astype(np.int32)
    f_new = np.rint(peaks[:, 1].astype(np.float64) / speed).astype(np.int32)
    mask = (
        (f_new >= FREQ_MIN_BIN)
        & (f_new < FREQ_MAX_BIN)
        & (t_new >= 0)
        & (t_new <= 0xFFFF)
    )
    if np.count_nonzero(mask) < 2:
        return []
    scaled = np.column_stack((t_new[mask], f_new[mask]))
    order = np.lexsort((scaled[:, 1], scaled[:, 0]))
    return generate_landmarks(scaled[order], fan_out=fan_out)


def preemphasize_pcm(pcm: np.ndarray, coeff: float = 0.85) -> np.ndarray:
    """Apply first-order high-pass pre-emphasis to lift vocals/synths above heavy bass."""
    if pcm.size < 2:
        return pcm
    out = np.empty_like(pcm, dtype=np.float32)
    out[0] = pcm[0]
    out[1:] = pcm[1:] - np.float32(coeff) * pcm[:-1]
    return out


def normalize_quiet_pcm(
    pcm: np.ndarray,
    *,
    peak_thresh: float = 0.15,
    rms_min: float = 0.002,
    target_peak: float = 0.8,
) -> np.ndarray | None:
    """Peak-normalize quiet query clips so faint recordings clear PEAK_MIN_MAG."""
    if pcm.size < N_FFT:
        return None
    max_abs = float(np.max(np.abs(pcm)))
    if max_abs <= 0.0 or max_abs >= peak_thresh:
        return None
    rms = float(np.sqrt(np.mean(pcm * pcm)))
    if rms < rms_min:
        return None
    gain = np.float32(target_peak / max_abs)
    return (pcm * gain).astype(np.float32)


def fingerprint_pcm_phase(
    pcm: np.ndarray,
    phase_samples: int,
    *,
    peak_percentile: float = 55.0,
    neighborhood: tuple[int, int] = (7, 9),
    fan_out: int = 8,
) -> list[tuple[int, int]]:
    """Extract query landmarks at an explicit sub-hop sample offset and peak density."""
    shifted = pcm[phase_samples:] if (phase_samples > 0 and pcm.size > phase_samples + N_FFT) else pcm
    peaks = extract_peaks(
        shifted, peak_percentile=peak_percentile, neighborhood=neighborhood
    )
    return generate_landmarks(peaks, fan_out=fan_out)


def fingerprint_pcm_half_hop(
    pcm: np.ndarray, *, peak_percentile: float = 60.0, fan_out: int = 7
) -> list[tuple[int, int]]:
    """Query-only half-hop + denser peak fallback for short/clipped/noisy snippets."""
    half = HOP_LENGTH // 2
    shifted = pcm[half:] if pcm.size > half + N_FFT else pcm
    peaks = extract_peaks(shifted, peak_percentile=peak_percentile)
    return generate_landmarks(peaks, fan_out=fan_out)


def generate_landmarks_pitch_shifted(
    peaks: np.ndarray, semitones: float, *, fan_out: int = FAN_OUT
) -> list[tuple[int, int]]:
    """Undo a pure pitch shift (same tempo) by scaling peak frequency bins."""
    if len(peaks) < 2 or abs(semitones) < 1e-3:
        return generate_landmarks(peaks, fan_out=fan_out)
    scale = 2.0 ** (-semitones / 12.0)
    shifted_freqs = np.rint(peaks[:, 1].astype(np.float64) * scale).astype(np.int32)
    mask = (shifted_freqs >= FREQ_MIN_BIN) & (shifted_freqs < FREQ_MAX_BIN)
    if np.count_nonzero(mask) < 2:
        return []
    shifted = np.column_stack((peaks[mask, 0], shifted_freqs[mask]))
    order = np.lexsort((shifted[:, 1], shifted[:, 0]))
    return generate_landmarks(shifted[order], fan_out=fan_out)


def fingerprint_pcm(pcm: np.ndarray) -> list[tuple[int, int]]:
    """Extract constellation peaks from mono 11,025 Hz PCM and build landmarks."""
    return generate_landmarks(extract_peaks(pcm))


def resample_for_speed(pcm: np.ndarray, speed: float) -> np.ndarray:
    """Undo playback speed change (tempo + pitch) by linear interpolation."""
    if abs(speed - 1.0) < 1e-4 or pcm.size < 2:
        return pcm
    target_len = max(2, int(round(pcm.size * speed)))
    x_old = np.arange(pcm.size, dtype=np.float64)
    x_new = np.linspace(0.0, float(pcm.size - 1), num=target_len, dtype=np.float64)
    return np.interp(x_new, x_old, pcm).astype(np.float32)


def _window_energies_1s(pcm: np.ndarray, win_samples: int) -> list[tuple[float, int]]:
    """Compute window squared-energies on a 1-second stride in O(N) via prefix sums."""
    if win_samples % SAMPLE_RATE == 0:
        win_sec_int = win_samples // SAMPLE_RATE
        n_sec = pcm.size // SAMPLE_RATE
        if n_sec >= win_sec_int:
            sec_e = np.empty(n_sec, dtype=np.float64)
            for i in range(n_sec):
                seg = pcm[i * SAMPLE_RATE : (i + 1) * SAMPLE_RATE]
                sec_e[i] = float(np.dot(seg, seg))
            csum = np.empty(n_sec + 1, dtype=np.float64)
            csum[0] = 0.0
            np.cumsum(sec_e, out=csum[1:])
            energies = csum[win_sec_int:] - csum[:-win_sec_int]
            return [(float(energies[i]), i * SAMPLE_RATE) for i in range(len(energies))]
    return [
        (float(np.dot(pcm[start : start + win_samples], pcm[start : start + win_samples])), start)
        for start in range(0, pcm.size - win_samples + 1, SAMPLE_RATE)
    ]


def pick_top_energy_windows(
    pcm: np.ndarray, window_sec: float = 12.0, max_windows: int = 2
) -> list[tuple[np.ndarray, float]]:
    """Return up to max_windows non-overlapping highest-RMS slices (slice, start_sec)."""
    win_samples = int(round(window_sec * SAMPLE_RATE))
    if pcm.size <= win_samples or max_windows <= 1:
        seg, off = pick_highest_energy_window(pcm, window_sec)
        return [(seg, off)]

    scored = _window_energies_1s(pcm, win_samples)
    scored.sort(key=lambda item: item[0], reverse=True)

    picked: list[tuple[np.ndarray, float]] = []
    picked_starts: list[int] = []
    min_sep = int(round(win_samples * 0.9))
    for _, start in scored:
        if any(abs(start - ps) < min_sep for ps in picked_starts):
            continue
        picked_starts.append(start)
        picked.append((pcm[start : start + win_samples], start / float(SAMPLE_RATE)))
        if len(picked) >= max_windows:
            break
    return picked or [(pcm[:win_samples], 0.0)]


def pick_highest_energy_window(
    pcm: np.ndarray, window_sec: float = 12.0
) -> tuple[np.ndarray, float]:
    """Return the highest-RMS window (slice, start_sec) up to window_sec long."""
    win_samples = int(round(window_sec * SAMPLE_RATE))
    if pcm.size <= win_samples:
        return pcm, 0.0
    scored = _window_energies_1s(pcm, win_samples)
    _, best_start = max(scored, key=lambda item: item[0])
    return pcm[best_start : best_start + win_samples], best_start / float(SAMPLE_RATE)
