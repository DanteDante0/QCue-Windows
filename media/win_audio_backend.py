"""Native Windows low-latency WASAPI audio playback & DSP backend using sounddevice + numpy + ffmpeg."""

from __future__ import annotations

import math
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

import numpy as np

try:
    import sounddevice as sd  # type: ignore

    SD_AVAILABLE = True
except ImportError:
    sd = None  # type: ignore
    SD_AVAILABLE = False

SAMPLE_RATE = 48000
CHANNELS = 2
_PCM_CACHE: dict[tuple[str, int, int], np.ndarray] = {}
_PCM_CACHE_LOCK = threading.Lock()
_MAX_CACHE_ITEMS = 24


def discover_wasapi_devices() -> list[tuple[str, str]]:
    """Return [(device_id, label), ...] preferring Windows WASAPI output devices."""
    devices: list[tuple[str, str]] = []
    if not SD_AVAILABLE:
        return devices
    try:
        hostapis = sd.query_hostapis()
        wasapi_idx = next(
            (i for i, h in enumerate(hostapis) if "WASAPI" in str(h.get("name", "")).upper()),
            None,
        )
        all_devs = sd.query_devices()
        seen: set[str] = set()
        for idx, dev in enumerate(all_devs):
            if int(dev.get("max_output_channels", 0)) <= 0:
                continue
            if wasapi_idx is not None and int(dev.get("hostapi", -1)) != wasapi_idx:
                continue
            name = str(dev.get("name", f"Output {idx}")).strip()
            dev_id = f"sd:{idx}"
            if dev_id not in seen:
                seen.add(dev_id)
                devices.append((dev_id, name))
        if not devices:
            for idx, dev in enumerate(all_devs):
                if int(dev.get("max_output_channels", 0)) <= 0:
                    continue
                name = str(dev.get("name", f"Output {idx}")).strip()
                devices.append((f"sd:{idx}", name))
    except Exception:
        pass
    return devices


def _resolve_sd_device(sink_device: str | None) -> int | None:
    if not SD_AVAILABLE or not sink_device or sink_device == "default":
        try:
            hostapis = sd.query_hostapis()
            wasapi_idx = next(
                (i for i, h in enumerate(hostapis) if "WASAPI" in str(h.get("name", "")).upper()),
                None,
            )
            if wasapi_idx is not None:
                default_out = hostapis[wasapi_idx].get("default_output_device", -1)
                if isinstance(default_out, int) and default_out >= 0:
                    return default_out
        except Exception:
            pass
        return None
    if sink_device.startswith("sd:"):
        try:
            return int(sink_device[3:])
        except ValueError:
            pass
    # Match by name (e.g. saved from QtMultimedia or another machine)
    target = sink_device.strip().lower()
    try:
        for idx, dev in enumerate(sd.query_devices()):
            if int(dev.get("max_output_channels", 0)) > 0:
                if str(dev.get("name", "")).strip().lower() == target:
                    return idx
    except Exception:
        pass
    return None


def decode_audio_to_pcm(path: Path, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Decode any audio/video file to stereo float32 PCM (N, 2) via ffmpeg, cached for instant re-triggers."""
    st = path.stat()
    key = (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    with _PCM_CACHE_LOCK:
        cached = _PCM_CACHE.get(key)
        if cached is not None:
            return cached

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required on PATH for native Windows audio decoding.")

    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ac",
            str(CHANNELS),
            "-ar",
            str(sample_rate),
            "pipe:1",
        ],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"No audio stream decoded").decode("utf-8", "ignore").strip()
        raise RuntimeError(err.splitlines()[-1] if err else "FFmpeg decode failed")

    raw = np.frombuffer(proc.stdout, dtype=np.float32)
    frames = len(raw) // CHANNELS
    pcm = np.ascontiguousarray(raw[: frames * CHANNELS].reshape((frames, CHANNELS)))

    with _PCM_CACHE_LOCK:
        if len(_PCM_CACHE) >= _MAX_CACHE_ITEMS:
            oldest = next(iter(_PCM_CACHE))
            _PCM_CACHE.pop(oldest, None)
        _PCM_CACHE[key] = pcm
    return pcm


class _BiquadFilter:
    """Lightweight RBJ Audio EQ Cookbook stereo biquad filter (pure numpy)."""

    def __init__(self, sr: float = SAMPLE_RATE) -> None:
        self._sr = float(sr)
        self.b0 = 1.0
        self.b1 = 0.0
        self.b2 = 0.0
        self.a1 = 0.0
        self.a2 = 0.0
        self.z1 = np.zeros(CHANNELS, dtype=np.float64)
        self.z2 = np.zeros(CHANNELS, dtype=np.float64)
        self.active = False

    def reset_state(self) -> None:
        self.z1.fill(0.0)
        self.z2.fill(0.0)

    def set_peaking(self, freq_hz: float, gain_db: float, q: float = 1.0) -> None:
        if abs(gain_db) < 0.05 or freq_hz <= 10.0 or freq_hz >= self._sr * 0.48:
            self.active = False
            return
        a = math.pow(10.0, gain_db / 40.0)
        w0 = 2.0 * math.pi * freq_hz / self._sr
        alpha = math.sin(w0) / (2.0 * max(0.1, q))
        cos_w0 = math.cos(w0)
        a0 = 1.0 + alpha / a
        self.b0 = (1.0 + alpha * a) / a0
        self.b1 = (-2.0 * cos_w0) / a0
        self.b2 = (1.0 - alpha * a) / a0
        self.a1 = (-2.0 * cos_w0) / a0
        self.a2 = (1.0 - alpha / a) / a0
        self.active = True

    def set_highpass(self, freq_hz: float, q: float = 0.7071) -> None:
        if freq_hz <= 15.0 or freq_hz >= self._sr * 0.48:
            self.active = False
            return
        w0 = 2.0 * math.pi * freq_hz / self._sr
        alpha = math.sin(w0) / (2.0 * max(0.1, q))
        cos_w0 = math.cos(w0)
        a0 = 1.0 + alpha
        self.b0 = ((1.0 + cos_w0) * 0.5) / a0
        self.b1 = (-(1.0 + cos_w0)) / a0
        self.b2 = ((1.0 + cos_w0) * 0.5) / a0
        self.a1 = (-2.0 * cos_w0) / a0
        self.a2 = (1.0 - alpha) / a0
        self.active = True

    def set_lowpass(self, freq_hz: float, q: float = 0.7071) -> None:
        if freq_hz <= 20.0 or freq_hz >= self._sr * 0.48:
            self.active = False
            return
        w0 = 2.0 * math.pi * freq_hz / self._sr
        alpha = math.sin(w0) / (2.0 * max(0.1, q))
        cos_w0 = math.cos(w0)
        a0 = 1.0 + alpha
        self.b0 = ((1.0 - cos_w0) * 0.5) / a0
        self.b1 = (1.0 - cos_w0) / a0
        self.b2 = ((1.0 - cos_w0) * 0.5) / a0
        self.a1 = (-2.0 * cos_w0) / a0
        self.a2 = (1.0 - alpha) / a0
        self.active = True

    def process(self, block: np.ndarray) -> np.ndarray:
        if not self.active or block.shape[0] == 0:
            return block
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        z1_0, z1_1 = float(self.z1[0]), float(self.z1[1])
        z2_0, z2_1 = float(self.z2[0]), float(self.z2[1])
        out = np.empty_like(block)
        # Direct Form II Transposed — fast and numerically stable
        for i in range(block.shape[0]):
            x0 = float(block[i, 0])
            y0 = b0 * x0 + z1_0
            z1_0 = b1 * x0 - a1 * y0 + z2_0
            z2_0 = b2 * x0 - a2 * y0
            out[i, 0] = y0

            x1 = float(block[i, 1])
            y1 = b0 * x1 + z1_1
            z1_1 = b1 * x1 - a1 * y1 + z2_1
            z2_1 = b2 * x1 - a2 * y1
            out[i, 1] = y1
        self.z1[0], self.z1[1] = z1_0, z1_1
        self.z2[0], self.z2[1] = z2_0, z2_1
        return out


class SoundDeviceCuePlayer:
    """Low-latency WASAPI audio cue player with sample-accurate seek, EQ, filters, delay, and stereo pan."""

    def __init__(
        self,
        resolved_path: Path,
        sink_device: str | None = None,
        fx: dict[str, Any] | None = None,
    ) -> None:
        self._device_idx = _resolve_sd_device(sink_device)
        try:
            dev_info = sd.query_devices(self._device_idx, "output")
            self._sr = int(round(float(dev_info.get("default_samplerate", SAMPLE_RATE))))
            if self._sr < 8000 or self._sr > 192000:
                self._sr = SAMPLE_RATE
        except Exception:
            self._sr = SAMPLE_RATE
        self._pcm = decode_audio_to_pcm(resolved_path, self._sr)
        self._total_frames = int(self._pcm.shape[0])
        self._lock = threading.Lock()
        self._pos: float = 0.0
        self._rate: float = 1.0
        self._gain: float = 1.0
        self._pan: float = 0.0
        self._playing: bool = False
        self._eos: bool = False
        self._disposed: bool = False

        # DSP state
        self._hpf = _BiquadFilter(self._sr)
        self._lpf = _BiquadFilter(self._sr)
        self._eq_filters: list[_BiquadFilter] = [_BiquadFilter(self._sr) for _ in range(10)]
        self._delay_enabled = False
        self._delay_samples = int(0.25 * self._sr)
        self._delay_fb = 0.3
        self._delay_mix = 0.2
        self._delay_buf = np.zeros((self._sr * 2, CHANNELS), dtype=np.float32)
        self._delay_idx = 0
        self._comp_enabled = False
        self._comp_thresh = 1.0
        self._comp_ratio = 4.0

        if fx:
            self.update_fx(fx)

        self._stream = sd.OutputStream(
            samplerate=self._sr,
            blocksize=1024,
            channels=CHANNELS,
            dtype="float32",
            device=self._device_idx,
            latency=0.04,
            callback=self._callback,
        )
        self._stream.start()

    def _callback(self, outdata: np.ndarray, frames: int, _time_info: Any, _status: Any) -> None:
        with self._lock:
            if not self._playing or self._eos or self._total_frames == 0:
                outdata.fill(0.0)
                return

            pos = self._pos
            rate = self._rate
            gain = self._gain
            pan = self._pan

            # Constant-power stereo pan (-1..+1)
            angle = (max(-1.0, min(1.0, pan)) + 1.0) * (math.pi * 0.25)
            l_gain = gain * math.cos(angle) * 1.41421356
            r_gain = gain * math.sin(angle) * 1.41421356

            if abs(rate - 1.0) < 1e-4:
                # Fast zero-interpolation slice path for normal 1.0x playback
                i_pos = int(pos)
                avail = max(0, self._total_frames - i_pos)
                n_copy = min(frames, avail)
                if n_copy == frames and not self._hpf.active and not self._lpf.active and not self._comp_enabled and not (self._delay_enabled and self._delay_mix > 0.0) and not any(eq.active for eq in self._eq_filters):
                    self._pos = float(i_pos + frames)
                    src = self._pcm[i_pos : i_pos + frames]
                    outdata[:, 0] = src[:, 0] * l_gain
                    outdata[:, 1] = src[:, 1] * r_gain
                    np.clip(outdata, -1.0, 1.0, out=outdata)
                    return
                block = np.zeros((frames, CHANNELS), dtype=np.float32)
                if n_copy > 0:
                    block[:n_copy] = self._pcm[i_pos : i_pos + n_copy]
                if n_copy < frames:
                    self._eos = True
                    self._playing = False
                self._pos = float(min(self._total_frames, i_pos + frames))
            else:
                idx_f = pos + np.arange(frames, dtype=np.float64) * rate
                valid = idx_f < (self._total_frames - 1)
                block = np.zeros((frames, CHANNELS), dtype=np.float32)
                n_valid = int(np.count_nonzero(valid))
                if n_valid > 0:
                    iv = idx_f[:n_valid]
                    i0 = iv.astype(np.int64)
                    frac = (iv - i0).astype(np.float32)[:, None]
                    block[:n_valid] = self._pcm[i0] * (1.0 - frac) + self._pcm[i0 + 1] * frac
                if n_valid < frames:
                    self._eos = True
                    self._playing = False
                self._pos = min(float(self._total_frames), pos + frames * rate)

            # Apply lightweight DSP if enabled
            if self._hpf.active:
                block = self._hpf.process(block)
            if self._lpf.active:
                block = self._lpf.process(block)
            for eq in self._eq_filters:
                if eq.active:
                    block = eq.process(block)

            if self._comp_enabled:
                peak = np.max(np.abs(block), axis=1, keepdims=True)
                over = peak > self._comp_thresh
                if np.any(over):
                    ratio = max(1.0, self._comp_ratio)
                    target = self._comp_thresh + (peak - self._comp_thresh) / ratio
                    comp_gain = np.where(over, target / np.maximum(peak, 1e-6), 1.0).astype(np.float32)
                    block *= comp_gain

            if self._delay_enabled and self._delay_mix > 0.0:
                buf = self._delay_buf
                blen = buf.shape[0]
                d_len = max(1, min(blen - 1, self._delay_samples))
                d_idx = self._delay_idx
                fb = self._delay_fb
                mix = self._delay_mix
                for i in range(frames):
                    r_idx = (d_idx - d_len) % blen
                    delayed0 = float(buf[r_idx, 0])
                    delayed1 = float(buf[r_idx, 1])
                    in0 = float(block[i, 0])
                    in1 = float(block[i, 1])
                    buf[d_idx, 0] = in0 + delayed0 * fb
                    buf[d_idx, 1] = in1 + delayed1 * fb
                    block[i, 0] = in0 * (1.0 - mix) + delayed0 * mix
                    block[i, 1] = in1 * (1.0 - mix) + delayed1 * mix
                    d_idx = (d_idx + 1) % blen
                self._delay_idx = d_idx

            block[:, 0] *= l_gain
            block[:, 1] *= r_gain
            # Safety soft clip to prevent digital harshness on stacked cues
            np.clip(block, -1.0, 1.0, out=outdata)

    def update_fx(self, fx: dict[str, Any] | None) -> None:
        fx = fx or {}
        with self._lock:
            hpf = fx.get("hpf") or {}
            if hpf.get("enabled"):
                self._hpf.set_highpass(float(hpf.get("freq_hz", 150.0)))
            else:
                self._hpf.active = False

            lpf = fx.get("lpf") or {}
            if lpf.get("enabled"):
                self._lpf.set_lowpass(float(lpf.get("freq_hz", 6000.0)))
            else:
                self._lpf.active = False

            eq_on = bool(fx.get("eq_enabled", True))
            bands = list(fx.get("eq_bands") or [])
            for i, flt in enumerate(self._eq_filters):
                if eq_on and i < len(bands):
                    b = bands[i]
                    freq = float(b.get("freq_hz", b.get("freq", 1000.0)))
                    gain = float(b.get("gain_db", b.get("gain", 0.0)))
                    bw = float(b.get("bandwidth", b.get("q", 1.0)))
                    flt.set_peaking(freq, gain, max(0.25, bw))
                else:
                    flt.active = False

            delay = fx.get("delay") or {}
            self._delay_enabled = bool(delay.get("enabled"))
            self._delay_samples = int(max(1.0, float(delay.get("delay_ms", 250.0))) * 0.001 * self._sr)
            self._delay_fb = max(0.0, min(0.95, float(delay.get("feedback", 0.3))))
            self._delay_mix = max(0.0, min(1.0, float(delay.get("mix", 0.2))))

            comp = fx.get("compressor") or {}
            self._comp_enabled = bool(comp.get("enabled"))
            thresh_db = float(comp.get("threshold_db", -12.0))
            self._comp_thresh = math.pow(10.0, thresh_db / 20.0)
            self._comp_ratio = max(1.0, float(comp.get("ratio", 4.0)))

    def set_volume(self, linear_gain: float) -> None:
        with self._lock:
            self._gain = max(0.0, min(4.0, float(linear_gain)))

    def set_pan(self, pan: float) -> None:
        with self._lock:
            self._pan = max(-1.0, min(1.0, float(pan)))

    def set_rate(self, rate: float) -> None:
        with self._lock:
            self._rate = max(0.1, min(4.0, float(rate)))

    def seek_ms(self, pos_ms: float) -> None:
        target = max(0.0, min(float(self._total_frames - 1), float(pos_ms) * 0.001 * self._sr))
        with self._lock:
            self._pos = target
            self._eos = False

    def play(self) -> None:
        with self._lock:
            self._eos = False
            self._playing = True

    def pause(self) -> None:
        with self._lock:
            self._playing = False

    def stop(self) -> None:
        with self._lock:
            self._playing = False

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        with self._lock:
            self._playing = False
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass

    def is_end_of_media(self) -> bool:
        with self._lock:
            return self._eos

    def position_ms(self) -> float:
        with self._lock:
            return (self._pos / self._sr) * 1000.0
