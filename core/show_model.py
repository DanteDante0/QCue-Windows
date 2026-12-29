"""Dataclasses and .cueshow v1.0 JSON schema serialization for ShowCue."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import json
from pathlib import Path
from typing import Any
import uuid


SCHEMA_VERSION = "1.0"

BOOTH_CUE_COLORS = [
    "#1E5631",  # Forest Emerald (audio/media)
    "#1D4E89",  # Deep Booth Blue (lighting)
    "#8B2635",  # Crimson (critical/alert)
    "#6B4C11",  # Amber Ochre (video/text)
    "#3A3A3C",  # Neutral Slate (control/memo)
]


class CueState(str, Enum):
    """Deterministic lifecycle states for every cue."""

    UNLOADED = "UNLOADED"
    LOADING = "LOADING"
    LOADED = "LOADED"
    PRE_WAIT = "PRE_WAIT"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    POST_WAIT = "POST_WAIT"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


class FollowMode(str, Enum):
    """Sequential trigger logic after a cue starts or finishes."""

    NONE = "none"
    AUTO_CONTINUE = "auto_continue"
    AUTO_FOLLOW = "auto_follow"


class GroupMode(str, Enum):
    """Execution policies for GroupCue containers (QLab-style Timeline & Playlist)."""

    TIMELINE = "timeline"
    PLAYLIST = "playlist"
    FIRE_ALL_SIMULTANEOUSLY = "fire_all_simultaneously"
    FIRE_FIRST_AND_ENTER = "fire_first_and_enter"
    PLAYLIST_SEQUENTIAL = "playlist_sequential"


def normalize_group_mode(mode: str | None) -> str:
    """Normalize legacy and QLab-style group mode names to timeline | playlist | fire_first_and_enter."""
    val = (mode or "").strip().lower()
    if val in (GroupMode.PLAYLIST.value, GroupMode.PLAYLIST_SEQUENTIAL.value):
        return GroupMode.PLAYLIST.value
    if val == GroupMode.FIRE_FIRST_AND_ENTER.value:
        return GroupMode.FIRE_FIRST_AND_ENTER.value
    return GroupMode.TIMELINE.value


class FadeCurve(str, Enum):
    """Supported interpolation curves."""

    LINEAR = "linear"
    S_CURVE = "s_curve"


def new_cue_id() -> str:
    """Return a new immutable UUIDv4 string."""
    return str(uuid.uuid4())


def default_audio_fx() -> dict[str, Any]:
    """Return the default 5-band EQ and DSP dictionary for AudioCue."""
    return {
        "pitch_semitones": 0.0,
        "eq_enabled": True,
        "hpf": {"enabled": False, "freq_hz": 150.0, "slope_db": 12.0},
        "lpf": {"enabled": False, "freq_hz": 6000.0, "slope_db": 12.0},
        "eq_bands": [
            {"enabled": False, "freq_hz": 100.0, "bandwidth_hz": 60.0, "gain_db": 0.0},
            {"enabled": False, "freq_hz": 350.0, "bandwidth_hz": 120.0, "gain_db": 0.0},
            {"enabled": False, "freq_hz": 1000.0, "bandwidth_hz": 250.0, "gain_db": 0.0},
            {"enabled": False, "freq_hz": 3500.0, "bandwidth_hz": 500.0, "gain_db": 0.0},
            {"enabled": False, "freq_hz": 10000.0, "bandwidth_hz": 1500.0, "gain_db": 0.0},
        ],
        "compressor": {
            "enabled": False,
            "threshold_db": -12.0,
            "ceiling_db": -0.3,
            "ratio": 3.0,
            "makeup_db": 0.0,
            "attack_ms": 5.0,
        },
        "delay": {"enabled": False, "delay_ms": 250, "feedback": 0.3, "mix": 0.2},
        "reverb": {"enabled": False, "room_size": 0.5, "damping": 0.5, "wet_dry": 0.3},
    }


def default_control_points(rows: int = 2, cols: int = 2) -> list[list[dict[str, float]]]:
    """Generate a normalized (0.0-1.0) N x M control point mesh."""
    grid: list[list[dict[str, float]]] = []
    for r in range(rows):
        v = r / max(1, rows - 1)
        row: list[dict[str, float]] = []
        for c in range(cols):
            u = c / max(1, cols - 1)
            row.append({"x": u, "y": v, "u": u, "v": v})
        grid.append(row)
    return grid


@dataclass
class BaseCue:
    """Universal properties shared by all cue types."""

    id: str = field(default_factory=new_cue_id)
    type: str = "memo"
    number: str = "1"
    name: str = "Untitled Cue"
    notes: str = ""
    color: str = "#3A3A3C"
    row_color: str | None = None
    file_path: str | None = None
    target_cue_id: str | None = None
    hotkey: str | None = None
    armed: bool = True
    skip_if_disarmed: bool = True
    pre_wait_ms: int = 0
    duration_ms: int = 0
    post_wait_ms: int = 0
    follow_mode: str = FollowMode.NONE.value
    osc_trigger: str | None = None
    midi_trigger: dict[str, Any] | None = None


@dataclass
class MediaCue(BaseCue):
    """Shared timing, looping, slice, and volume envelope fields for media cues."""

    start_time_ms: int = 0
    end_time_ms: int = 0
    playback_rate: float = 1.0
    preserve_pitch: bool = True
    gain_db: float = 0.0
    fade_in_ms: int = 0
    fade_out_ms: int = 0
    loop_enabled: bool = False
    loop_count: int = 0
    loop_crossfade_enabled: bool = False
    loop_crossfade_ms: int = 500
    slice_head_repeat: int | None = 1
    slices: list[dict[str, Any]] = field(default_factory=list)
    volume_points: list[dict[str, Any]] = field(
        default_factory=lambda: [{"time_ms": 0, "db_value": 0.0, "curve": "linear"}]
    )
    pan_points: list[dict[str, Any]] = field(
        default_factory=lambda: [{"time_ms": 0, "pan": 0.0, "curve": "linear"}]
    )
    output_bus: str = "Main L/R"
    mix_sends: list[dict[str, Any]] = field(default_factory=list)
    channel_map: list[list[float]] = field(default_factory=lambda: [[1.0, 0.0], [0.0, 1.0]])
    fx: dict[str, Any] = field(default_factory=default_audio_fx)


def effective_cue_duration_ms(cue: BaseCue) -> int:
    """Return wall-clock duration in ms, compensating for trim points and playback_rate."""
    if isinstance(cue, MediaCue):
        s_ms = max(0, int(getattr(cue, "start_time_ms", 0) or 0))
        e_ms = max(0, int(getattr(cue, "end_time_ms", 0) or 0))
        dur = max(0, int(getattr(cue, "duration_ms", 0) or 0))
        span = (e_ms - s_ms) if e_ms > s_ms else max(0, dur - s_ms) if dur > s_ms else dur
        rate = max(0.1, float(getattr(cue, "playback_rate", 1.0) or 1.0))
        return int(round(span / rate)) if span > 0 else 0
    return max(0, int(getattr(cue, "duration_ms", 0) or 0))


@dataclass
class AudioCue(MediaCue):
    """Multi-channel audio cue with PipeWire bus routing, mix sends, and real-time DSP."""

    type: str = "audio"
    color: str = "#1E5631"


def default_color_fx() -> dict[str, Any]:
    return {
        "bw": False,
        "sepia": False,
        "invert": False,
        "colorize": False,
        "colorize_color": "#FF9900",
        "brightness": 0.0,
        "contrast": 1.0,
        "gamma": 1.0,
        "gain": 1.0,
        "bw_blend": 1.0,
        "sepia_blend": 1.0,
        "invert_blend": 1.0,
        "colorize_blend": 1.0,
    }


@dataclass
class VideoCue(MediaCue):
    """Hardware-decoded video cue mapped onto a ProjectionSurface."""

    type: str = "video"
    color: str = "#6B4C11"
    surface_id: str = "s-main-scrim"
    opacity: float = 1.0
    blend_mode: str = "normal"
    display_mode: str = "auto"  # "auto" | "windowed" | "fullscreen"
    z_order: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0
    translate_x: float = 0.0
    translate_y: float = 0.0
    lock_aspect_ratio: bool = True
    rotation_deg: float = 0.0
    flip_h: bool = False
    flip_v: bool = False
    crop_top: float = 0.0
    crop_bottom: float = 0.0
    crop_left: float = 0.0
    crop_right: float = 0.0
    envelope_target: str = "audio_and_opacity"
    deinterlace: bool = False
    bypass_global: bool = False
    color_fx: dict[str, Any] = field(default_factory=default_color_fx)


@dataclass
class ImageCue(BaseCue):
    """Static image cue (PNG/JPG/WebP) mapped onto a ProjectionSurface."""

    type: str = "image"
    color: str = "#6B4C11"
    duration_ms: int = 5000
    surface_id: str = "s-main-scrim"
    opacity: float = 1.0
    blend_mode: str = "normal"
    display_mode: str = "auto"
    z_order: int = 0
    fade_in_ms: int = 0
    fade_out_ms: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0
    translate_x: float = 0.0
    translate_y: float = 0.0
    lock_aspect_ratio: bool = True
    rotation_deg: float = 0.0
    flip_h: bool = False
    flip_v: bool = False
    crop_top: float = 0.0
    crop_bottom: float = 0.0
    crop_left: float = 0.0
    crop_right: float = 0.0
    opacity_points: list[dict[str, Any]] = field(
        default_factory=lambda: [{"time_ms": 0, "opacity": 1.0, "curve": "linear"}]
    )
    bypass_global: bool = False
    color_fx: dict[str, Any] = field(default_factory=default_color_fx)


@dataclass
class TextCue(BaseCue):
    """Live anti-aliased multi-line typography rendered onto a ProjectionSurface."""

    type: str = "text"
    color: str = "#1E5631"
    duration_ms: int = 5000
    surface_id: str = "s-main-scrim"
    text_content: str = "Title Text"
    font_family: str = "DejaVu Sans"
    font_size_pt: int = 64
    font_bold: bool = True
    font_italic: bool = False
    text_color: str = "#FFFFFFFF"
    bg_color: str = "#00000000"
    outline_color: str | None = "#000000FF"
    outline_width_px: int = 2
    alignment: str = "center"
    padding_px: int = 24
    z_order: int = 0
    fade_in_ms: int = 0
    fade_out_ms: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0
    translate_x: float = 0.0
    translate_y: float = 0.0
    lock_aspect_ratio: bool = True
    rotation_deg: float = 0.0
    flip_h: bool = False
    flip_v: bool = False
    crop_top: float = 0.0
    crop_bottom: float = 0.0
    crop_left: float = 0.0
    crop_right: float = 0.0
    opacity: float = 1.0
    blend_mode: str = "normal"
    display_mode: str = "auto"
    opacity_points: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"time_ms": 0, "opacity": 0.0, "curve": "linear"},
            {"time_ms": 1000, "opacity": 1.0, "curve": "linear"},
        ]
    )


@dataclass
class LightCue(BaseCue):
    """Art-Net DMX lighting scene cue with S-curve or linear fades."""

    type: str = "light"
    color: str = "#1D4E89"
    duration_ms: int = 2500
    fade_time_ms: int = 2500
    fade_curve: str = FadeCurve.LINEAR.value
    joystick_armed: bool = False
    fixture_states: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class ChaseCue(BaseCue):
    """Looping multi-step Art-Net DMX chase cue with configurable step duration and crossfade."""

    type: str = "chase"
    color: str = "#7C3AED"
    duration_ms: int = 0
    step_duration_ms: int = 1000
    crossfade_ms: int = 250
    fade_curve: str = FadeCurve.LINEAR.value
    steps: list[dict[str, dict[str, Any]]] = field(default_factory=list)


@dataclass
class GroupCue(BaseCue):
    """Container cue grouping child cue UUIDs under Timeline or Playlist execution mode."""

    type: str = "group"
    color: str = "#3B5B6E"
    mode: str = GroupMode.TIMELINE.value
    children: list[str] = field(default_factory=list)
    playlist_loop: bool = False
    expanded: bool = True


@dataclass
class StartCue(BaseCue):
    """Out-of-band trigger cue targeting another cue UUID."""

    type: str = "start"
    color: str = "#3A3A3C"
    start_offset_ms: int = 0
    advance_standby: bool = False


@dataclass
class FadeCue(BaseCue):
    """Timed parameter fade targeting a running Audio, Video, Text, or Light cue."""

    type: str = "fade"
    color: str = "#6B4C11"
    duration_ms: int = 1500
    fade_duration_ms: int = 1500
    fade_curve: str = FadeCurve.S_CURVE.value
    audio_volume_db: float | None = None
    audio_relative: bool = False
    video_opacity: float | None = None
    audio_params: dict[str, Any] = field(default_factory=dict)
    video_params: dict[str, Any] = field(default_factory=dict)
    stop_target_when_done: bool = False


@dataclass
class DevampCue(BaseCue):
    """Synchronizes exit from a looped slice boundary in a target MediaCue."""

    type: str = "devamp"
    color: str = "#3A3A3C"
    mode: str = "exit_loop_and_continue"


@dataclass
class LoadCue(BaseCue):
    """Explicitly pre-arms target_cue_id into memory."""

    type: str = "load"
    color: str = "#3A3A3C"


@dataclass
class StopCue(BaseCue):
    """Halts playback of target_cue_id."""

    type: str = "stop"
    color: str = "#8B2635"


@dataclass
class GotoCue(BaseCue):
    """Repositions the standby cursor to target_cue_id without firing."""

    type: str = "goto"
    color: str = "#3A3A3C"


@dataclass
class WaitCue(BaseCue):
    """Pauses an auto-continue chain for duration_ms."""

    type: str = "wait"
    color: str = "#3A3A3C"
    duration_ms: int = 1000


@dataclass
class MemoCue(BaseCue):
    """Non-executing stage-manager script marker or callout."""

    type: str = "memo"
    color: str = "#3A3A3C"


@dataclass
class OscCue(BaseCue):
    """Outgoing OSC command cue targeting a named OSC destination patch."""

    type: str = "osc"
    color: str = "#2B4C7E"
    osc_patch: str = "Main"
    osc_address: str = "/cue/1/go"
    osc_args: str = ""


CUE_CLASS_BY_TYPE: dict[str, type[BaseCue]] = {
    "audio": AudioCue,
    "video": VideoCue,
    "image": ImageCue,
    "text": TextCue,
    "light": LightCue,
    "chase": ChaseCue,
    "group": GroupCue,
    "start": StartCue,
    "fade": FadeCue,
    "devamp": DevampCue,
    "load": LoadCue,
    "stop": StopCue,
    "goto": GotoCue,
    "wait": WaitCue,
    "memo": MemoCue,
    "osc": OscCue,
}


def default_vignette() -> dict[str, Any]:
    """Default vignette configuration for a ProjectionSurface."""
    return {
        "enabled": False,
        "style": "linear_sides",  # linear_sides | rounded_rect | soft_oval
        "size": 0.90,
        "width_scale": 1.0,
        "height_scale": 1.0,
        "sides": {"left": 0.15, "right": 0.15, "top": 0.15, "bottom": 0.15},
        "depth": 1.0,
        "softness": 0.20,
    }


@dataclass
class ProjectionSurface:
    """Deformable N x M projection mapping surface on a physical display."""

    id: str = "s-main-scrim"
    name: str = "Main Upstage Scrim"
    display_index: int = 1
    grid_rows: int = 2
    grid_cols: int = 2
    control_points: list[list[dict[str, float]]] = field(default_factory=default_control_points)
    edge_blend: dict[str, float] = field(
        default_factory=lambda: {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}
    )
    vignette: dict[str, Any] = field(default_factory=default_vignette)


@dataclass
class PatchedFixture:
    """A single DMX fixture patched to an Art-Net universe and start address."""

    channel_num: int
    label: str
    profile_id: str
    universe: int = 0
    dmx_address: int = 1


@dataclass
class StageZone:
    """Calibrated 16-bit pan/tilt preset (Position Palette) for moving heads."""

    id: str
    name: str
    pan_16bit: int = 32768
    tilt_16bit: int = 16384
    fixture_positions: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class FixtureGroup:
    """Named selection group of patched channel numbers."""

    id: str
    name: str
    channel_nums: list[int] = field(default_factory=list)


@dataclass
class ChasePreset:
    """Reusable library chase preset stored in the show."""

    id: str
    name: str
    step_duration_ms: int = 1000
    crossfade_ms: int = 250
    fade_curve: str = FadeCurve.LINEAR.value
    steps: list[dict[str, dict[str, Any]]] = field(default_factory=list)


def default_global_transform() -> dict[str, Any]:
    return {
        "scale_x": 1.0,
        "scale_y": 1.0,
        "rotation_deg": 0.0,
        "flip_h": False,
        "flip_v": False,
        "crop_top": 0.0,
        "crop_bottom": 0.0,
        "crop_left": 0.0,
        "crop_right": 0.0,
        "translate_x": 0.0,
        "translate_y": 0.0,
    }


@dataclass
class ShowSettings:
    """Global show appliance settings persisted in .cueshow."""

    artnet_interface_ip: str = "0.0.0.0"
    artnet_subnet_mask: str = "255.255.255.0"
    panic_fade_ms: int = 1500
    double_esc_blackout_lights: bool = False
    go_hotkey: str = ""
    stop_hotkey: str = ""
    prev_cue_hotkey: str = ""
    next_cue_hotkey: str = ""
    show_locked: bool = False
    auto_number_cues: bool = True
    go_debounce_ms: int = 500
    autosave_interval_s: int = 60
    default_fade_ms: int = 1500
    default_fade_curve: str = FadeCurve.S_CURVE.value
    default_fade_audio_db: float = -60.0
    default_fade_video_opacity: float = 0.0
    default_fade_stop: bool = False
    default_audio_gain_db: float = 0.0
    default_audio_fade_in_ms: int = 0
    default_audio_fade_out_ms: int = 0
    default_follow_mode: str = FollowMode.NONE.value
    default_follow_by_type: dict[str, str] = field(default_factory=dict)
    osc_patches: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {"Main": {"host": "127.0.0.1", "port": 53000}}
    )
    default_light_fade_ms: int = 1000
    artnet_targets: dict[str, str] = field(default_factory=lambda: {"0": "192.168.0.123"})
    audition_audio_device: str = "default"
    audition_video_display: int = -1
    audio_buses: dict[str, str] = field(
        default_factory=lambda: {
            "Main L/R": "default",
        }
    )
    audio_bus_delays: dict[str, dict[str, Any]] = field(default_factory=dict)
    global_video_transform: dict[str, Any] = field(default_factory=default_global_transform)
    global_color_fx: dict[str, Any] = field(default_factory=default_color_fx)
    favorite_colors: list[list[int]] = field(default_factory=list)
    web_remote_port: int = 7777
    web_remote_pin_enabled: bool = False
    web_remote_users: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SpecialLXCue:
    """Latching lighting overlay cue independent of Cue List, Stop, Panic, and Blackout."""

    id: str = field(default_factory=new_cue_id)
    name: str = "Special LX"
    duration_ms: int = 1000
    fade_curve: str = FadeCurve.S_CURVE.value
    fixture_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    row_color: str | None = None
    hotkey: str | None = None
    osc_trigger: str | None = None
    midi_trigger: dict[str, Any] | None = None


@dataclass
class Show:
    """Root show file model serialized to .cueshow JSON."""

    schema_version: str = SCHEMA_VERSION
    show_name: str = "Untitled Show"
    settings: ShowSettings = field(default_factory=ShowSettings)
    surfaces: list[ProjectionSurface] = field(default_factory=lambda: [ProjectionSurface()])
    patch: list[PatchedFixture] = field(default_factory=list)
    zones: list[StageZone] = field(
        default_factory=lambda: [
            StageZone(id="zone-cs", name="Center Stage", pan_16bit=32768, tilt_16bit=16384),
            StageZone(id="zone-podium", name="Podium", pan_16bit=45000, tilt_16bit=22000),
            StageZone(id="zone-back", name="Back Wall", pan_16bit=32768, tilt_16bit=8192),
        ]
    )
    fixture_groups: list[FixtureGroup] = field(default_factory=list)
    chase_presets: list[ChasePreset] = field(default_factory=list)
    custom_profiles: list[dict[str, Any]] = field(default_factory=list)
    cards_grid: dict[str, Any] = field(
        default_factory=lambda: {"rows": 3, "cols": 4, "slots": []}
    )
    joystick_slots: list[dict[str, Any]] = field(default_factory=list)
    special_lx_cues: list[SpecialLXCue] = field(default_factory=list)
    cues: list[BaseCue] = field(default_factory=list)

    def get_special_lx(self, special_id: str | None) -> SpecialLXCue | None:
        """Look up a SpecialLXCue by its immutable UUIDv4."""
        if not special_id:
            return None
        for sp in self.special_lx_cues:
            if sp.id == special_id:
                return sp
        return None

    def unique_special_name(self, base_name: str, exclude_id: str | None = None) -> str:
        """Return base_name or a disambiguated '<base_name> (N)' unique among special_lx_cues."""
        base = base_name.strip() or "Special LX"
        existing = {
            sp.name.strip().lower()
            for sp in self.special_lx_cues
            if sp.id != exclude_id and sp.name.strip()
        }
        if base.lower() not in existing:
            return base
        idx = 2
        while f"{base} ({idx})".lower() in existing:
            idx += 1
        return f"{base} ({idx})"

    def get_cue(self, cue_id: str | None) -> BaseCue | None:
        """Look up a cue by its immutable UUIDv4."""
        if not cue_id:
            return None
        for cue in self.cues:
            if cue.id == cue_id:
                return cue
        return None

    def cue_index(self, cue_id: str | None) -> int:
        """Return the zero-based index of a cue ID, or -1 if absent."""
        if not cue_id:
            return -1
        for idx, cue in enumerate(self.cues):
            if cue.id == cue_id:
                return idx
        return -1

    def parent_group_of(self, cue_id: str | None) -> GroupCue | None:
        """Return the GroupCue containing cue_id, or None if top-level."""
        if not cue_id:
            return None
        for cue in self.cues:
            if isinstance(cue, GroupCue) and cue_id in cue.children:
                return cue
        return None

    def remove_from_all_groups(self, cue_id: str | None) -> None:
        """Remove cue_id from any GroupCue.children lists."""
        if not cue_id:
            return
        for cue in self.cues:
            if isinstance(cue, GroupCue) and cue_id in cue.children:
                cue.children = [cid for cid in cue.children if cid != cue_id]

    def group_effective_duration_ms(self, group: GroupCue) -> int:
        """Compute effective duration for a GroupCue (Timeline span vs Playlist total)."""
        children = [self.get_cue(cid) for cid in group.children]
        valid = [c for c in children if c is not None]
        if not valid:
            return max(0, int(group.duration_ms))
        mode = normalize_group_mode(group.mode)
        if mode == GroupMode.PLAYLIST.value:
            return sum(
                max(0, c.pre_wait_ms) + effective_cue_duration_ms(c) + max(0, c.post_wait_ms) for c in valid
            )
        if mode == GroupMode.FIRE_FIRST_AND_ENTER.value:
            return max(0, valid[0].pre_wait_ms) + effective_cue_duration_ms(valid[0])
        return max(max(0, c.pre_wait_ms) + effective_cue_duration_ms(c) for c in valid)

    def is_number_taken(self, number: str, exclude_id: str | None = None) -> bool:
        """Return True if a non-empty cue number is already assigned to another cue."""
        norm = number.strip()
        if not norm:
            return False
        return any(c.id != exclude_id and c.number.strip() == norm for c in self.cues)

    def is_name_taken(self, name: str, exclude_id: str | None = None) -> bool:
        """Return True if a cue name is already assigned to another cue (case-insensitive)."""
        norm = name.strip().lower()
        if not norm:
            return False
        return any(c.id != exclude_id and c.name.strip().lower() == norm for c in self.cues)

    def unique_cue_name(self, base_name: str, exclude_id: str | None = None) -> str:
        """Return base_name or a disambiguated '<base_name> (N)' that is unique in this show."""
        base = base_name.strip() or "Untitled Cue"
        if not self.is_name_taken(base, exclude_id=exclude_id):
            return base
        idx = 2
        while self.is_name_taken(f"{base} ({idx})", exclude_id=exclude_id):
            idx += 1
        return f"{base} ({idx})"

    def next_cue_number(self) -> str:
        """Suggest the next sequential integer cue number (or '' when auto_number_cues is False)."""
        if not self.settings.auto_number_cues:
            return ""
        highest = 0.0
        for cue in self.cues:
            try:
                num = float(cue.number)
                if num > highest and num < float("inf"):
                    highest = num
            except (TypeError, ValueError):
                continue
        candidate = str(int(highest) + 1)
        while self.is_number_taken(candidate):
            highest += 1
            candidate = str(int(highest) + 1)
        return candidate


def cue_from_dict(data: dict[str, Any]) -> BaseCue:
    """Instantiate the concrete cue dataclass matching data['type']."""
    cue_type = str(data.get("type", "memo")).lower()
    cls = CUE_CLASS_BY_TYPE.get(cue_type, MemoCue)
    valid_fields = {f_name for f_name in cls.__dataclass_fields__}
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    filtered["type"] = cue_type if cue_type in CUE_CLASS_BY_TYPE else "memo"
    if cls is LightCue and "joystick_armed" not in filtered and data.get("joystick_mode") == "arm":
        filtered["joystick_armed"] = True
    return cls(**filtered)


def show_to_dict(show: Show) -> dict[str, Any]:
    """Convert a Show instance to a JSON-serializable dictionary."""
    return asdict(show)


def show_from_dict(data: dict[str, Any]) -> Show:
    """Hydrate a Show dataclass hierarchy from a parsed .cueshow JSON dictionary."""
    settings_data = data.get("settings") or {}
    valid_settings = {f_name for f_name in ShowSettings.__dataclass_fields__}
    settings = ShowSettings(**{k: v for k, v in settings_data.items() if k in valid_settings})

    surfaces = [
        ProjectionSurface(
            **{k: v for k, v in s.items() if k in ProjectionSurface.__dataclass_fields__}
        )
        for s in (data.get("surfaces") or [])
    ] or [ProjectionSurface()]

    patch = [
        PatchedFixture(**{k: v for k, v in p.items() if k in PatchedFixture.__dataclass_fields__})
        for p in (data.get("patch") or [])
    ]

    zones = [
        StageZone(**{k: v for k, v in z.items() if k in StageZone.__dataclass_fields__})
        for z in (data.get("zones") or [])
    ]

    groups = [
        FixtureGroup(**{k: v for k, v in g.items() if k in FixtureGroup.__dataclass_fields__})
        for g in (data.get("fixture_groups") or [])
    ]

    chase_presets = [
        ChasePreset(**{k: v for k, v in cp.items() if k in ChasePreset.__dataclass_fields__})
        for cp in (data.get("chase_presets") or [])
    ]

    custom_profiles = list(data.get("custom_profiles") or [])
    raw_cards = data.get("cards_grid")
    cards_grid = (
        dict(raw_cards)
        if isinstance(raw_cards, dict)
        else {"rows": 3, "cols": 4, "slots": []}
    )
    raw_joystick = data.get("joystick_slots")
    joystick_slots = [dict(s) for s in raw_joystick if isinstance(s, dict)] if isinstance(raw_joystick, list) else []

    special_lx_cues = [
        SpecialLXCue(
            **{k: v for k, v in sp.items() if k in SpecialLXCue.__dataclass_fields__}
        )
        for sp in (data.get("special_lx_cues") or [])
        if isinstance(sp, dict)
    ]

    cues = [cue_from_dict(c) for c in (data.get("cues") or [])]

    return Show(
        schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
        show_name=str(data.get("show_name", "Untitled Show")),
        settings=settings,
        surfaces=surfaces,
        patch=patch,
        zones=zones,
        fixture_groups=groups,
        chase_presets=chase_presets,
        custom_profiles=custom_profiles,
        cards_grid=cards_grid,
        joystick_slots=joystick_slots,
        special_lx_cues=special_lx_cues,
        cues=cues,
    )


def make_relative_media_path(file_path: str | Path, project_root: str | Path) -> str:
    """Store media paths relative to the .cueshow project root when possible."""
    src = Path(file_path).resolve()
    root = Path(project_root).resolve()
    try:
        return src.relative_to(root).as_posix()
    except ValueError:
        return str(file_path)


def resolve_media_path(file_path: str | None, project_root: str | Path | None) -> Path | None:
    """Resolve a relative or absolute cue media path against the project directory."""
    if not file_path:
        return None
    p = Path(file_path)
    if p.is_absolute() or project_root is None:
        return p
    return (Path(project_root).resolve() / p).resolve()


def autosave_path(show_path: str | Path) -> Path:
    """Return the sidecar .cueshow.autosave path for a show file."""
    p = Path(show_path)
    return p.with_name(f"{p.name}.autosave")


def save_show(show: Show, path: str | Path) -> Path:
    """Atomically write a Show to disk in .cueshow JSON format."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    payload = json.dumps(show_to_dict(show), indent=2)
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(target)
    return target


def load_show(path: str | Path) -> Show:
    """Load and validate a .cueshow JSON file."""
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    return show_from_dict(data)


def create_default_show() -> Show:
    """Build a clean empty default show (no placeholder fixtures or cues)."""
    show = Show(show_name="New ShowCue Production")
    show.patch = []
    show.fixture_groups = []
    show.cues = []
    return show
