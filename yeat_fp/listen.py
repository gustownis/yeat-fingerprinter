"""Live desktop loopback & microphone capture via FFmpeg for 'listen' mode."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

import numpy as np

from .config import SAMPLE_RATE

_LOOPBACK_HINTS = (
    "loop-back",
    "loopback",
    "stereo mix",
    "what u hear",
    "cable output",
    "voicemeeter",
    "blackhole",
    "soundflower",
    "monitor of",
    "wave out",
)

_DSHOW_DEV_RE = re.compile(r'"([^"]+)"\s*\((audio|video)\)\s*$')
_DSHOW_ALT_RE = re.compile(r'"(@device_[^"]+)"\s*$')


@dataclass(slots=True)
class AudioDevice:
    """Discovered local audio capture device."""

    name: str
    alt_name: str
    is_loopback: bool
    backend: str


def _looks_like_loopback(name: str) -> bool:
    low = name.lower()
    return any(hint in low for hint in _LOOPBACK_HINTS)


def parse_dshow_audio_devices(ffmpeg_output: str) -> list[AudioDevice]:
    """Parse audio devices from `ffmpeg -list_devices true -f dshow -i dummy`."""
    devices: list[AudioDevice] = []
    expect_alt_for_last_audio = False

    for raw_line in ffmpeg_output.splitlines():
        line = raw_line.strip()
        dev_match = _DSHOW_DEV_RE.search(line)
        if dev_match:
            dev_name, kind = dev_match.group(1), dev_match.group(2).lower()
            if kind == "audio":
                devices.append(
                    AudioDevice(
                        name=dev_name,
                        alt_name="",
                        is_loopback=_looks_like_loopback(dev_name),
                        backend="dshow",
                    )
                )
                expect_alt_for_last_audio = True
            else:
                expect_alt_for_last_audio = False
            continue

        if expect_alt_for_last_audio and devices:
            alt_match = _DSHOW_ALT_RE.search(line)
            if alt_match:
                devices[-1].alt_name = alt_match.group(1)
                expect_alt_for_last_audio = False
    return devices


def list_audio_devices() -> list[AudioDevice]:
    """Discover local audio capture devices using FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Install ffmpeg on PATH to capture live audio.")

    if sys.platform == "win32":
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            check=False,
        )
        return parse_dshow_audio_devices((proc.stderr or "") + "\n" + (proc.stdout or ""))

    if sys.platform == "darwin":
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True,
            text=True,
            check=False,
        )
        devices: list[AudioDevice] = []
        in_audio = False
        for line in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines():
            if "AVFoundation audio devices:" in line:
                in_audio = True
                continue
            if "AVFoundation video devices:" in line:
                in_audio = False
                continue
            if in_audio:
                m = re.search(r"\[(\d+)\]\s+(.+)$", line)
                if m:
                    idx_s, name = m.group(1), m.group(2).strip()
                    devices.append(
                        AudioDevice(
                            name=name,
                            alt_name=f":{idx_s}",
                            is_loopback=_looks_like_loopback(name),
                            backend="avfoundation",
                        )
                    )
        return devices

    # Linux PulseAudio / PipeWire
    pactl = shutil.which("pactl")
    if pactl:
        proc = subprocess.run(
            [pactl, "list", "short", "sources"],
            capture_output=True,
            text=True,
            check=False,
        )
        devices = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                src_name = parts[1].strip()
                devices.append(
                    AudioDevice(
                        name=src_name,
                        alt_name=src_name,
                        is_loopback=_looks_like_loopback(src_name),
                        backend="pulse",
                    )
                )
        return devices
    return [
        AudioDevice(
            name="default",
            alt_name="default",
            is_loopback=False,
            backend="pulse",
        )
    ]


def pick_default_device(
    devices: list[AudioDevice], *, prefer_loopback: bool = True
) -> AudioDevice | None:
    """Choose best capture device (loopback first for system audio, or mic first)."""
    if not devices:
        return None
    if prefer_loopback:
        for dev in devices:
            if dev.is_loopback:
                return dev
    else:
        for dev in devices:
            if not dev.is_loopback:
                return dev
    return devices[0]


def record_audio_pcm(
    device: str | None = None,
    *,
    seconds: float = 8.0,
    prefer_loopback: bool = True,
) -> tuple[np.ndarray, float, str]:
    """Capture mono 11,025 Hz float32 PCM from a live desktop loopback or microphone."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Install ffmpeg on PATH to use listen mode.")

    chosen_label = device or ""
    capture_target = device or ""
    backend = (
        "dshow"
        if sys.platform == "win32"
        else ("avfoundation" if sys.platform == "darwin" else "pulse")
    )

    if not capture_target:
        devices = list_audio_devices()
        picked = pick_default_device(devices, prefer_loopback=prefer_loopback)
        if picked is None:
            raise RuntimeError(
                "No audio capture device found. Run 'yeat-fp listen --list-devices' to inspect inputs."
            )
        chosen_label = picked.name
        backend = picked.backend
        if backend == "dshow":
            capture_target = f"audio={picked.alt_name or picked.name}"
        else:
            capture_target = picked.alt_name or picked.name
    elif backend == "dshow" and not capture_target.startswith("audio="):
        devices = list_audio_devices()
        matched = next(
            (d for d in devices if d.name.lower() == capture_target.lower()), None
        )
        if matched is not None:
            chosen_label = matched.name
            capture_target = f"audio={matched.alt_name or matched.name}"
        else:
            capture_target = f"audio={capture_target}"

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-f",
        backend,
        "-i",
        capture_target,
        "-t",
        f"{seconds:.2f}",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False, timeout=seconds + 15.0)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"FFmpeg capture failed on '{chosen_label}': {err or f'exit {proc.returncode}'}"
        )

    raw = proc.stdout
    usable = len(raw) - (len(raw) % 2)
    if usable < SAMPLE_RATE:
        raise RuntimeError(f"Captured less than 0.5s of audio from '{chosen_label}'.")

    pcm = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    duration_sec = float(len(pcm)) / float(SAMPLE_RATE)
    return pcm, duration_sec, chosen_label
