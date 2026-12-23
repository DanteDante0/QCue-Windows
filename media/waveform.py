"""FFmpeg amplitude peak extractor and project-local .showcue_cache/ .peaks manager."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import threading
from typing import Callable
import wave

import numpy as np


PEAKS_MAGIC = b"SCPK"
PEAKS_VERSION = 4
DEFAULT_BINS = 48000


@dataclass
class WaveformData:
    """Downsampled min/max amplitude peak pairs normalized to [-1.0, 1.0]."""

    duration_ms: int
    bins: int
    mins: np.ndarray  # float32 shape (bins,)
    maxs: np.ndarray  # float32 shape (bins,)


def peaks_cache_path(media_path: str | Path, project_root: str | Path | None = None) -> Path:
    """Compute a collision-free .peaks path inside project-local .showcue_cache/."""
    src = Path(media_path).resolve()
    try:
        mtime_ns = src.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    digest = hashlib.sha1(f"{src}:{mtime_ns}".encode("utf-8")).hexdigest()[:10]
    root = Path(project_root).resolve() if project_root else src.parent
    cache_dir = root / ".showcue_cache"
    return cache_dir / f"{src.stem}_{digest}.peaks"


def save_peaks(cache_file: Path, wf: WaveformData) -> None:
    """Persist WaveformData in a compact binary .peaks file."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    header = struct.pack("<4sHII", PEAKS_MAGIC, PEAKS_VERSION, int(wf.duration_ms), int(wf.bins))
    interleaved = np.column_stack(
        [
            np.clip(wf.mins * 32767.0, -32768, 32767).astype("<i2"),
            np.clip(wf.maxs * 32767.0, -32768, 32767).astype("<i2"),
        ]
    )
    tmp = cache_file.with_suffix(".peaks.tmp")
    with tmp.open("wb") as fh:
        fh.write(header)
        fh.write(interleaved.tobytes())
    tmp.replace(cache_file)


def load_peaks(cache_file: Path) -> WaveformData | None:
    """Load a cached binary .peaks file if valid."""
    if not cache_file.exists():
        return None
    raw = cache_file.read_bytes()
    header_size = struct.calcsize("<4sHII")
    if len(raw) < header_size:
        return None
    magic, version, duration_ms, bins = struct.unpack("<4sHII", raw[:header_size])
    if magic != PEAKS_MAGIC or version != PEAKS_VERSION or bins <= 0:
        return None
    arr = np.frombuffer(raw[header_size:], dtype="<i2")
    if arr.size < bins * 2:
        return None
    pairs = arr[: bins * 2].reshape(bins, 2).astype(np.float32) / 32767.0
    return WaveformData(duration_ms=duration_ms, bins=bins, mins=pairs[:, 0], maxs=pairs[:, 1])


def _downsample_pcm(samples: np.ndarray, sample_rate: int, target_bins: int) -> WaveformData:
    if samples.size == 0:
        return WaveformData(
            duration_ms=0,
            bins=target_bins,
            mins=np.zeros(target_bins, dtype=np.float32),
            maxs=np.zeros(target_bins, dtype=np.float32),
        )
    duration_ms = int(round((samples.size / max(1, sample_rate)) * 1000.0))
    norm = samples.astype(np.float32) / 32768.0
    bins = max(64, min(target_bins, norm.size))
    edges = np.linspace(0, norm.size, num=bins + 1, dtype=np.int64)
    mins = np.zeros(bins, dtype=np.float32)
    maxs = np.zeros(bins, dtype=np.float32)
    for i in range(bins):
        s, e = edges[i], edges[i + 1]
        if e <= s:
            e = min(norm.size, s + 1)
        chunk = norm[s:e]
        mins[i] = float(np.min(chunk))
        maxs[i] = float(np.max(chunk))
    return WaveformData(duration_ms=duration_ms, bins=bins, mins=mins, maxs=maxs)


def _extract_via_wave_stdlib(media_path: Path, target_bins: int) -> WaveformData | None:
    if media_path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(media_path), "rb") as wf:
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sr = wf.getframerate()
            n_frames = wf.getnframes()
            frames = wf.readframes(n_frames)
        if sampwidth == 2:
            arr = np.frombuffer(frames, dtype="<i2")
        elif sampwidth == 1:
            arr = (np.frombuffer(frames, dtype=np.uint8).astype(np.int16) - 128) * 256
        else:
            return None
        if n_channels > 1:
            arr = arr[: (arr.size // n_channels) * n_channels].reshape(-1, n_channels).mean(axis=1).astype(np.int16)
        return _downsample_pcm(arr, sr, target_bins)
    except (wave.Error, OSError, ValueError):
        return None


def extract_peaks(
    media_path: str | Path,
    project_root: str | Path | None = None,
    target_bins: int = DEFAULT_BINS,
) -> WaveformData:
    """Return cached .peaks or generate them via ffmpeg (or stdlib WAV fallback)."""
    src = Path(media_path)
    cache_file = peaks_cache_path(src, project_root)
    cached = load_peaks(cache_file)
    if cached is not None:
        return cached

    wf: WaveformData | None = None
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin and src.exists():
        try:
            proc = subprocess.run(
                [ffmpeg_bin, "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-f", "s16le", "-ar", "16000", "-"],
                capture_output=True,
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout:
                samples = np.frombuffer(proc.stdout, dtype="<i2")
                wf = _downsample_pcm(samples, 16000, target_bins)
        except (subprocess.SubprocessError, OSError):
            wf = None

    if wf is None and src.exists():
        wf = _extract_via_wave_stdlib(src, target_bins)

    if wf is None:
        wf = WaveformData(
            duration_ms=0,
            bins=target_bins,
            mins=np.zeros(target_bins, dtype=np.float32),
            maxs=np.zeros(target_bins, dtype=np.float32),
        )
    else:
        try:
            save_peaks(cache_file, wf)
        except OSError:
            pass
    return wf


def extract_peaks_async(
    media_path: str | Path,
    callback: Callable[[WaveformData], None],
    project_root: str | Path | None = None,
    target_bins: int = DEFAULT_BINS,
) -> threading.Thread:
    """Run peak extraction on a background thread without blocking the Qt UI."""

    def _job() -> None:
        data = extract_peaks(media_path, project_root=project_root, target_bins=target_bins)
        callback(data)

    t = threading.Thread(target=_job, name="ShowCue-PeaksWorker", daemon=True)
    t.start()
    return t
