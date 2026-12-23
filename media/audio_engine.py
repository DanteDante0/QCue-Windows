"""GStreamer audio DSP pipeline builder, dynamic bypass, logical bus routing, and 50Hz envelopes."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from core.artnet import smoothstep
from core.show_model import AudioCue, FadeCurve, MediaCue, Show, VideoCue, resolve_media_path

os.environ.setdefault("GST_DEBUG", "1")
try:
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst  # type: ignore

    Gst.init(None)
    Gst.debug_set_default_threshold(Gst.DebugLevel.ERROR)
    GST_AVAILABLE = True
except (ImportError, ValueError):
    Gst = None  # type: ignore
    GST_AVAILABLE = False

SD_AUDIO_AVAILABLE = False
SoundDeviceCuePlayer = None  # type: ignore
discover_wasapi_devices = None  # type: ignore
if not GST_AVAILABLE:
    try:
        from media.win_audio_backend import (
            SD_AVAILABLE as _SD_OK,
            SoundDeviceCuePlayer as _SDPlayer,
            discover_wasapi_devices as _sd_discover,
        )

        if _SD_OK:
            SD_AUDIO_AVAILABLE = True
            SoundDeviceCuePlayer = _SDPlayer
            discover_wasapi_devices = _sd_discover
    except ImportError:
        SD_AUDIO_AVAILABLE = False

QT_AUDIO_AVAILABLE = False
QMediaPlayer = None  # type: ignore
QAudioOutput = None  # type: ignore
QMediaDevices = None  # type: ignore
QUrl = None  # type: ignore
if not GST_AVAILABLE:
    try:
        from PySide6.QtCore import QUrl  # type: ignore
        from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer  # type: ignore

        QT_AUDIO_AVAILABLE = True
    except ImportError:
        QT_AUDIO_AVAILABLE = False


class _QtAudioPlayerWrapper:
    """Native Qt Multimedia (Windows Media Foundation / FFmpeg) audio fallback when GStreamer is unavailable."""

    def __init__(self, resolved_path: Path, sink_device: str | None = None) -> None:
        self._pending_seek_ms: int | None = None
        self.output = QAudioOutput()
        if sink_device and sink_device != "default":
            for dev in QMediaDevices.audioOutputs():
                dev_id = bytes(dev.id()).decode("utf-8", "ignore")
                if dev_id == sink_device or dev.description() == sink_device:
                    self.output.setDevice(dev)
                    break
        self.player = QMediaPlayer()
        self.player.setAudioOutput(self.output)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.player.setSource(QUrl.fromLocalFile(str(resolved_path)))

    def _is_ready(self) -> bool:
        return self.player.mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.EndOfMedia,
        )

    def _on_media_status_changed(self, status: Any) -> None:
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ) and self._pending_seek_ms is not None:
            target = self._pending_seek_ms
            self._pending_seek_ms = None
            self.player.setPosition(target)

    def set_volume(self, linear_gain: float) -> None:
        # QAudioOutput uses linear 0.0..1.0 volume scale
        self.output.setVolume(max(0.0, min(1.0, float(linear_gain))))

    def set_rate(self, rate: float) -> None:
        r = max(0.1, float(rate))
        if abs(self.player.playbackRate() - r) > 1e-4:
            self.player.setPlaybackRate(r)

    def seek_ms(self, pos_ms: float) -> None:
        target = max(0, int(round(pos_ms)))
        if self._is_ready():
            self._pending_seek_ms = None
            self.player.setPosition(target)
        else:
            # Queue seek until QMediaPlayer finishes loading so it isn't silently dropped
            self._pending_seek_ms = target

    def play(self) -> None:
        if self._pending_seek_ms is not None and self._is_ready():
            target = self._pending_seek_ms
            self._pending_seek_ms = None
            self.player.setPosition(target)
        self.player.play()

    def pause(self) -> None:
        self.player.pause()

    def stop(self) -> None:
        self.player.stop()

    def dispose(self) -> None:
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except Exception:
            pass

    def is_end_of_media(self) -> bool:
        return self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia


def db_to_linear(db_value: float) -> float:
    """Convert decibels to linear GStreamer volume gain (<= -60 dB maps to silence)."""
    if db_value <= -60.0:
        return 0.0
    return math.pow(10.0, float(db_value) / 20.0)


def linear_to_db(gain: float) -> float:
    """Convert linear gain to decibels clamped to [-60.0, +12.0]."""
    if gain <= 1e-4:
        return -60.0
    return max(-60.0, min(12.0, 20.0 * math.log10(gain)))


def compute_loop_crossfade_gain(
    pos_ms: float,
    start_ms: float,
    end_ms: float,
    xfade_ms: float,
    fade_in_ms: float = 0.0,
    is_outgoing_tail: bool = False,
) -> float:
    """Equal-power crossfade gain (0.0..1.0) for overlapping loop head/tail."""
    if is_outgoing_tail:
        if xfade_ms <= 0.0:
            return 0.0
        rem = max(0.0, end_ms - pos_ms)
        frac = max(0.0, min(1.0, rem / xfade_ms))
        return math.sin(frac * math.pi * 0.5)
    if fade_in_ms > 0.0 and pos_ms < start_ms + fade_in_ms:
        frac = max(0.0, min(1.0, (pos_ms - start_ms) / max(1.0, fade_in_ms)))
        return math.sin(frac * math.pi * 0.5)
    return 1.0


def interpolate_volume_db(
    volume_points: list[dict[str, Any]],
    pos_ms: float,
    default_db: float = 0.0,
) -> float:
    """Evaluate volume (dB) at pos_ms along volume_points with linear or s_curve easing."""
    if not volume_points:
        return default_db
    pts = sorted(volume_points, key=lambda p: float(p.get("time_ms", 0)))
    if pos_ms <= float(pts[0].get("time_ms", 0)):
        return float(pts[0].get("db_value", default_db))
    if pos_ms >= float(pts[-1].get("time_ms", 0)):
        return float(pts[-1].get("db_value", default_db))

    for i in range(len(pts) - 1):
        t0 = float(pts[i].get("time_ms", 0))
        t1 = float(pts[i + 1].get("time_ms", 0))
        if t0 <= pos_ms <= t1:
            d0 = float(pts[i].get("db_value", default_db))
            d1 = float(pts[i + 1].get("db_value", default_db))
            if t1 <= t0:
                return d1
            p = (pos_ms - t0) / (t1 - t0)
            if pts[i + 1].get("curve") == FadeCurve.S_CURVE.value:
                p = smoothstep(p)
            return d0 + (d1 - d0) * p
    return default_db


def interpolate_pan(
    pan_points: list[dict[str, Any]],
    pos_ms: float,
    default_pan: float = 0.0,
) -> float:
    """Evaluate stereo panorama (-1.0 Left .. 0.0 Center .. +1.0 Right) at pos_ms."""
    if not pan_points:
        return max(-1.0, min(1.0, default_pan))
    pts = sorted(pan_points, key=lambda p: float(p.get("time_ms", 0)))
    if pos_ms <= float(pts[0].get("time_ms", 0)):
        return max(-1.0, min(1.0, float(pts[0].get("pan", default_pan))))
    if pos_ms >= float(pts[-1].get("time_ms", 0)):
        return max(-1.0, min(1.0, float(pts[-1].get("pan", default_pan))))

    for i in range(len(pts) - 1):
        t0 = float(pts[i].get("time_ms", 0))
        t1 = float(pts[i + 1].get("time_ms", 0))
        if t0 <= pos_ms <= t1:
            p0 = float(pts[i].get("pan", default_pan))
            p1 = float(pts[i + 1].get("pan", default_pan))
            if t1 <= t0:
                return max(-1.0, min(1.0, p1))
            frac = (pos_ms - t0) / (t1 - t0)
            if pts[i + 1].get("curve") == FadeCurve.S_CURVE.value:
                frac = smoothstep(frac)
            return max(-1.0, min(1.0, p0 + (p1 - p0) * frac))
    return max(-1.0, min(1.0, default_pan))


def discover_audio_output_devices() -> list[tuple[str, str]]:
    """Return [(device_id, display_label), ...] for attached audio/USB/mixer sinks without ALSA probe noise."""
    devices: list[tuple[str, str]] = [("default", "System Default Output")]
    seen: set[str] = {"default"}

    pactl_bin = shutil.which("pactl")
    if pactl_bin:
        try:
            proc = subprocess.run(
                [pactl_bin, "-f", "json", "list", "sinks"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                for s in json.loads(proc.stdout):
                    name = str(s.get("name", ""))
                    desc = str(s.get("description") or name)
                    if name and name not in seen:
                        seen.add(name)
                        devices.append((name, desc))
                return devices
        except Exception:
            pass

    if GST_AVAILABLE:
        try:
            mon = Gst.DeviceMonitor.new()
            mon.add_filter("Audio/Sink", None)
            if mon.start():
                for dev in mon.get_devices():
                    props = dev.get_properties()
                    dname = dev.get_display_name() or "Audio Sink"
                    node_id = None
                    if props is not None:
                        node_id = (
                            props.get_string("node.name")
                            or props.get_string("unique-id")
                            or props.get_string("device.id")
                            or props.get_string("object.id")
                        )
                        if not node_id and props.has_field("device.id"):
                            val = props.get_value("device.id")
                            if val is not None:
                                node_id = str(val)
                    if node_id and node_id not in seen:
                        seen.add(node_id)
                        devices.append((node_id, dname))
                mon.stop()
        except Exception:
            pass

    if SD_AUDIO_AVAILABLE and discover_wasapi_devices is not None:
        try:
            for dev_id, desc in discover_wasapi_devices():
                if dev_id and dev_id not in seen:
                    seen.add(dev_id)
                    devices.append((dev_id, desc))
            if len(devices) > 1:
                return devices
        except Exception:
            pass

    if QT_AUDIO_AVAILABLE:
        try:
            for dev in QMediaDevices.audioOutputs():
                dev_id = bytes(dev.id()).decode("utf-8", "ignore")
                desc = dev.description() or dev_id
                if dev_id and dev_id not in seen:
                    seen.add(dev_id)
                    devices.append((dev_id, desc))
        except Exception:
            pass

    return devices


def _sink_fragment(
    sink_device: str | None,
    audition: bool,
    delay_ms: int = 0,
    sink_name: str | None = None,
) -> str:
    extra: list[str] = []
    if sink_name:
        extra.append(f"name={sink_name}")
    if delay_ms > 0:
        extra.append(f"ts-offset={int(delay_ms) * 1_000_000}")
    suffix = (" " + " ".join(extra)) if extra else ""
    ll_extra = extra + ["buffer-time=40000", "latency-time=10000"]
    ll_suffix = " " + " ".join(ll_extra)

    if audition and (not sink_device or sink_device == "default"):
        return f"autoaudiosink{suffix}"
    if GST_AVAILABLE:
        # Prefer pulsesink (PipeWire-Pulse) to avoid gstpipewirepool buffer-pool segfaults
        if Gst.ElementFactory.find("pulsesink"):
            if sink_device and sink_device != "default":
                escaped_dev = str(sink_device).replace('"', '\\"')
                return f'pulsesink device="{escaped_dev}"{ll_suffix}'
            return f"pulsesink{ll_suffix}"
        if Gst.ElementFactory.find("pipewiresink"):
            if sink_device and sink_device != "default":
                escaped_dev = str(sink_device).replace('"', '\\"')
                return f'pipewiresink target-object="{escaped_dev}"{suffix}'
            return f"pipewiresink{suffix}"
        if Gst.ElementFactory.find("osxaudiosink"):
            if sink_device and sink_device != "default":
                dev_str = str(sink_device).strip()
                if dev_str.isdigit():
                    return f"osxaudiosink device={int(dev_str)}{ll_suffix}"
                escaped_dev = dev_str.replace('"', '\\"')
                return f'osxaudiosink unique-id="{escaped_dev}"{ll_suffix}'
            return f"osxaudiosink{ll_suffix}"
        if Gst.ElementFactory.find("wasapisink"):
            if sink_device and sink_device != "default":
                escaped_dev = str(sink_device).replace('"', '\\"')
                return f'wasapisink device="{escaped_dev}"{ll_suffix}'
            return f"wasapisink{ll_suffix}"
        if Gst.ElementFactory.find("directsoundsink"):
            if sink_device and sink_device != "default":
                escaped_dev = str(sink_device).replace('"', '\\"')
                return f'directsoundsink device="{escaped_dev}"{ll_suffix}'
            return f"directsoundsink{ll_suffix}"
    return f"autoaudiosink{suffix}"


def _bus_delay_ms(bus_delays: dict[str, dict[str, Any]] | None, bus_name: str) -> int:
    if not bus_delays:
        return 0
    cfg = bus_delays.get(bus_name) or {}
    if not cfg.get("enabled"):
        return 0
    return max(0, int(cfg.get("delay_ms", 0) or 0))


def build_gst_pipeline_string(
    cue: AudioCue,
    media_path: str | Path,
    sink_device: str | None = None,
    audition: bool = False,
    bus_devices: dict[str, str] | None = None,
    bus_delays: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Build a GStreamer launch string with dynamic DSP bypass, audiopanorama, and tee mix sends."""
    escaped = str(media_path).replace('"', '\\"')
    parts = [
        f'filesrc location="{escaped}"',
        "decodebin",
        "audio/x-raw",
        "audioconvert",
        "audioresample",
        "audio/x-raw,format=F32LE,channels=2",
    ]
    fx = cue.fx or {}

    # Always include cue_pitch when the GStreamer pitch plugin (soundtouch) is available;
    # otherwise fall back to scaletempo (with Gst.Pipeline.seek rate) when preserve_pitch is enabled.
    if not GST_AVAILABLE or Gst.ElementFactory.find("pitch"):
        pitch_semi = float(fx.get("pitch_semitones", 0.0))
        rate = max(0.1, float(cue.playback_rate or 1.0))
        pitch_ratio = math.pow(2.0, pitch_semi / 12.0)
        if cue.preserve_pitch:
            parts.append(f"pitch name=cue_pitch pitch={pitch_ratio:.4f} tempo={rate:.4f} rate=1.0000")
        else:
            parts.append(f"pitch name=cue_pitch pitch={pitch_ratio:.4f} tempo=1.0000 rate={rate:.4f}")
    elif cue.preserve_pitch and Gst.ElementFactory.find("scaletempo"):
        parts.append("scaletempo name=cue_scaletempo")

    # Always include HPF, LPF, 5-band Parametric EQ, and Compressor+Makeup so live edits always work
    hpf = fx.get("hpf") or {}
    hpf_cutoff = float(hpf.get("freq_hz", 35.0)) if hpf.get("enabled") else 5.0
    parts.append(f"audiocheblimit name=cue_hpf mode=high-pass cutoff={hpf_cutoff:.1f}")

    lpf = fx.get("lpf") or {}
    lpf_cutoff = float(lpf.get("freq_hz", 20000.0)) if lpf.get("enabled") else 22000.0
    parts.append(f"audiocheblimit name=cue_lpf mode=low-pass cutoff={lpf_cutoff:.1f}")

    eq_bands = fx.get("eq_bands") or []
    parts.append(f"equalizer-nbands num-bands={max(5, len(eq_bands))} name=cue_eq")

    # Delay / Echo (pre-allocate max-delay=2s ring buffer so live enable/disable & delay time changes work)
    delay = fx.get("delay") or {}
    if delay.get("enabled"):
        delay_ns = int(max(1, float(delay.get("delay_ms", 250))) * 1_000_000)
        fb = max(0.0, min(0.95, float(delay.get("feedback", 0.3))))
        mix = max(0.0, min(1.0, float(delay.get("mix", 0.2))))
    else:
        delay_ns = 1_000_000
        fb = 0.0
        mix = 0.0
    parts.append(
        f"audioecho name=cue_delay max-delay=2000000000 delay={delay_ns} "
        f"intensity={mix:.3f} feedback={fb:.3f}"
    )

    # Reverb (always present so live enable/disable works without rebuilding pipeline)
    reverb = fx.get("reverb") or {}
    if reverb.get("enabled"):
        room = max(0.0, min(1.0, float(reverb.get("room_size", 0.5))))
        damp = max(0.0, min(1.0, float(reverb.get("damping", 0.5))))
        wet = max(0.0, min(1.0, float(reverb.get("wet_dry", 0.3))))
    else:
        room = 0.5
        damp = 0.5
        wet = 0.0
    parts.append(f"freeverb name=cue_reverb room-size={room:.3f} damping={damp:.3f} level={wet:.3f}")

    init_pan = interpolate_pan(cue.pan_points, float(cue.start_time_ms))
    parts.append(f"audiopanorama name=cue_pan method=psychoacoustic panorama={init_pan:.4f}")
    parts.append("volume name=cue_vol volume=1.0")
    parts.append("volume name=cue_vol2 volume=1.0")

    # Adobe Audition-style True Peak Limiter at END of chain: Input Boost -> Envelope Brickwall Limiter
    comp = fx.get("compressor") or {}
    if comp.get("enabled"):
        makeup = max(1.0, min(16.0, db_to_linear(float(comp.get("makeup_db", 0.0)))))
    else:
        makeup = 1.0
    parts.append(f"volume name=cue_comp_gain volume={makeup:.4f}")
    parts.append("identity name=cue_limiter")

    primary_bus = getattr(cue, "output_bus", "Main L/R") or "Main L/R"
    all_sends = list(cue.mix_sends or [])
    primary_entry = next((s for s in all_sends if str(s.get("bus", "")) == primary_bus), None)
    primary_enabled = True if primary_entry is None else bool(primary_entry.get("enabled", True))
    primary_gain = (
        db_to_linear(float(primary_entry.get("gain_db", 0.0)))
        if primary_entry is not None
        else 1.0
    )
    enabled_sends = [
        s for s in all_sends if s.get("enabled") and str(s.get("bus", "")) != primary_bus
    ]
    primary_delay = 0 if audition else _bus_delay_ms(bus_delays, primary_bus)
    main_sink = _sink_fragment(sink_device, audition, delay_ms=primary_delay, sink_name="cue_main_sink")

    if audition:
        parts.append("audioconvert")
        parts.append("audioresample")
        parts.append(main_sink)
        return " ! ".join(parts)

    if not enabled_sends:
        if not primary_enabled:
            parts.append("fakesink")
            return " ! ".join(parts)
        parts.append(f"volume name=cue_main_send volume={primary_gain:.4f}")
        parts.append("audioconvert")
        parts.append("audioresample")
        parts.append(main_sink)
        return " ! ".join(parts)

    # Multi-bus tee routing for active mix sends
    base_chain = " ! ".join(parts) + " ! tee name=cue_tee"
    branches: list[str] = []
    if primary_enabled:
        branches.append(
            f"cue_tee. ! queue max-size-time=3000000000 ! volume name=cue_main_send volume={primary_gain:.4f} ! audioconvert ! audioresample ! {main_sink}"
        )
    bus_map = bus_devices or {}
    for idx, send in enumerate(enabled_sends):
        bname = str(send.get("bus", ""))
        gain = db_to_linear(float(send.get("gain_db", 0.0)))
        s_delay = _bus_delay_ms(bus_delays, bname)
        s_sink = _sink_fragment(bus_map.get(bname), False, delay_ms=s_delay, sink_name=f"cue_send_sink_{idx}")
        branches.append(
            f"cue_tee. ! queue max-size-time=3000000000 ! volume name=cue_send_{idx} volume={gain:.4f} ! audioconvert ! audioresample ! {s_sink}"
        )
    return base_chain + " " + " ".join(branches)


@dataclass
class _AudioFade:
    start_ns: int
    duration_ms: int
    curve: str
    start_db: float
    target_db: float
    stop_when_done: bool = False
    start_pan: float | None = None
    target_pan: float | None = None
    start_sends: dict[str, float] = field(default_factory=dict)
    target_sends: dict[str, float] = field(default_factory=dict)


@dataclass
class _AudioPipelineHandle:
    cue: AudioCue
    pipeline_str: str
    pipeline: Any = None
    vol_elem: Any = None
    vol2_elem: Any = None
    pan_elem: Any = None
    qt_player: Any = None
    state: str = "LOADED"  # LOADED | PLAYING | PAUSED | STOPPED
    audition: bool = False
    started_ns: int = 0
    paused_pos_ms: float = 0.0
    pending_seek_ms: float | None = None
    pre_seek_ms: float | None = None
    pre_seek_rate: float | None = None
    current_db: float = 0.0
    current_pan: float = 0.0
    devamp_armed: bool = False
    active_fade: _AudioFade | None = None
    fade_hold_db: float | None = None
    loops_completed: int = 0
    xfade_fadein_ms: float = 0.0
    xfade_out_end_ms: float = 0.0
    xfade_out_ms: float = 0.0
    xfade_gain: float = 1.0
    fade_env: float = 1.0
    last_rate: float = 1.0
    limiter_env_gain: float = 1.0
    slice_counts: dict[int, int] = field(default_factory=dict)
    last_slice_pos_ms: float = 0.0


class AudioEngine:
    """Manages per-cue GStreamer audio pipelines, 50Hz envelopes, FadeCue, and Devamp."""

    def __init__(self, show: Show | None = None) -> None:
        self._show = show
        self._project_root: Path | None = None
        self._handles: dict[str, _AudioPipelineHandle] = {}
        self._xfade_tails: list[_AudioPipelineHandle] = []
        self._panic_tails: list[_AudioPipelineHandle] = []
        self._lock = threading.RLock()
        self._master_scale: float = 1.0
        self._stage_muted: bool = False
        self._panic_active: bool = False
        self._panic_start_ns: int = 0
        self._panic_duration_ms: int = 1500
        self._on_eos: Callable[[str], None] | None = None
        self._on_error: Callable[[str, str], None] | None = None

    def configure(self, show: Show, project_root: str | Path | None = None) -> None:
        with self._lock:
            self._show = show
            self._project_root = Path(project_root) if project_root else None

    def set_callbacks(
        self,
        on_eos: Callable[[str], None] | None = None,
        on_error: Callable[[str, str], None] | None = None,
    ) -> None:
        self._on_eos = on_eos
        self._on_error = on_error

    def set_stage_muted(self, muted: bool) -> None:
        with self._lock:
            self._stage_muted = bool(muted)
            self._apply_all_gains()

    def load_cue(self, cue: AudioCue, audition: bool = False) -> bool:
        """Pre-roll an AudioCue GStreamer pipeline into PAUSED state for <5ms GO."""
        resolved = resolve_media_path(cue.file_path, self._project_root)
        if resolved is None:
            return False

        bus_map = self._show.settings.audio_buses if self._show is not None else {}
        bus_delays = self._show.settings.audio_bus_delays if self._show is not None else {}
        aud_dev = self._show.settings.audition_audio_device if self._show is not None else "default"
        sink_dev = aud_dev if audition else bus_map.get(cue.output_bus)

        p_str = build_gst_pipeline_string(
            cue, resolved, sink_device=sink_dev, audition=audition, bus_devices=bus_map, bus_delays=bus_delays
        )
        handle = _AudioPipelineHandle(cue=cue, pipeline_str=p_str, audition=audition)

        if GST_AVAILABLE and resolved.exists():
            try:
                pipeline = Gst.parse_launch(p_str)
                self._apply_eq_bands(pipeline, cue)
                pipeline.set_state(Gst.State.PAUSED)
                handle.pipeline = pipeline
                handle.vol_elem = pipeline.get_by_name("cue_vol")
                handle.vol2_elem = pipeline.get_by_name("cue_vol2")
                handle.pan_elem = pipeline.get_by_name("cue_pan")
                self._attach_limiter_probe(pipeline, handle)
                start_ms = max(0.0, float(cue.start_time_ms or 0.0))
                rate = max(0.1, float(cue.playback_rate or 1.0))
                has_pitch_el = pipeline.get_by_name("cue_pitch") is not None
                if start_ms > 0 or (not has_pitch_el and abs(rate - 1.0) > 1e-4):
                    ret, cur_st, _pend = pipeline.get_state(150 * Gst.MSECOND)
                    if cur_st in (Gst.State.PLAYING, Gst.State.PAUSED) and ret != Gst.StateChangeReturn.FAILURE:
                        self._seek_pipeline(pipeline, start_ms, rate)
                        handle.pre_seek_ms = start_ms
                        handle.pre_seek_rate = rate
            except Exception as exc:
                if self._on_error:
                    self._on_error(cue.id, str(exc))
                return False
        elif SD_AUDIO_AVAILABLE and SoundDeviceCuePlayer is not None and resolved.exists():
            try:
                handle.qt_player = SoundDeviceCuePlayer(
                    resolved,
                    sink_device=sink_dev,
                    fx=getattr(cue, "fx", None),
                )
                start_ms = max(0.0, float(cue.start_time_ms or 0.0))
                rate = max(0.1, float(cue.playback_rate or 1.0))
                handle.qt_player.set_rate(rate)
                if start_ms > 0:
                    handle.qt_player.seek_ms(start_ms)
                    handle.pre_seek_ms = start_ms
                    handle.pre_seek_rate = rate
            except Exception as exc:
                if self._on_error:
                    self._on_error(cue.id, str(exc))
                return False
        elif QT_AUDIO_AVAILABLE and resolved.exists():
            try:
                handle.qt_player = _QtAudioPlayerWrapper(resolved, sink_device=sink_dev)
                start_ms = max(0.0, float(cue.start_time_ms or 0.0))
                rate = max(0.1, float(cue.playback_rate or 1.0))
                handle.qt_player.set_rate(rate)
                if start_ms > 0:
                    handle.qt_player.seek_ms(start_ms)
                    handle.pre_seek_ms = start_ms
                    handle.pre_seek_rate = rate
            except Exception as exc:
                if self._on_error:
                    self._on_error(cue.id, str(exc))
                return False

        prev_pipeline = None
        prev_qt = None
        with self._lock:
            prev = self._handles.pop(cue.id, None)
            if prev:
                if prev.pipeline is not None:
                    prev_pipeline = prev.pipeline
                if prev.qt_player is not None:
                    prev_qt = prev.qt_player
            self._handles[cue.id] = handle
        if prev_pipeline is not None and GST_AVAILABLE:
            prev_pipeline.set_state(Gst.State.NULL)
        if prev_qt is not None:
            prev_qt.dispose()
        return True

    def start_cue(
        self,
        cue: AudioCue,
        audition: bool = False,
        start_offset_ms: int = 0,
        _is_loop_restart: bool = False,
        _now_ns: int | None = None,
    ) -> bool:
        """Transition pre-rolled AudioCue to PLAYING (or load + play)."""
        now_clock = time.monotonic_ns() if _now_ns is None else _now_ns
        with self._lock:
            self._panic_active = False
            self._master_scale = 1.0
            handle = self._handles.get(cue.id)
            prev_pending = handle.pending_seek_ms if handle else None
            resolved = resolve_media_path(cue.file_path, self._project_root)
            expected_p_str: str | None = None
            if resolved is not None:
                bus_map = self._show.settings.audio_buses if self._show is not None else {}
                bus_delays = self._show.settings.audio_bus_delays if self._show is not None else {}
                aud_dev = self._show.settings.audition_audio_device if self._show is not None else "default"
                sink_dev = aud_dev if audition else bus_map.get(cue.output_bus)
                expected_p_str = build_gst_pipeline_string(
                    cue, resolved, sink_device=sink_dev, audition=audition, bus_devices=bus_map, bus_delays=bus_delays
                )
            if (
                handle is None
                or handle.audition != audition
                or (GST_AVAILABLE and handle.pipeline is None)
                or (not GST_AVAILABLE and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE) and handle.qt_player is None)
                or (expected_p_str is not None and handle.pipeline_str != expected_p_str)
            ):
                if not self.load_cue(cue, audition=audition):
                    return False
                handle = self._handles[cue.id]
                if prev_pending is not None:
                    handle.pending_seek_ms = prev_pending

            if not _is_loop_restart:
                handle.loops_completed = 0
                handle.xfade_fadein_ms = 0.0
                handle.xfade_gain = 1.0
            start_ms = max(float(cue.start_time_ms), float(start_offset_ms))
            if handle.pending_seek_ms is not None and start_offset_ms == 0 and not _is_loop_restart:
                start_ms = max(float(cue.start_time_ms), float(handle.pending_seek_ms))
                handle.pending_seek_ms = None
            handle.paused_pos_ms = start_ms
            handle.last_rate = max(0.1, float(cue.playback_rate or 1.0))
            handle.started_ns = now_clock - int((start_ms / handle.last_rate) * 1_000_000)
            handle.state = "PLAYING"
            handle.devamp_armed = False
            handle.active_fade = None
            handle.fade_hold_db = None
            fi_ms = int(getattr(cue, "fade_in_ms", 0) or 0)
            handle.fade_env = 0.0 if (fi_ms > 0 and start_ms <= float(cue.start_time_ms) + 1.0 and not _is_loop_restart) else 1.0
            handle.slice_counts.clear()
            handle.last_slice_pos_ms = start_ms
            handle.current_db = float(getattr(cue, "gain_db", 0.0)) + interpolate_volume_db(cue.volume_points, start_ms)
            handle.current_pan = interpolate_pan(cue.pan_points, start_ms)

            if handle.pipeline is not None and GST_AVAILABLE:
                self._apply_handle_gain(handle)
                self._apply_handle_pan(handle)
                has_pitch_el = handle.pipeline.get_by_name("cue_pitch") is not None
                needs_seek = start_ms > 0 or (not has_pitch_el and abs(handle.last_rate - 1.0) > 1e-4)
                already_preseeked = (
                    handle.pre_seek_ms is not None
                    and handle.pre_seek_rate is not None
                    and abs(handle.pre_seek_ms - start_ms) <= 1.0
                    and abs(handle.pre_seek_rate - handle.last_rate) <= 1e-4
                )
                handle.pre_seek_ms = None
                handle.pre_seek_rate = None
                if needs_seek and not already_preseeked:
                    ret, cur_st, _pend = handle.pipeline.get_state(50 * Gst.MSECOND)
                    if cur_st in (Gst.State.PLAYING, Gst.State.PAUSED) and ret != Gst.StateChangeReturn.FAILURE:
                        self._seek_pipeline(handle.pipeline, start_ms, handle.last_rate)
                handle.pipeline.set_state(Gst.State.PLAYING)
            elif handle.qt_player is not None and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE):
                self._apply_handle_gain(handle)
                self._apply_handle_pan(handle)
                handle.qt_player.set_rate(handle.last_rate)
                handle.pre_seek_ms = None
                handle.pre_seek_rate = None
                # Always apply start_ms (deferred automatically until LoadedMedia if still loading)
                handle.qt_player.seek_ms(start_ms)
                handle.qt_player.play()
        return True

    @staticmethod
    def _seek_pipeline(pipeline: Any, pos_ms: float, rate: float) -> None:
        r = max(0.1, float(rate))
        if pipeline.get_by_name("cue_pitch") is not None:
            # GstPitch multiplies upstream SEEK positions by tempo/rate, so pre-divide by rate
            gst_seek_ms = max(0.0, pos_ms) / r
            pipeline.seek_simple(
                Gst.Format.TIME,
                Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                int(gst_seek_ms * Gst.MSECOND),
            )
        else:
            pipeline.seek(
                r,
                Gst.Format.TIME,
                Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                Gst.SeekType.SET,
                int(max(0.0, pos_ms) * Gst.MSECOND),
                Gst.SeekType.NONE,
                0,
            )

    def pause_cue(self, cue_id: str) -> None:
        with self._lock:
            h = self._handles.get(cue_id)
            if h and h.state == "PLAYING":
                h.paused_pos_ms = self.query_position_ms(cue_id)
                h.state = "PAUSED"
                if h.pipeline is not None and GST_AVAILABLE:
                    h.pipeline.set_state(Gst.State.PAUSED)
                elif h.qt_player is not None and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE):
                    h.qt_player.pause()

    def seek_ms(self, cue_id: str, pos_ms: float) -> None:
        """Scrub / seek safely without crashing un-prerolled GStreamer pipelines."""
        with self._lock:
            h = self._handles.get(cue_id)
            clamped = max(0.0, float(pos_ms))
            if not h:
                if self._show is not None:
                    cue = self._show.get_cue(cue_id)
                    if isinstance(cue, MediaCue):
                        h = _AudioPipelineHandle(cue=cue, pipeline_str="", state="STOPPED")
                        h.paused_pos_ms = clamped
                        h.pending_seek_ms = clamped
                        self._handles[cue_id] = h
                return

            rate = max(0.1, float(h.cue.playback_rate or 1.0))
            h.last_rate = rate
            h.paused_pos_ms = clamped
            h.started_ns = time.monotonic_ns() - int((clamped / rate) * 1_000_000)
            h.current_db = float(getattr(h.cue, "gain_db", 0.0)) + interpolate_volume_db(h.cue.volume_points, clamped)
            self._apply_handle_gain(h)

            if h.state not in ("PLAYING", "PAUSED"):
                # Store seek position to apply safely once started
                h.pending_seek_ms = clamped
                return

            if h.pipeline is not None and GST_AVAILABLE:
                ret, cur_st, _pend = h.pipeline.get_state(0)
                if ret == Gst.StateChangeReturn.SUCCESS and cur_st in (Gst.State.PLAYING, Gst.State.PAUSED):
                    self._seek_pipeline(h.pipeline, clamped, rate)
                else:
                    h.pending_seek_ms = clamped
            elif h.qt_player is not None and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE):
                h.qt_player.seek_ms(clamped)

    def resume_cue(self, cue_id: str) -> None:
        with self._lock:
            h = self._handles.get(cue_id)
            if h and h.state == "PAUSED":
                h.started_ns = time.monotonic_ns() - int(
                    (h.paused_pos_ms / max(0.1, h.cue.playback_rate)) * 1_000_000
                )
                h.state = "PLAYING"
                if h.pipeline is not None and GST_AVAILABLE:
                    h.pipeline.set_state(Gst.State.PLAYING)
                elif h.qt_player is not None and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE):
                    h.qt_player.play()

    def stop_cue(self, cue_id: str) -> None:
        pipelines_to_stop: list[Any] = []
        qt_to_stop: list[Any] = []
        with self._lock:
            h = self._handles.get(cue_id)
            if h:
                h.state = "STOPPED"
                if h.pipeline is not None:
                    pipelines_to_stop.append(h.pipeline)
                    h.pipeline = None
                    h.vol_elem = None
                    h.pan_elem = None
                if h.qt_player is not None:
                    # Keep Qt player warm for low-latency repeat triggers / fast previews
                    h.qt_player.pause()
                    h.qt_player.seek_ms(max(0.0, float(h.cue.start_time_ms or 0.0)))
            kept: list[_AudioPipelineHandle] = []
            for th in self._xfade_tails:
                if th.cue.id == cue_id:
                    th.state = "STOPPED"
                    if th.pipeline is not None:
                        pipelines_to_stop.append(th.pipeline)
                        th.pipeline = None
                    if th.qt_player is not None:
                        qt_to_stop.append(th.qt_player)
                        th.qt_player = None
                else:
                    kept.append(th)
            self._xfade_tails = kept
        if GST_AVAILABLE:
            for p in pipelines_to_stop:
                try:
                    p.set_state(Gst.State.NULL)
                except Exception:
                    pass
        for qp in qt_to_stop:
            qp.dispose()

    def unload_cue(self, cue_id: str) -> None:
        pipelines_to_stop: list[Any] = []
        qt_to_stop: list[Any] = []
        with self._lock:
            h = self._handles.pop(cue_id, None)
            if h:
                if h.pipeline is not None:
                    pipelines_to_stop.append(h.pipeline)
                if h.qt_player is not None:
                    qt_to_stop.append(h.qt_player)
            kept: list[_AudioPipelineHandle] = []
            for th in self._xfade_tails:
                if th.cue.id == cue_id:
                    if th.pipeline is not None:
                        pipelines_to_stop.append(th.pipeline)
                    if th.qt_player is not None:
                        qt_to_stop.append(th.qt_player)
                else:
                    kept.append(th)
            self._xfade_tails = kept
        if GST_AVAILABLE:
            for p in pipelines_to_stop:
                try:
                    p.set_state(Gst.State.NULL)
                except Exception:
                    pass
        for qp in qt_to_stop:
            qp.dispose()

    def start_fade(
        self,
        cue_id: str,
        target_db: float | None = None,
        duration_ms: int = 0,
        curve: str = FadeCurve.S_CURVE.value,
        relative: bool = False,
        stop_when_done: bool = False,
        target_params: dict[str, Any] | None = None,
    ) -> bool:
        """Apply a FadeCue ramp (gain_db, pan, and per-bus mix_sends) onto a running AudioCue."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h:
                return False
            params = dict(target_params or {})
            start_db = h.current_db
            raw_db = params.get("gain_db", target_db if target_db is not None else start_db)
            dest_db = (start_db + float(raw_db)) if relative else float(raw_db)
            dest_db = max(-60.0, min(12.0, dest_db))

            s_pan: float | None = None
            t_pan: float | None = None
            if "pan" in params and params["pan"] is not None:
                s_pan = float(h.current_pan)
                t_pan = max(-1.0, min(1.0, float(params["pan"])))

            s_sends: dict[str, float] = {}
            t_sends: dict[str, float] = {}
            if "mix_sends" in params and isinstance(params["mix_sends"], list):
                cur_map = {
                    str(s.get("bus", "")): (-60.0 if not s.get("enabled", True) else float(s.get("gain_db", 0.0)))
                    for s in (getattr(h.cue, "mix_sends", None) or [])
                }
                for s in params["mix_sends"]:
                    bname = str(s.get("bus", ""))
                    if not bname:
                        continue
                    s_sends[bname] = cur_map.get(bname, 0.0)
                    t_sends[bname] = -60.0 if not s.get("enabled", True) else float(s.get("gain_db", 0.0))

            dur_ms = max(0, int(duration_ms))
            if dur_ms <= 0 and not stop_when_done:
                h.current_db = dest_db
                h.fade_hold_db = dest_db
                if t_pan is not None:
                    h.current_pan = t_pan
                    if GST_AVAILABLE and h.pan_elem is not None:
                        h.pan_elem.set_property("panorama", max(-1.0, min(1.0, t_pan)))
                if t_sends and GST_AVAILABLE and h.pipeline is not None:
                    primary_bus = getattr(h.cue, "output_bus", "Main L/R") or "Main L/R"
                    if primary_bus in t_sends:
                        tb = t_sends[primary_bus]
                        main_el = h.pipeline.get_by_name("cue_main_send")
                        if main_el is not None:
                            main_el.set_property("volume", 0.0 if tb <= -59.5 else max(0.0, min(4.0, db_to_linear(tb))))
                    all_sends = list(getattr(h.cue, "mix_sends", None) or [])
                    enabled_sends = [
                        s for s in all_sends if s.get("enabled") and str(s.get("bus", "")) != primary_bus
                    ]
                    for idx, send in enumerate(enabled_sends):
                        bname = str(send.get("bus", ""))
                        if bname in t_sends:
                            tb = t_sends[bname]
                            el = h.pipeline.get_by_name(f"cue_send_{idx}")
                            if el is not None:
                                el.set_property("volume", 0.0 if tb <= -59.5 else max(0.0, min(4.0, db_to_linear(tb))))
                h.active_fade = None
                return True

            h.active_fade = _AudioFade(
                start_ns=time.monotonic_ns(),
                duration_ms=dur_ms,
                curve=curve,
                start_db=start_db,
                target_db=dest_db,
                stop_when_done=stop_when_done,
                start_pan=s_pan,
                target_pan=t_pan,
                start_sends=s_sends,
                target_sends=t_sends,
            )
            return True

    def arm_devamp(self, cue_id: str) -> bool:
        """Arm a running AudioCue to exit its active loop slice at the next boundary."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h:
                return False
            h.devamp_armed = True
            return True

    def panic_fade(self, duration_ms: int = 1500) -> None:
        """Detach active cues into _panic_tails so they fade out smoothly even if new cues start or reload."""
        with self._lock:
            if duration_ms <= 0:
                self.hard_stop_all()
                return
            now = time.monotonic_ns()
            for cid in list(self._handles.keys()):
                h = self._handles.pop(cid)
                if h.state in ("PLAYING", "PAUSED"):
                    h.active_fade = _AudioFade(
                        start_ns=now,
                        duration_ms=int(duration_ms),
                        curve=FadeCurve.S_CURVE.value,
                        start_db=h.current_db,
                        target_db=-72.0,
                        stop_when_done=True,
                    )
                    h.xfade_out_end_ms = float(duration_ms)
                    h.xfade_out_ms = float(duration_ms)
                    self._panic_tails.append(h)
                elif h.pipeline is not None and GST_AVAILABLE:
                    h.pipeline.set_state(Gst.State.NULL)
            for th in self._xfade_tails:
                th.active_fade = _AudioFade(
                    start_ns=now,
                    duration_ms=int(duration_ms),
                    curve=FadeCurve.S_CURVE.value,
                    start_db=th.current_db,
                    target_db=-72.0,
                    stop_when_done=True,
                )
                self._panic_tails.append(th)
            self._xfade_tails.clear()

    def cancel_panic(self) -> int:
        """Restore panicked audio handles back to active playback at their pre-panic dB level."""
        restored = 0
        with self._lock:
            self._panic_active = False
            self._master_scale = 1.0
            remaining: list[_AudioPipelineHandle] = []
            for h in self._panic_tails:
                existing = self._handles.get(h.cue.id)
                can_replace = existing is None or existing.state in ("LOADED", "STOPPED")
                if h.state in ("PLAYING", "PAUSED") and can_replace:
                    if existing is not None and existing.pipeline is not None and GST_AVAILABLE:
                        try:
                            existing.pipeline.set_state(Gst.State.NULL)
                        except Exception:
                            pass
                    if h.active_fade is not None:
                        h.current_db = h.active_fade.start_db
                        h.active_fade = None
                    h.fade_env = 1.0
                    h.xfade_out_end_ms = 0.0
                    h.xfade_out_ms = 0.0
                    self._handles[h.cue.id] = h
                    self._apply_handle_gain(h)
                    restored += 1
                else:
                    remaining.append(h)
            self._panic_tails = remaining
        return restored

    def hard_stop_all(self) -> None:
        with self._lock:
            self._panic_active = False
            self._master_scale = 1.0
            for cid in list(self._handles.keys()):
                self.stop_cue(cid)
            for th in self._xfade_tails:
                th.state = "STOPPED"
                if th.pipeline is not None and GST_AVAILABLE:
                    th.pipeline.set_state(Gst.State.NULL)
                if th.qt_player is not None:
                    th.qt_player.dispose()
                    th.qt_player = None
            self._xfade_tails.clear()
            for ph in self._panic_tails:
                ph.state = "STOPPED"
                if ph.pipeline is not None and GST_AVAILABLE:
                    ph.pipeline.set_state(Gst.State.NULL)
                if ph.qt_player is not None:
                    ph.qt_player.dispose()
                    ph.qt_player = None
            self._panic_tails.clear()

    def _handle_pos_ms(self, h: _AudioPipelineHandle, now_ns: int | None = None) -> float:
        if h.state == "PAUSED":
            return h.paused_pos_ms
        if h.state != "PLAYING":
            return float(h.cue.start_time_ms)
        rate = max(0.1, float(h.cue.playback_rate or 1.0))
        now_clock = time.monotonic_ns() if now_ns is None else now_ns
        elapsed_ms = (now_clock - h.started_ns) / 1_000_000.0
        return elapsed_ms * rate

    def query_position_ms(self, cue_id: str, now_ns: int | None = None) -> float:
        """Return live GStreamer position in ms (or monotonic fallback)."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h:
                return 0.0
            return self._handle_pos_ms(h, now_ns=now_ns)

    def update_live_envelope(self, cue_id: str) -> None:
        """Re-apply volume (gain_db + volume_points) and panning immediately when editing dots/slices."""
        with self._lock:
            h = self._handles.get(cue_id)
            if h and h.state == "PLAYING":
                pos = self.query_position_ms(cue_id)
                h.current_db = float(getattr(h.cue, "gain_db", 0.0)) + interpolate_volume_db(h.cue.volume_points, pos)
                h.current_pan = interpolate_pan(h.cue.pan_points, pos)
                self._apply_handle_gain(h)
                self._apply_handle_pan(h)

    def update_live_sends(self, cue_id: str) -> None:
        """Update mix send levels in real time on a running GStreamer tee pipeline."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h or h.pipeline is None or not GST_AVAILABLE:
                return
            primary_bus = getattr(h.cue, "output_bus", "Main L/R") or "Main L/R"
            all_sends = list(h.cue.mix_sends or [])
            primary_entry = next((s for s in all_sends if str(s.get("bus", "")) == primary_bus), None)
            main_el = h.pipeline.get_by_name("cue_main_send")
            if main_el is not None and primary_entry is not None:
                if primary_entry.get("enabled", True):
                    main_el.set_property(
                        "volume",
                        max(0.0, min(4.0, db_to_linear(float(primary_entry.get("gain_db", 0.0))))),
                    )
                else:
                    main_el.set_property("volume", 0.0)
            enabled_sends = [
                s for s in all_sends if s.get("enabled") and str(s.get("bus", "")) != primary_bus
            ]
            for idx, send in enumerate(enabled_sends):
                el = h.pipeline.get_by_name(f"cue_send_{idx}")
                if el is not None:
                    el.set_property("volume", max(0.0, min(4.0, db_to_linear(float(send.get("gain_db", 0.0))))))

    def update_live_bus_delays(self, cue_id: str) -> None:
        """Update per-output sink ts-offset (delay compensation) in real time."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h or h.pipeline is None or not GST_AVAILABLE or h.audition:
                return
            bus_delays = self._show.settings.audio_bus_delays if self._show is not None else {}
            primary_bus = getattr(h.cue, "output_bus", "Main L/R") or "Main L/R"
            main_sink = h.pipeline.get_by_name("cue_main_sink")
            if main_sink is not None:
                main_sink.set_property("ts-offset", _bus_delay_ms(bus_delays, primary_bus) * 1_000_000)
            enabled_sends = [
                s for s in (h.cue.mix_sends or []) if s.get("enabled") and str(s.get("bus", "")) != primary_bus
            ]
            for idx, send in enumerate(enabled_sends):
                sink_el = h.pipeline.get_by_name(f"cue_send_sink_{idx}")
                if sink_el is not None:
                    sink_el.set_property("ts-offset", _bus_delay_ms(bus_delays, str(send.get("bus", ""))) * 1_000_000)

    def hot_swap_cue(self, cue: AudioCue) -> bool:
        """Rebuild an active cue's pipeline (e.g. after bus/device/send topology change) at its current position."""
        with self._lock:
            h = self._handles.get(cue.id)
            if not h or h.state not in ("PLAYING", "PAUSED"):
                return False
            pos_ms = self._handle_pos_ms(h)
            was_paused = h.state == "PAUSED"
            audition = h.audition
        if not self.load_cue(cue, audition=audition):
            return False
        if not self.start_cue(cue, audition=audition, start_offset_ms=int(pos_ms)):
            return False
        if was_paused:
            self.pause_cue(cue.id)
        return True

    def update_live_gain(self, cue_id: str) -> None:
        """Immediately apply gain_db + volume_points to a running cue."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h:
                return
            pos_ms = self._handle_pos_ms(h)
            if h.active_fade is None and h.fade_hold_db is None:
                h.current_db = float(getattr(h.cue, "gain_db", 0.0)) + interpolate_volume_db(h.cue.volume_points, pos_ms)
                self._apply_handle_gain(h)

    def update_live_dsp(self, cue_id: str) -> None:
        """Update running GStreamer EQ, filters, pitch/rate, peak limiter, delay, and reverb live."""
        with self._lock:
            h = self._handles.get(cue_id)
            if not h:
                return
            cue = h.cue
            prev_rate = h.last_rate
            new_rate = max(0.1, float(cue.playback_rate or 1.0))
            rate_changed = abs(new_rate - prev_rate) > 1e-4
            cur_pos_ms = self._handle_pos_ms(h)
            if rate_changed and h.state == "PLAYING":
                now = time.monotonic_ns()
                h.last_rate = new_rate
                h.started_ns = now - int((cur_pos_ms / new_rate) * 1_000_000)
            else:
                h.last_rate = new_rate

            if h.qt_player is not None:
                if hasattr(h.qt_player, "update_fx"):
                    h.qt_player.update_fx(cue.fx)
                if rate_changed:
                    h.qt_player.set_rate(new_rate)

            if h.pipeline is None or not GST_AVAILABLE:
                return
            fx = cue.fx or {}
            self._apply_eq_bands(h.pipeline, cue)

            pitch_el = h.pipeline.get_by_name("cue_pitch")
            if pitch_el is not None:
                pitch_ratio = math.pow(2.0, float(fx.get("pitch_semitones", 0.0)) / 12.0)
                if cue.preserve_pitch:
                    pitch_el.set_property("pitch", pitch_ratio)
                    pitch_el.set_property("tempo", new_rate)
                    pitch_el.set_property("rate", 1.0)
                else:
                    pitch_el.set_property("pitch", pitch_ratio)
                    pitch_el.set_property("tempo", 1.0)
                    pitch_el.set_property("rate", new_rate)
            elif rate_changed and h.state in ("PLAYING", "PAUSED"):
                self._seek_pipeline(h.pipeline, cur_pos_ms, new_rate)

            hpf_el = h.pipeline.get_by_name("cue_hpf")
            hpf = fx.get("hpf") or {}
            if hpf_el is not None:
                hpf_el.set_property("cutoff", float(hpf.get("freq_hz", 35.0)) if hpf.get("enabled") else 5.0)

            lpf_el = h.pipeline.get_by_name("cue_lpf")
            lpf = fx.get("lpf") or {}
            if lpf_el is not None:
                lpf_el.set_property("cutoff", float(lpf.get("freq_hz", 20000.0)) if lpf.get("enabled") else 22000.0)

            comp_gain_el = h.pipeline.get_by_name("cue_comp_gain")
            comp = fx.get("compressor") or {}
            if comp_gain_el is not None:
                makeup = db_to_linear(float(comp.get("makeup_db", 0.0))) if comp.get("enabled") else 1.0
                comp_gain_el.set_property("volume", max(1.0, min(16.0, makeup)))

            delay_el = h.pipeline.get_by_name("cue_delay")
            delay = fx.get("delay") or {}
            if delay_el is not None:
                if delay.get("enabled"):
                    delay_el.set_property("delay", int(max(1, float(delay.get("delay_ms", 250))) * 1_000_000))
                    delay_el.set_property("feedback", max(0.0, min(0.95, float(delay.get("feedback", 0.3)))))
                    delay_el.set_property("intensity", max(0.0, min(1.0, float(delay.get("mix", 0.2)))))
                else:
                    delay_el.set_property("feedback", 0.0)
                    delay_el.set_property("intensity", 0.0)

            rev_el = h.pipeline.get_by_name("cue_reverb")
            rev = fx.get("reverb") or {}
            if rev_el is not None:
                if rev.get("enabled"):
                    rev_el.set_property("room-size", max(0.0, min(1.0, float(rev.get("room_size", 0.5)))))
                    rev_el.set_property("damping", max(0.0, min(1.0, float(rev.get("damping", 0.5)))))
                    rev_el.set_property("level", max(0.0, min(1.0, float(rev.get("wet_dry", 0.3)))))
                else:
                    rev_el.set_property("level", 0.0)

    def tick_50hz(self, now_ns: int | None = None) -> list[str]:
        """50Hz envelope, FadeCue, trim/slice devamp, and Panic fade tick. Returns devamp-exited cue IDs."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        devamp_exited: list[str] = []

        with self._lock:
            if self._panic_active:
                elapsed_ms = (now - self._panic_start_ns) / 1_000_000.0
                if elapsed_ms >= self._panic_duration_ms:
                    self.hard_stop_all()
                    return devamp_exited
                p = elapsed_ms / max(1, self._panic_duration_ms)
                self._master_scale = max(0.0, 1.0 - smoothstep(p))

            # Advance & dispose overlapping outgoing loop-crossfade tails
            active_tails: list[_AudioPipelineHandle] = []
            for th in self._xfade_tails:
                t_pos = self._handle_pos_ms(th, now_ns=now)
                if t_pos >= th.xfade_out_end_ms:
                    th.state = "STOPPED"
                    if th.pipeline is not None and GST_AVAILABLE:
                        th.pipeline.set_state(Gst.State.NULL)
                    if th.qt_player is not None:
                        th.qt_player.dispose()
                        th.qt_player = None
                else:
                    th.xfade_gain = compute_loop_crossfade_gain(
                        t_pos,
                        float(th.cue.start_time_ms),
                        th.xfade_out_end_ms,
                        th.xfade_out_ms,
                        is_outgoing_tail=True,
                    )
                    self._apply_handle_gain(th)
                    active_tails.append(th)
            self._xfade_tails = active_tails

            # Advance & dispose detached panic fade-out tails independently of newly started cues
            active_panic: list[_AudioPipelineHandle] = []
            for ph in self._panic_tails:
                f = ph.active_fade
                if f is None or f.duration_ms <= 0:
                    p = 1.0
                else:
                    p = min(1.0, ((now - f.start_ns) / 1_000_000.0) / f.duration_ms)
                eased = smoothstep(p)
                ph.current_db = f.start_db + (f.target_db - f.start_db) * eased if f else -72.0
                ph.fade_env = max(0.0, 1.0 - eased)
                self._apply_handle_gain(ph)
                if p >= 1.0:
                    ph.state = "STOPPED"
                    if ph.pipeline is not None and GST_AVAILABLE:
                        ph.pipeline.set_state(Gst.State.NULL)
                    if ph.qt_player is not None:
                        ph.qt_player.dispose()
                        ph.qt_player = None
                else:
                    active_panic.append(ph)
            self._panic_tails = active_panic

            for cid, h in list(self._handles.items()):
                if h.state != "PLAYING":
                    continue
                pos_ms = self._handle_pos_ms(h, now_ns=now)

                if h.active_fade is not None:
                    f = h.active_fade
                    if f.duration_ms <= 0:
                        p = 1.0
                    else:
                        p = min(1.0, ((now - f.start_ns) / 1_000_000.0) / f.duration_ms)
                    eased = smoothstep(p) if f.curve == FadeCurve.S_CURVE.value else p
                    h.current_db = f.start_db + (f.target_db - f.start_db) * eased
                    if f.start_pan is not None and f.target_pan is not None:
                        h.current_pan = f.start_pan + (f.target_pan - f.start_pan) * eased
                        if GST_AVAILABLE and h.pan_elem is not None:
                            h.pan_elem.set_property("panorama", max(-1.0, min(1.0, h.current_pan)))
                    if f.target_sends and GST_AVAILABLE and h.pipeline is not None:
                        primary_bus = getattr(h.cue, "output_bus", "Main L/R") or "Main L/R"
                        if primary_bus in f.target_sends:
                            sb = f.start_sends.get(primary_bus, 0.0)
                            tb = f.target_sends[primary_bus]
                            db_val = sb + (tb - sb) * eased
                            main_el = h.pipeline.get_by_name("cue_main_send")
                            if main_el is not None:
                                main_el.set_property("volume", 0.0 if db_val <= -59.5 else max(0.0, min(4.0, db_to_linear(db_val))))
                        all_sends = list(getattr(h.cue, "mix_sends", None) or [])
                        enabled_sends = [
                            s for s in all_sends if s.get("enabled") and str(s.get("bus", "")) != primary_bus
                        ]
                        for idx, send in enumerate(enabled_sends):
                            bname = str(send.get("bus", ""))
                            if bname in f.target_sends:
                                sb = f.start_sends.get(bname, 0.0)
                                tb = f.target_sends[bname]
                                db_val = sb + (tb - sb) * eased
                                el = h.pipeline.get_by_name(f"cue_send_{idx}")
                                if el is not None:
                                    el.set_property("volume", 0.0 if db_val <= -59.5 else max(0.0, min(4.0, db_to_linear(db_val))))
                    if p >= 1.0:
                        h.active_fade = None
                        if f.stop_when_done:
                            self.stop_cue(cid)
                            continue
                        h.fade_hold_db = f.target_db
                elif h.fade_hold_db is not None:
                    h.current_db = h.fade_hold_db
                else:
                    h.current_db = float(getattr(h.cue, "gain_db", 0.0)) + interpolate_volume_db(h.cue.volume_points, pos_ms)

                start_ms = float(h.cue.start_time_ms)
                end_ms = float(h.cue.end_time_ms or h.cue.duration_ms or 0)
                if h.xfade_fadein_ms > 0.0:
                    h.xfade_gain = compute_loop_crossfade_gain(
                        pos_ms, start_ms, float(h.cue.end_time_ms or 0), h.xfade_fadein_ms, fade_in_ms=h.xfade_fadein_ms
                    )
                    if pos_ms >= start_ms + h.xfade_fadein_ms:
                        h.xfade_fadein_ms = 0.0
                        h.xfade_gain = 1.0
                else:
                    h.xfade_gain = 1.0

                # Basic audio Fade-In & Fade-Out envelope (works with or without loop)
                env = 1.0
                can_loop = (
                    h.cue.loop_enabled
                    and not h.devamp_armed
                    and (h.cue.loop_count < 0 or h.loops_completed < h.cue.loop_count)
                )
                fi_ms = int(getattr(h.cue, "fade_in_ms", 0) or 0)
                if fi_ms > 0 and h.loops_completed == 0 and h.xfade_fadein_ms <= 0.0:
                    in_p = max(0.0, min(1.0, (pos_ms - start_ms) / float(fi_ms)))
                    env *= smoothstep(in_p)
                fo_ms = int(getattr(h.cue, "fade_out_ms", 0) or 0)
                if fo_ms > 0 and not can_loop and end_ms > start_ms:
                    eff_fo = min(float(fo_ms), max(10.0, end_ms - start_ms))
                    fo_end = max(start_ms + 5.0, end_ms - 25.0)
                    fo_start = max(start_ms, fo_end - eff_fo)
                    if pos_ms >= fo_start:
                        out_p = max(0.0, min(1.0, (fo_end - pos_ms) / max(1.0, fo_end - fo_start)))
                        env *= smoothstep(out_p)
                h.fade_env = env

                self._apply_handle_gain(h)
                h.current_pan = interpolate_pan(h.cue.pan_points, pos_ms)
                self._apply_handle_pan(h)

                # Slice split model: K dividers split [start_ms, end_ms] into K+1 parts:
                # Part 0 = [start_ms, m_0] (repeat = cue.slice_head_repeat), Part i = [m_{i-1}, m_i] (repeat = slices[i-1]["repeat"])
                # repeat: 0 = skip part, 1 = play once (default), >=2 = loop N times, None = loop until devamped
                slices = sorted(h.cue.slices or [], key=lambda s: float(s.get("time_ms", 0)))
                if slices:
                    parts: list[tuple[float, float, int | None]] = []
                    prev_t = start_ms
                    head_rep = getattr(h.cue, "slice_head_repeat", 1)
                    parts.append((prev_t, float(slices[0].get("time_ms", end_ms)), head_rep))
                    for i, sl in enumerate(slices):
                        s_t = float(sl.get("time_ms", start_ms))
                        e_t = float(slices[i + 1].get("time_ms", end_ms)) if i + 1 < len(slices) else end_ms
                        parts.append((s_t, e_t, sl.get("repeat", 1)))

                    prev_pos = h.last_slice_pos_ms
                    h.last_slice_pos_ms = pos_ms
                    jumped = False
                    for pidx, (seg_start, seg_end, rep) in enumerate(parts):
                        if rep == 0 and seg_start <= pos_ms < seg_end:
                            # Skip this part -> jump to next non-skipped part (or end_ms)
                            target_ms = seg_end + 2.0
                            for n_start, n_end, n_rep in parts[pidx + 1 :]:
                                if n_rep != 0:
                                    target_ms = n_start + 2.0
                                    break
                                target_ms = n_end + 2.0
                            self.seek_ms(cid, min(end_ms, target_ms))
                            h.last_slice_pos_ms = min(end_ms, target_ms)
                            jumped = True
                            break
                        if prev_pos < seg_end <= pos_ms and pidx < len(parts) - 1:
                            if rep is None:
                                if h.devamp_armed:
                                    h.devamp_armed = False
                                    devamp_exited.append(cid)
                                else:
                                    self.seek_ms(cid, seg_start)
                                    h.last_slice_pos_ms = seg_start
                                    jumped = True
                                    break
                            elif isinstance(rep, int) and rep >= 2:
                                done = h.slice_counts.get(pidx, 0) + 1
                                if done < rep:
                                    h.slice_counts[pidx] = done
                                    self.seek_ms(cid, seg_start)
                                    h.last_slice_pos_ms = seg_start
                                    jumped = True
                                    break
                                h.slice_counts[pidx] = 0
                            elif h.devamp_armed:
                                h.devamp_armed = False
                                devamp_exited.append(cid)
                                break
                    if jumped:
                        continue

                # Out-trim & loop handling (with optional overlapping crossfade)
                end_ms = float(h.cue.end_time_ms or h.cue.duration_ms or 0)
                if end_ms > 0:
                    can_loop = (
                        h.cue.loop_enabled
                        and not h.devamp_armed
                        and (h.cue.loop_count < 0 or h.loops_completed < h.cue.loop_count)
                    )
                    eff_xfade = 0.0
                    if can_loop and h.cue.loop_crossfade_enabled and int(h.cue.loop_crossfade_ms) > 0:
                        eff_xfade = min(float(h.cue.loop_crossfade_ms), max(10.0, (end_ms - start_ms) * 0.45))

                    trigger_ms = end_ms - eff_xfade if can_loop else end_ms
                    if pos_ms >= trigger_ms:
                        if can_loop and eff_xfade > 0.0:
                            next_loops = h.loops_completed + 1
                            # Retire playing pipeline into outgoing tail so it overlaps & fades out smoothly
                            h.xfade_out_end_ms = end_ms
                            h.xfade_out_ms = eff_xfade
                            h.xfade_gain = compute_loop_crossfade_gain(
                                pos_ms, start_ms, end_ms, eff_xfade, is_outgoing_tail=True
                            )
                            self._apply_handle_gain(h)
                            self._handles.pop(cid, None)
                            self._xfade_tails.append(h)
                            if self.start_cue(
                                h.cue,
                                audition=h.audition,
                                start_offset_ms=h.cue.start_time_ms,
                                _is_loop_restart=True,
                                _now_ns=now,
                            ):
                                new_h = self._handles.get(cid)
                                if new_h is not None:
                                    new_h.loops_completed = next_loops
                                    new_h.xfade_fadein_ms = eff_xfade
                                    new_h.xfade_gain = 0.0
                                    self._apply_handle_gain(new_h)
                        elif can_loop:
                            h.loops_completed += 1
                            self.start_cue(
                                h.cue,
                                audition=h.audition,
                                start_offset_ms=h.cue.start_time_ms,
                                _is_loop_restart=True,
                                _now_ns=now,
                            )
                        else:
                            self.stop_cue(cid)
                            if self._on_eos:
                                self._on_eos(cid)

            bus_targets: list[tuple[str, Any]] = [
                (cid, h.pipeline)
                for cid, h in self._handles.items()
                if h.state == "PLAYING" and h.pipeline is not None
            ] if GST_AVAILABLE else []
            qt_eos_targets: list[tuple[str, Any]] = [
                (cid, h.qt_player)
                for cid, h in self._handles.items()
                if h.state == "PLAYING" and h.qt_player is not None
            ] if (not GST_AVAILABLE and (SD_AUDIO_AVAILABLE or QT_AUDIO_AVAILABLE)) else []

        # Poll Qt Multimedia natural end-of-media outside self._lock
        for cid, qp in qt_eos_targets:
            if qp.is_end_of_media():
                if self._on_eos:
                    self._on_eos(cid)

        # Poll GStreamer bus EOS/ERROR outside self._lock (safe on main thread, never streaming thread)
        for cid, pipeline in bus_targets:
            bus = pipeline.get_bus()
            if bus is None:
                continue
            msg = bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
            if msg is None:
                continue
            if msg.type == Gst.MessageType.EOS:
                if self._on_eos:
                    self._on_eos(cid)
            elif msg.type == Gst.MessageType.ERROR:
                err, _dbg = msg.parse_error()
                with self._lock:
                    err_h = self._handles.get(cid)
                    is_video = isinstance(err_h.cue, VideoCue) if err_h else False
                if is_video:
                    # Silent video files have no audio stream; stop audio handle quietly without failing video
                    self.stop_cue(cid)
                elif self._on_error:
                    self._on_error(cid, str(err))

        return devamp_exited

    def _apply_all_gains(self) -> None:
        for h in self._handles.values():
            self._apply_handle_gain(h)

    def _apply_handle_gain(self, h: _AudioPipelineHandle) -> None:
        if h.vol_elem is None and h.qt_player is None:
            return
        mute_scale = 0.0 if (self._stage_muted and not h.audition) else 1.0
        gain = (
            db_to_linear(h.current_db)
            * self._master_scale
            * mute_scale
            * max(0.0, h.xfade_gain)
            * max(0.0, h.fade_env)
        )
        if h.vol_elem is not None:
            v1 = max(0.0, min(10.0, gain))
            v2 = max(0.0, min(4.0, gain / 10.0)) if gain > 10.0 else 1.0
            h.vol_elem.set_property("volume", v1)
            if h.vol2_elem is not None:
                h.vol2_elem.set_property("volume", v2)
        if h.qt_player is not None:
            h.qt_player.set_volume(gain)

    def _apply_handle_pan(self, h: _AudioPipelineHandle) -> None:
        if h.pan_elem is not None:
            h.pan_elem.set_property("panorama", max(-1.0, min(1.0, float(h.current_pan))))
        if h.qt_player is not None and hasattr(h.qt_player, "set_pan"):
            h.qt_player.set_pan(float(h.current_pan))

    def _apply_eq_bands(self, pipeline: Any, cue: AudioCue) -> None:
        eq = pipeline.get_by_name("cue_eq")
        if eq is None:
            return
        fx = cue.fx or {}
        eq_on = bool(fx.get("eq_enabled", True))
        for idx, band in enumerate(fx.get("eq_bands") or []):
            child = eq.get_child_by_index(idx)
            if child is None:
                continue
            child.set_property("freq", max(20.0, min(20000.0, float(band.get("freq_hz", 1000.0)))))
            child.set_property("bandwidth", max(10.0, min(20000.0, float(band.get("bandwidth_hz", 200.0)))))
            gain = float(band.get("gain_db", 0.0)) if (eq_on and band.get("enabled")) else 0.0
            child.set_property("gain", max(-24.0, min(12.0, gain)))

    def _attach_limiter_probe(self, pipeline: Any, handle: _AudioPipelineHandle) -> None:
        """Attach smooth envelope-following True Peak Limiter probe on cue_limiter pad (zero clipping distortion)."""
        if not GST_AVAILABLE:
            return
        lim_el = pipeline.get_by_name("cue_limiter")
        if lim_el is None:
            return
        pad = lim_el.get_static_pad("src")
        if pad is None:
            return
        try:
            import numpy as np
        except ImportError:
            return

        def _apply_limiter_array(arr) -> None:
            n = len(arr)
            if n == 0:
                return
            ceiling = max(1e-4, min(1.0, db_to_linear(float(comp.get("ceiling_db", -0.3)))))
            env_g = handle.limiter_env_gain
            blk_sz = 32
            for start in range(0, n, blk_sz):
                blk = arr[start : start + blk_sz]
                pk = float(np.max(np.abs(blk)))
                tgt = min(1.0, ceiling / pk) if pk > ceiling else 1.0
                prev_g = env_g
                # Instant/fast attack on transients, smooth ~70ms release (no square-wave distortion)
                env_g = tgt if tgt < env_g else env_g + (tgt - env_g) * 0.015
                if prev_g < 0.9999 or env_g < 0.9999:
                    ramp = np.linspace(prev_g, env_g, len(blk), dtype=np.float32)[:, None]
                    blk *= ramp
            np.clip(arr, -ceiling, ceiling, out=arr)
            handle.limiter_env_gain = env_g

        def _probe_cb(probe_pad, info):
            nonlocal comp
            comp = (handle.cue.fx or {}).get("compressor") or {}
            if not comp.get("enabled"):
                handle.limiter_env_gain = 1.0
                return Gst.PadProbeReturn.OK
            buf = info.get_buffer()
            if buf is None:
                return Gst.PadProbeReturn.OK
            ok, map_info = buf.map(Gst.MapFlags.READ | Gst.MapFlags.WRITE)
            if ok:
                try:
                    arr = np.frombuffer(map_info.data, dtype=np.float32).reshape(-1, 2)
                    _apply_limiter_array(arr)
                finally:
                    buf.unmap(map_info)
                return Gst.PadProbeReturn.OK

            # Fallback for read-only / shared upstream buffers: copy, process, push to peer, drop original
            ok_r, map_r = buf.map(Gst.MapFlags.READ)
            if not ok_r:
                return Gst.PadProbeReturn.OK
            try:
                arr = np.frombuffer(map_r.data, dtype=np.float32).reshape(-1, 2).copy()
            finally:
                buf.unmap(map_r)
            _apply_limiter_array(arr)
            peer = probe_pad.get_peer()
            if peer is not None:
                new_buf = Gst.Buffer.new_wrapped(arr.tobytes())
                new_buf.pts = buf.pts
                new_buf.dts = buf.dts
                new_buf.duration = buf.duration
                new_buf.offset = buf.offset
                peer.chain(new_buf)
                return Gst.PadProbeReturn.DROP
            return Gst.PadProbeReturn.OK

        comp: dict[str, Any] = {}
        pad.add_probe(Gst.PadProbeType.BUFFER, _probe_cb)

    def _on_bus_sync(self, _bus, message, cue_id: str):
        """Leave EOS/ERROR handling on the main thread via tick_50hz() to avoid streaming-thread UI crashes."""
        if not GST_AVAILABLE:
            return 0
        return Gst.BusSyncReply.PASS

    def get_pipeline_string(self, cue_id: str) -> str | None:
        h = self._handles.get(cue_id)
        return h.pipeline_str if h else None
