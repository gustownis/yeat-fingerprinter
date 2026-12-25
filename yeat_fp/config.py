"""Configuration constants and lightweight .env loader for yeat_fp."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_SHEET_ID = "1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI"
DEFAULT_SHEET_GID = "1241081326"
RELEASED_SHEET_GID = "1617341558"
ALLOWED_AVAILABLE_LENGTH = frozenset(
    {"Full", "OG File", "Edited", "Partial", "Snippet", "Tagged", "Conflicting Sources"}
)

DEFAULT_DB_PATH = Path("data/fingerprints.db")

# Fingerprinting DSP constants (Shazam-style constellation landmarks)
DSP_VERSION = 1
SAMPLE_RATE = 11025
N_FFT = 1024
HOP_LENGTH = 512
FREQ_MIN_BIN = 7   # ~75 Hz
FREQ_MAX_BIN = 466  # ~5,007 Hz (exclusive)
FREQ_BANDS = (
    (7, 19),
    (19, 38),
    (38, 75),
    (75, 149),
    (149, 298),
    (298, 466),
)
PEAK_NEIGHBORHOOD = (9, 11)  # (freq_bins, time_frames)
PEAK_PERCENTILE = 75.0
PEAK_MIN_MAG = 0.15

DT_MIN = 2
DT_MAX = 80
FAN_OUT = 5
MAX_DF = 180

DEFAULT_CONCURRENCY = 6
MAX_QUERY_SECONDS = 90.0
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MB for query/Discord uploads
MAX_INDEX_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 150 MB for WAV masters during indexing
MAX_SNAPSHOT_UNPACKED_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB for a .db unpacked from .xz/.zip
SQLITE_MMAP_BYTES = 536870912  # 512 MB mmap cache for fast fingerprint lookups
PRESCREEN_MAX_POSTING = 150
IDENTIFY_MAX_POSTING = 600
LARGE_INDEX_MIN_UNIQUE_HASHES = 10_000
FFMPEG_QUERY_TIMEOUT_SEC = 60.0
FFMPEG_INDEX_TIMEOUT_SEC = 180.0
SPEED_SEARCH_WAVE1 = (
    1.10,
    1.15,
    1.20,
    0.85,
    0.90,
    0.80,
    1.25,
    0.75,
    1.05,
    0.95,
    1.30,
)
SPEED_SEARCH_WAVE2 = (
    1.12,
    1.08,
    1.18,
    1.14,
    1.16,
    0.88,
    0.92,
    0.84,
    0.82,
    0.86,
    1.22,
    1.24,
    1.26,
    0.78,
    0.76,
    0.74,
    1.28,
    1.32,
    1.04,
    0.96,
    1.02,
    0.98,
)
SPEED_SEARCH_GRID = (*SPEED_SEARCH_WAVE1, *SPEED_SEARCH_WAVE2)
PITCH_SEARCH_SEMITONES = (1.0, -1.0, 2.0, -2.0, 3.0, -3.0)


def load_env(env_path: Path | None = None) -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    candidates = [env_path] if env_path is not None else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    seen: set[Path] = set()
    for path in candidates:
        if path is None:
            continue
        resolved = path.resolve()
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        for raw_line in resolved.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val


def get_db_path(override: Path | str | None = None) -> Path:
    """Resolve database path from explicit argument, environment, or default."""
    load_env()
    if override is not None:
        return Path(override)
    return Path(os.environ.get("YEAT_FP_DB") or DEFAULT_DB_PATH)


def get_sheet_id(override: str | None = None) -> str:
    """Resolve Google Sheet ID from explicit argument, environment, or default."""
    load_env()
    return override or os.environ.get("YEAT_FP_SHEET_ID") or DEFAULT_SHEET_ID


def get_sheet_gid(override: str | None = None) -> str:
    """Resolve Google Sheet tab GID from explicit argument, environment, or default."""
    load_env()
    return override or os.environ.get("YEAT_FP_SHEET_GID") or DEFAULT_SHEET_GID
