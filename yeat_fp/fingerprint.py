"""Shazam-style 2D spectrogram constellation landmark fingerprinting."""

from __future__ import annotations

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


def extract_peaks(pcm: np.ndarray) -> np.ndarray:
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
    local_max = ndimage.maximum_filter(spec, size=PEAK_NEIGHBORHOOD, mode="constant")
    is_max = (spec == local_max) & (spec > 0.0)

    peak_pairs: list[tuple[int, int]] = []
    for band_start, band_end in FREQ_BANDS:
        rel_start = band_start - FREQ_MIN_BIN
        rel_end = band_end - FREQ_MIN_BIN
        band_spec = spec[rel_start:rel_end, :]
        band_mask = is_max[rel_start:rel_end, :]

        floor = max(float(np.percentile(band_spec, PEAK_PERCENTILE)), PEAK_MIN_MAG)
        valid_mask = band_mask & (band_spec > floor)
        if not np.any(valid_mask):
            continue

        # Keep at most the strongest peak per frame in each band to balance density.
        masked_vals = np.where(valid_mask, band_spec, -1.0)
        best_rel_bins = np.argmax(masked_vals, axis=0)
        best_vals = masked_vals[best_rel_bins, np.arange(band_spec.shape[1])]
        frames = np.flatnonzero(best_vals > 0.0)
        for t in frames:
            f_bin = int(best_rel_bins[t]) + band_start
            peak_pairs.append((int(t), f_bin))

    if not peak_pairs:
        return np.empty((0, 2), dtype=np.int32)

    peaks = np.asarray(peak_pairs, dtype=np.int32)
    order = np.lexsort((peaks[:, 1], peaks[:, 0]))
    return peaks[order]


def generate_landmarks(peaks: np.ndarray) -> list[tuple[int, int]]:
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
            if paired >= FAN_OUT:
                break

    return landmarks


def fingerprint_pcm(pcm: np.ndarray) -> list[tuple[int, int]]:
    """Extract constellation peaks from mono 11,025 Hz PCM and build landmarks."""
    return generate_landmarks(extract_peaks(pcm))
