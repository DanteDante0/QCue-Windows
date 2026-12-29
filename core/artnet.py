"""40Hz multi-universe Art-Net DMX512 engine with HTP/LTP merging and virtual dimmers."""

from __future__ import annotations

import colorsys
import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import struct
import threading
import time
from typing import Any, Callable

from core.show_model import FadeCurve, PatchedFixture, Show


ARTNET_PORT = 6454
ARTNET_HEADER = b"Art-Net\x00"
ARTNET_OPCODE_DMX = 0x5000
ARTNET_PROT_VER = 14
TICK_PERIOD_NS = 25_000_000  # 40 Hz (25.0 ms)
HEARTBEAT_NS = 1_000_000_000  # 1 Hz static heartbeat

DIMMER_ROLES = frozenset({"dimmer", "intensity"})
COLOR_ROLES = frozenset({"red", "green", "blue", "white", "amber", "uv"})
COLOR_INDEX_BY_ROLE = {"red": 0, "green": 1, "blue": 2, "white": 3, "amber": 4, "uv": 5}
PAN_TILT_ROLES = frozenset({"pan_coarse", "pan_fine", "tilt_coarse", "tilt_fine"})
STANDARD_CHANNEL_ROLES = [
    "dimmer",
    "red",
    "green",
    "blue",
    "white",
    "amber",
    "uv",
    "strobe",
    "shutter",
    "sound_mode",
    "auto_mode",
    "program_speed",
    "color_macro",
    "gobo",
    "prism",
    "focus",
    "zoom",
    "pan_coarse",
    "pan_fine",
    "tilt_coarse",
    "tilt_fine",
    "control_reset",
    "raw",
]


def smoothstep(p: float) -> float:
    """S-curve easing function for smooth theatrical fades."""
    p = max(0.0, min(1.0, p))
    return p * p * (3.0 - 2.0 * p)


def ease_value(start: float, target: float, progress: float, curve: str) -> float:
    """Interpolate between start and target using linear or S-curve easing."""
    p = max(0.0, min(1.0, progress))
    if curve == FadeCurve.S_CURVE.value:
        p = smoothstep(p)
    return start + (target - start) * p


def hsv_to_rgbwauv(h_deg: float, s: float, v: float = 1.0) -> list[int]:
    """Convert HSV (hue 0-360, sat 0-1, val 0-1) into 6-channel [R, G, B, W, A, UV] 0-255."""
    h = (h_deg % 360.0) / 360.0
    s = max(0.0, min(1.0, s))
    v = max(0.0, min(1.0, v))
    r, g, b = colorsys.hsv_to_rgb(h, s, v)

    # Extract neutral white from minimum RGB component; derive amber from warm red+green
    white = min(r, g, b) * 0.65
    amber = max(0.0, min(r, g * 1.4) - white) * 0.8 if (h_deg <= 70.0 or h_deg >= 330.0) else 0.0
    uv = max(0.0, (b - max(r, g) * 0.5)) * 0.6 if 240.0 <= (h_deg % 360.0) <= 310.0 else 0.0

    vals = [r, g, b, white, amber, uv]
    return [max(0, min(255, int(round(x * 255.0)))) for x in vals]


def split_16bit(value_16bit: int) -> tuple[int, int]:
    """Split an unsigned 16-bit integer (0-65535) into (coarse, fine) DMX bytes."""
    clamped = max(0, min(65535, int(value_16bit)))
    return (clamped >> 8) & 0xFF, clamped & 0xFF


def build_artdmx_packet(universe: int, sequence: int, dmx_data: bytes | bytearray) -> bytes:
    """Build a spec-compliant 530-byte ArtDmx UDP packet."""
    if len(dmx_data) != 512:
        padded = bytearray(512)
        n = min(512, len(dmx_data))
        padded[:n] = dmx_data[:n]
        payload = bytes(padded)
    else:
        payload = bytes(dmx_data)

    seq_byte = sequence % 256
    if seq_byte == 0:
        seq_byte = 1

    return (
        struct.pack("<8sH", ARTNET_HEADER, ARTNET_OPCODE_DMX)
        + struct.pack(">HBB", ARTNET_PROT_VER, seq_byte, 0)
        + struct.pack("<H", universe & 0x7FFF)
        + struct.pack(">H512s", 512, payload)
    )


def load_fixture_profiles(profiles_path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load fixture personality definitions keyed by profile id."""
    if profiles_path is None:
        profiles_path = Path(__file__).resolve().parent.parent / "fixtures" / "profiles.json"
    raw = json.loads(Path(profiles_path).read_text(encoding="utf-8"))
    return {p["id"]: p for p in raw.get("profiles", [])}


def save_fixture_profile(
    profile: dict[str, Any],
    profiles_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Persist or update a fixture profile in fixtures/profiles.json and return all profiles."""
    if profiles_path is None:
        profiles_path = Path(__file__).resolve().parent.parent / "fixtures" / "profiles.json"
    target = Path(profiles_path)
    raw = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"profiles": []}
    profiles_list = [p for p in raw.get("profiles", []) if p.get("id") != profile["id"]]
    profiles_list.append(profile)
    target.write_text(json.dumps({"profiles": profiles_list}, indent=2) + "\n", encoding="utf-8")
    return {p["id"]: p for p in profiles_list}


@dataclass
class _ActiveLightCue:
    """Internal runtime state of a running or held LightCue."""

    cue_id: str
    started_ns: int
    fade_time_ms: int
    fade_curve: str
    target_states: dict[str, dict[str, Any]]
    start_channel_values: dict[tuple[int, int], int] = field(default_factory=dict)
    order_seq: int = 0
    paused: bool = False
    paused_elapsed_ns: int = 0


@dataclass
class _ActiveChaseCue:
    cue_id: str
    started_ns: int
    step_duration_ms: int
    crossfade_ms: int
    fade_curve: str
    steps: list[dict[str, dict[str, Any]]]
    order_seq: int = 0
    paused: bool = False
    paused_elapsed_ns: int = 0


@dataclass
class _ActiveSpecialLX:
    special_id: str
    order_seq: int
    target_states: dict[str, dict[str, Any]]
    fade_time_ms: int
    fade_curve: str
    active: bool
    transition_start_ns: int
    transition_start_weight: float


class ArtNetEngine:
    """40Hz multi-universe Art-Net DMX output engine with HTP/LTP and virtual dimmers."""

    def __init__(
        self,
        profiles: dict[str, dict[str, Any]] | None = None,
        packet_sink: Callable[[int, bytes, str], None] | None = None,
        enable_socket: bool = True,
    ) -> None:
        self._profiles = profiles if profiles is not None else load_fixture_profiles()
        self._packet_sink = packet_sink
        self._enable_socket = enable_socket
        self._lock = threading.RLock()

        self._show: Show | None = None
        self._universes: dict[int, bytearray] = {0: bytearray(512)}
        self._last_sent_universes: dict[int, bytes] = {}
        self._sequences: dict[int, int] = {}
        self._last_heartbeat_ns: dict[int, int] = {}

        # Lighting arbitration layers
        self._active_cues: dict[str, _ActiveLightCue] = {}
        self._active_chases: dict[str, _ActiveChaseCue] = {}
        self._ltp_order_counter = 0
        self._live_overrides: dict[str, dict[str, Any]] = {}
        self._followspot_overrides: dict[str, dict[str, Any]] = {}
        self._active_specials: dict[str, _ActiveSpecialLX] = {}
        self._special_order_counter: int = 0
        self._locate_channels: set[int] = set()
        self._home_pan_16bit: int | None = None
        self._home_tilt_16bit: int | None = None
        self._grand_master: float = 1.0
        self._stage_blackout: bool = False

        # Dimmer-only panic fade state
        self._panic_active: bool = False
        self._panic_start_ns: int = 0
        self._panic_duration_ms: int = 1500
        self._panic_dimmer_scale: float = 1.0
        self._panic_saved_dimmers: dict[str, dict[str, Any]] = {}

        # Network & thread lifecycle
        self._sock: socket.socket | None = None
        self._interface_ip: str = "0.0.0.0"
        self._targets: dict[int, str] = {0: "192.168.0.123"}
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None
        self._packets_sent: int = 0
        self._on_status_change: Callable[[bool, str | None], None] | None = None
        self._pre_frame_callback: Callable[[int], None] | None = None

    @property
    def profiles(self) -> dict[str, dict[str, Any]]:
        """Return loaded fixture personality definitions."""
        return self._profiles

    @property
    def packets_sent(self) -> int:
        """Total ArtDmx packets emitted since start."""
        with self._lock:
            return self._packets_sent

    @property
    def last_error(self) -> str | None:
        """Most recent socket error string, or None when healthy."""
        with self._lock:
            return self._last_error

    @property
    def is_running(self) -> bool:
        """True while the 40Hz background thread is active."""
        return self._running

    def set_status_callback(self, cb: Callable[[bool, str | None], None] | None) -> None:
        """Register callback invoked when socket health changes."""
        self._on_status_change = cb

    def set_pre_frame_callback(self, cb: Callable[[int], None] | None) -> None:
        """Register callback invoked at the start of every 40Hz Art-Net frame (outside lock)."""
        self._pre_frame_callback = cb

    def configure_from_show(self, show: Show) -> None:
        """Bind patch, custom profiles, universes, and network settings from a Show model."""
        with self._lock:
            self._show = show
            for cp in getattr(show, "custom_profiles", []) or []:
                if isinstance(cp, dict) and cp.get("id"):
                    self._profiles[str(cp["id"])] = dict(cp)
            self._interface_ip = show.settings.artnet_interface_ip or "0.0.0.0"
            parsed_targets: dict[int, str] = {}
            for k, ip in (show.settings.artnet_targets or {"0": "192.168.0.123"}).items():
                try:
                    parsed_targets[int(k)] = str(ip)
                except (TypeError, ValueError):
                    continue
            self._targets = parsed_targets or {0: "192.168.0.123"}

            universes = {0}
            for fx in show.patch:
                universes.add(max(0, int(fx.universe)))
            for u in parsed_targets:
                universes.add(max(0, u))
            for u in universes:
                self._universes.setdefault(u, bytearray(512))

    def start(self) -> None:
        """Start the 40Hz Art-Net output worker thread."""
        with self._lock:
            if self._running:
                return
            self._open_socket()
            self._running = True
            self._thread = threading.Thread(
                target=self._worker_loop, name="ShowCue-ArtNet40Hz", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop the 40Hz worker thread and close UDP socket."""
        with self._lock:
            self._running = False
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _open_socket(self) -> None:
        if not self._enable_socket:
            return
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if self._interface_ip and self._interface_ip not in ("0.0.0.0", "127.0.0.1"):
                try:
                    sock.bind((self._interface_ip, 0))
                except OSError:
                    # Fallback to ephemeral wildcard bind when dedicated NIC is offline
                    sock.bind(("0.0.0.0", 0))
            self._sock = sock
            self._last_error = None
        except OSError as exc:
            self._sock = None
            self._last_error = str(exc)

    def set_grand_master(self, level: float) -> None:
        """Set Grand Master dimmer scale (0.0 to 1.0)."""
        with self._lock:
            self._grand_master = max(0.0, min(1.0, float(level)))

    def get_grand_master(self) -> float:
        """Return current Grand Master dimmer scale (0.0 to 1.0)."""
        with self._lock:
            return self._grand_master

    def set_stage_blackout(self, enabled: bool) -> None:
        """Toggle non-destructive lighting blackout independently of cue state."""
        with self._lock:
            self._stage_blackout = bool(enabled)

    def set_locate_channels(self, channel_nums: set[int]) -> None:
        """Highlight selected fixtures at full white/center for stage calibration."""
        with self._lock:
            self._locate_channels = set(channel_nums)
            if self._locate_channels:
                self._panic_active = False
                self._panic_dimmer_scale = 1.0

    def reset_for_show(self, show: Show) -> None:
        """Full state reset when switching shows (prevents stale DMX/Special/Profile leaks)."""
        with self._lock:
            self._active_cues.clear()
            self._active_chases.clear()
            self._active_specials.clear()
            self._live_overrides.clear()
            self._followspot_overrides.clear()
            self._locate_channels.clear()
            self._panic_active = False
            self._panic_dimmer_scale = 1.0
            self._panic_saved_dimmers.clear()
            self._panic_paused_cues.clear() if hasattr(self, "_panic_paused_cues") else None
            self._universes = {0: bytearray(512)}
            self._last_sent_universes.clear()
            self._last_heartbeat_ns.clear()
            self._profiles = load_fixture_profiles()
            self.configure_from_show(show)

    def set_live_override(self, channel_num: int, state: dict[str, Any]) -> None:
        """Apply immediate inspector values (slider/HSV/Stage Pad) over active cues."""
        with self._lock:
            self._panic_active = False
            self._panic_dimmer_scale = 1.0
            self._live_overrides[str(channel_num)] = copy.deepcopy(state)

    def get_live_override(self, channel_num: int) -> dict[str, Any]:
        """Return the current manual override dictionary for channel_num, if any."""
        with self._lock:
            return dict(self._live_overrides.get(str(channel_num), {}))

    def clear_live_overrides(self) -> None:
        """Clear manual LightInspector overrides."""
        with self._lock:
            self._live_overrides.clear()

    def set_followspot_override(self, channel_num: int, state: dict[str, Any] | None) -> None:
        """Apply selective followspot overrides that persist across LightCue changes."""
        with self._lock:
            key = str(channel_num)
            if not state:
                self._followspot_overrides.pop(key, None)
            else:
                self._followspot_overrides[key] = dict(state)

    def get_followspot_override(self, channel_num: int) -> dict[str, Any]:
        """Return active followspot override dict for channel_num, if any."""
        with self._lock:
            return dict(self._followspot_overrides.get(str(channel_num), {}))

    def clear_followspot_overrides(self) -> None:
        """Clear all followspot channel overrides."""
        with self._lock:
            self._followspot_overrides.clear()

    def has_active_followspots(self) -> bool:
        """Return True if any fixture currently has live followspot overrides."""
        with self._lock:
            return bool(self._followspot_overrides)

    def _special_weight(self, sp: _ActiveSpecialLX, now_ns: int) -> tuple[float, bool]:
        """Return (weight in [0.0, 1.0], finished_fade_out) for a Special LX overlay."""
        target_w = 1.0 if sp.active else 0.0
        if sp.fade_time_ms <= 0:
            return target_w, (not sp.active)
        elapsed_ms = max(0.0, (now_ns - sp.transition_start_ns) / 1_000_000.0)
        prog = min(1.0, elapsed_ms / sp.fade_time_ms)
        w = ease_value(sp.transition_start_weight, target_w, prog, sp.fade_curve)
        w = max(0.0, min(1.0, float(w)))
        return w, ((not sp.active) and prog >= 1.0)

    def set_special_lx_active(
        self,
        special_id: str,
        active: bool,
        target_states: dict[str, dict[str, Any]] | None = None,
        fade_time_ms: int = 1000,
        fade_curve: str = FadeCurve.S_CURVE.value,
        now_ns: int | None = None,
    ) -> bool:
        """Toggle a Special LX overlay ON or OFF with smooth fade-in / fade-out."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        dur = max(0, int(fade_time_ms))
        with self._lock:
            existing = self._active_specials.get(special_id)
            cur_w = self._special_weight(existing, now)[0] if existing is not None else 0.0
            if active:
                self._special_order_counter += 1
                states = copy.deepcopy(target_states) if target_states is not None else (
                    copy.deepcopy(existing.target_states) if existing is not None else {}
                )
                self._active_specials[special_id] = _ActiveSpecialLX(
                    special_id=special_id,
                    order_seq=self._special_order_counter,
                    target_states={str(k): dict(v) for k, v in states.items()},
                    fade_time_ms=dur,
                    fade_curve=fade_curve,
                    active=True,
                    transition_start_ns=now,
                    transition_start_weight=cur_w,
                )
                return True
            if existing is None:
                return False
            if dur <= 0 or cur_w <= 0.0:
                self._active_specials.pop(special_id, None)
                return False
            existing.active = False
            existing.fade_time_ms = dur
            existing.fade_curve = fade_curve
            existing.transition_start_ns = now
            existing.transition_start_weight = cur_w
            return False

    def update_special_lx_states(
        self, special_id: str, target_states: dict[str, dict[str, Any]]
    ) -> None:
        """Update target fixture states of an active/fading Special LX in place."""
        with self._lock:
            sp = self._active_specials.get(special_id)
            if sp is not None:
                sp.target_states = {str(k): copy.deepcopy(v) for k, v in target_states.items()}

    def remove_special_lx(self, special_id: str) -> None:
        """Immediately remove a Special LX from DMX arbitration."""
        with self._lock:
            self._active_specials.pop(special_id, None)

    def clear_special_lx(self) -> None:
        """Clear all active Special LX overlays (used only on show switch/reset)."""
        with self._lock:
            self._active_specials.clear()

    def is_special_lx_active(self, special_id: str) -> bool:
        """Return True if special_id is currently latched ON."""
        with self._lock:
            sp = self._active_specials.get(special_id)
            return bool(sp is not None and sp.active)

    def active_special_lx_ids(self) -> list[str]:
        """Return IDs of currently latched-ON Special LX cues in trigger order."""
        with self._lock:
            active_list = [sp for sp in self._active_specials.values() if sp.active]
            active_list.sort(key=lambda sp: sp.order_seq)
            return [sp.special_id for sp in active_list]

    def get_fixture_current_pan_tilt(self, channel_num: int) -> tuple[int, int]:
        """Read current live 16-bit Pan/Tilt from the universe buffer (or Home default)."""
        with self._lock:
            default_pan = 32768 if self._home_pan_16bit is None else int(self._home_pan_16bit)
            default_tilt = 16384 if self._home_tilt_16bit is None else int(self._home_tilt_16bit)
            if self._show is None:
                return default_pan, default_tilt
            fx = next((f for f in self._show.patch if f.channel_num == channel_num), None)
            if fx is None:
                return default_pan, default_tilt
            profile = self._profiles.get(fx.profile_id)
            if not profile:
                return default_pan, default_tilt
            buf = self._universes.get(max(0, int(fx.universe)))
            if buf is None:
                return default_pan, default_tilt
            base = max(0, int(fx.dmx_address) - 1)
            pc = pf = tc = tf = None
            for ch in profile.get("channels", []):
                role = str(ch.get("role", "raw"))
                idx = base + int(ch.get("offset", 0))
                if not (0 <= idx < 512):
                    continue
                if role == "pan_coarse":
                    pc = buf[idx]
                elif role == "pan_fine":
                    pf = buf[idx]
                elif role == "tilt_coarse":
                    tc = buf[idx]
                elif role == "tilt_fine":
                    tf = buf[idx]
            pan = ((pc << 8) | (pf or 0)) if pc is not None else default_pan
            tilt = ((tc << 8) | (tf or 0)) if tc is not None else default_tilt
            return max(0, min(65535, pan)), max(0, min(65535, tilt))

    def get_fixture_current_role_value(self, channel_num: int, role: str, default: int = 0) -> int:
        """Read current 8-bit value for a fixture channel role from the universe buffer."""
        with self._lock:
            if self._show is None:
                return default
            fx = next((f for f in self._show.patch if f.channel_num == channel_num), None)
            if fx is None:
                return default
            profile = self._profiles.get(fx.profile_id)
            if not profile:
                return default
            buf = self._universes.get(max(0, int(fx.universe)))
            if buf is None:
                return default
            base = max(0, int(fx.dmx_address) - 1)
            for ch in profile.get("channels", []):
                if str(ch.get("role", "")) == role:
                    idx = base + int(ch.get("offset", 0))
                    if 0 <= idx < 512:
                        return int(buf[idx])
            return default

    def _pan_tilt_channel_keys(self) -> set[tuple[int, int]]:
        keys: set[tuple[int, int]] = set()
        if self._show is None:
            return keys
        for fixture in self._show.patch:
            profile = self._profiles.get(fixture.profile_id)
            if not profile:
                continue
            base = max(0, int(fixture.dmx_address) - 1)
            uni = max(0, int(fixture.universe))
            for ch in profile.get("channels", []):
                role = str(ch.get("role", "raw"))
                if role in PAN_TILT_ROLES:
                    idx = base + int(ch.get("offset", 0))
                    if 0 <= idx < 512:
                        keys.add((uni, idx))
        return keys

    def has_nonzero_channels(self, ignore_pan_tilt: bool = True) -> bool:
        """Return True if any DMX output channel is currently non-zero."""
        with self._lock:
            skip = self._pan_tilt_channel_keys() if ignore_pan_tilt else set()
            for uni, buf in self._universes.items():
                for idx, val in enumerate(buf):
                    if val != 0 and (uni, idx) not in skip:
                        return True
            return False

    def zero_all_lights(self, ignore_pan_tilt: bool = True) -> int:
        """Immediately zero all DMX channels (optionally preserving Pan/Tilt) and transmit."""
        now = time.monotonic_ns()
        sent_count = 0
        with self._lock:
            skip = self._pan_tilt_channel_keys() if ignore_pan_tilt else set()
            self._active_cues.clear()
            self._active_chases.clear()
            self._live_overrides.clear()
            self._followspot_overrides.clear()
            self._active_specials.clear()
            self._locate_channels.clear()
            for uni, buf in self._universes.items():
                for idx in range(512):
                    if (uni, idx) not in skip:
                        buf[idx] = 0
                payload = bytes(buf)
                seq = (self._sequences.get(uni, 0) % 255) + 1
                self._sequences[uni] = seq
                packet = build_artdmx_packet(uni, seq, payload)
                target_ip = self._targets.get(uni, self._targets.get(0, "192.168.0.123"))
                if self._packet_sink is not None:
                    self._packet_sink(uni, packet, target_ip)
                elif self._sock is not None:
                    try:
                        self._sock.sendto(packet, (target_ip, ARTNET_PORT))
                    except OSError:
                        pass
                self._last_sent_universes[uni] = payload
                self._last_heartbeat_ns[uni] = now
                self._packets_sent += 1
                sent_count += 1
        return sent_count

    def set_home_pan_tilt(self, pan_16bit: int | None, tilt_16bit: int | None) -> None:
        """Set default 16-bit Home Pan/Tilt used when no cue or override controls a mover."""
        with self._lock:
            self._home_pan_16bit = None if pan_16bit is None else max(0, min(65535, int(pan_16bit)))
            self._home_tilt_16bit = None if tilt_16bit is None else max(0, min(65535, int(tilt_16bit)))

    def trigger_light_cue(
        self,
        cue_id: str,
        fixture_states: dict[str, dict[str, Any]],
        fade_time_ms: int = 0,
        fade_curve: str = FadeCurve.S_CURVE.value,
        now_ns: int | None = None,
    ) -> None:
        """Start or update a LightCue fade into the 40Hz arbitration engine."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            self._panic_active = False
            self._panic_dimmer_scale = 1.0
            self._ltp_order_counter += 1
            snapshot = self._snapshot_current_channels()
            self._live_overrides.clear()
            self._active_chases.clear()
            self._active_cues[cue_id] = _ActiveLightCue(
                cue_id=cue_id,
                started_ns=now,
                fade_time_ms=max(0, int(fade_time_ms)),
                fade_curve=fade_curve,
                target_states={str(k): copy.deepcopy(v) for k, v in fixture_states.items()},
                start_channel_values=snapshot,
                order_seq=self._ltp_order_counter,
            )

    def pause_cue(self, cue_id: str, now_ns: int | None = None) -> None:
        """Freeze an active LightCue fade at its current progress."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            cue = self._active_cues.get(cue_id)
            if cue and not cue.paused:
                cue.paused = True
                cue.paused_elapsed_ns = max(0, now - cue.started_ns)

    def resume_cue(self, cue_id: str, now_ns: int | None = None) -> None:
        """Resume a paused LightCue fade from its held elapsed offset."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            cue = self._active_cues.get(cue_id)
            if cue and cue.paused:
                cue.started_ns = now - cue.paused_elapsed_ns
                cue.paused = False

    def stop_cue(self, cue_id: str) -> None:
        """Remove a LightCue or ChaseCue from active output arbitration."""
        with self._lock:
            self._active_cues.pop(cue_id, None)
            self._active_chases.pop(cue_id, None)

    def trigger_chase_cue(
        self,
        cue_id: str,
        steps: list[dict[str, dict[str, Any]]],
        step_duration_ms: int = 1000,
        crossfade_ms: int = 250,
        fade_curve: str = FadeCurve.LINEAR.value,
        now_ns: int | None = None,
    ) -> None:
        """Start a looping ChaseCue into the 40Hz Art-Net arbitration engine."""
        if not steps:
            return
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            self._panic_active = False
            self._panic_dimmer_scale = 1.0
            self._ltp_order_counter += 1
            self._live_overrides.clear()
            self._active_chases.clear()
            self._active_chases[cue_id] = _ActiveChaseCue(
                cue_id=cue_id,
                started_ns=now,
                step_duration_ms=max(0, int(step_duration_ms)),
                crossfade_ms=max(0, int(crossfade_ms)),
                fade_curve=fade_curve,
                steps=[{str(k): dict(v) for k, v in st.items()} for st in steps],
                order_seq=self._ltp_order_counter,
            )

    def pause_chase_cue(self, cue_id: str, now_ns: int | None = None) -> None:
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            ch = self._active_chases.get(cue_id)
            if ch and not ch.paused:
                ch.paused = True
                ch.paused_elapsed_ns = max(0, now - ch.started_ns)

    def resume_chase_cue(self, cue_id: str, now_ns: int | None = None) -> None:
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            ch = self._active_chases.get(cue_id)
            if ch and ch.paused:
                ch.started_ns = now - ch.paused_elapsed_ns
                ch.paused = False

    def has_active_chases(self) -> bool:
        """Return True if at least one ChaseCue (or preview chase) is currently running."""
        with self._lock:
            return bool(self._active_chases)

    def snapshot_universe(self, universe: int) -> bytes:
        """Return a thread-safe 512-byte copy of the current DMX universe buffer."""
        with self._lock:
            return bytes(self._universes.get(universe, b"\x00" * 512))

    def panic_fade(self, duration_ms: int = 1500, now_ns: int | None = None) -> None:
        """Fade ONLY dimmer/intensity channels to 0 while holding Pan/Tilt/Color stationary."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            self._panic_paused_cues: set[str] = set()
            # Freeze running cue fades so LTP attributes stay parked (remember which ones we paused)
            for cid, cue in self._active_cues.items():
                if not cue.paused:
                    cue.paused = True
                    cue.paused_elapsed_ns = max(0, now - cue.started_ns)
                    self._panic_paused_cues.add(cid)
            self._panic_saved_dimmers = {
                cid: {k: st.get("dimmer") for k, st in cue.target_states.items()}
                for cid, cue in self._active_cues.items()
            }
            if duration_ms <= 0:
                self.hard_blackout()
                return
            self._panic_active = True
            self._panic_start_ns = now
            self._panic_duration_ms = int(duration_ms)

    def cancel_panic(self) -> None:
        """Cancel dimmer-only panic fade and restore pre-panic dimmer intensities."""
        with self._lock:
            self._panic_active = False
            self._panic_dimmer_scale = 1.0
            paused_by_panic = getattr(self, "_panic_paused_cues", set())
            for cid, cue in self._active_cues.items():
                saved = self._panic_saved_dimmers.get(cid, {})
                for k, dim in saved.items():
                    if k in cue.target_states and dim is not None:
                        cue.target_states[k]["dimmer"] = dim
                if cid in paused_by_panic:
                    cue.paused = False
            self._panic_saved_dimmers.clear()
            paused_by_panic.clear()

    def hard_blackout(self) -> None:
        """Instantaneous dimmer blackout while preserving last Pan/Tilt LTP positions."""
        with self._lock:
            self._panic_active = False
            self._panic_dimmer_scale = 0.0
            self._locate_channels.clear()
            self._live_overrides.clear()
            for cue in self._active_cues.values():
                for st in cue.target_states.values():
                    st["dimmer"] = 0
            self._active_chases.clear()
            self.evaluate_frame()

    def get_universe_snapshot(self, universe: int = 0) -> bytes:
        """Return a copy of the current 512-byte DMX buffer for a universe."""
        with self._lock:
            return bytes(self._universes.get(universe, bytearray(512)))

    def _snapshot_current_channels(self) -> dict[tuple[int, int], int]:
        snap: dict[tuple[int, int], int] = {}
        for uni, buf in self._universes.items():
            for idx, val in enumerate(buf):
                if val != 0:
                    snap[(uni, idx)] = val
        return snap

    def _resolve_fixture_slots(self, fixture: PatchedFixture) -> list[tuple[int, int, str]]:
        """Return [(universe, dmx_idx_0based, role), ...] for a PatchedFixture."""
        profile = self._profiles.get(fixture.profile_id)
        if not profile:
            return []
        base = max(0, int(fixture.dmx_address) - 1)
        uni = max(0, int(fixture.universe))
        slots: list[tuple[int, int, str]] = []
        for ch in profile.get("channels", []):
            idx = base + int(ch.get("offset", 0))
            if 0 <= idx < 512:
                slots.append((uni, idx, str(ch.get("role", "raw"))))
        return slots

    def register_profile(self, profile: dict[str, Any], persist: bool = True) -> None:
        """Register or update a custom fixture profile in memory (and optionally fixtures/profiles.json + Show)."""
        with self._lock:
            pid = str(profile["id"])
            self._profiles[pid] = dict(profile)
            if self._show is not None:
                existing = [p for p in self._show.custom_profiles if p.get("id") != pid]
                existing.append(dict(profile))
                self._show.custom_profiles = existing
        if persist:
            save_fixture_profile(profile)

    def _extract_target_role_value(
        self, state: dict[str, Any], role: str, offset: int
    ) -> int | None:
        if role in DIMMER_ROLES and state.get("dimmer") is not None:
            return max(0, min(255, int(state["dimmer"])))

        if role in COLOR_ROLES:
            rgbwauv = state.get("rgbwauv") or []
            c_idx = COLOR_INDEX_BY_ROLE[role]
            if c_idx < len(rgbwauv):
                return max(0, min(255, int(rgbwauv[c_idx])))
            return None

        if role == "pan_coarse" and state.get("pan_16bit") is not None:
            return split_16bit(state["pan_16bit"])[0]
        if role == "pan_fine" and state.get("pan_16bit") is not None:
            return split_16bit(state["pan_16bit"])[1]
        if role == "tilt_coarse" and state.get("tilt_16bit") is not None:
            return split_16bit(state["tilt_16bit"])[0]
        if role == "tilt_fine" and state.get("tilt_16bit") is not None:
            return split_16bit(state["tilt_16bit"])[1]

        raw_channels = state.get("raw_channels") or {}
        if str(offset) in raw_channels:
            return max(0, min(255, int(raw_channels[str(offset)])))

        extra_channels = state.get("extra_channels") or {}
        if role in extra_channels:
            return max(0, min(255, int(extra_channels[role])))
        return None

    def evaluate_frame(self, now_ns: int | None = None) -> dict[int, bytearray]:
        """Compute one complete DMX frame across all patched universes."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        with self._lock:
            if self._panic_active:
                elapsed_ms = (now - self._panic_start_ns) / 1_000_000.0
                if elapsed_ms >= self._panic_duration_ms:
                    self._panic_active = False
                    self._panic_dimmer_scale = 0.0
                    for cue in self._active_cues.values():
                        for st in cue.target_states.values():
                            st["dimmer"] = 0
                else:
                    p = elapsed_ms / max(1, self._panic_duration_ms)
                    self._panic_dimmer_scale = max(0.0, 1.0 - smoothstep(p))

            master_dimmer = 0.0 if self._stage_blackout else (self._grand_master * self._panic_dimmer_scale)

            for buf in self._universes.values():
                buf[:] = b"\x00" * 512

            if self._show is None:
                return self._universes

            ordered_cues = sorted(self._active_cues.values(), key=lambda c: c.order_seq)
            ordered_specials: list[tuple[_ActiveSpecialLX, float]] = []
            expired_specials: list[str] = []
            for sp in sorted(self._active_specials.values(), key=lambda s: s.order_seq):
                w, done_out = self._special_weight(sp, now)
                if done_out:
                    expired_specials.append(sp.special_id)
                elif w > 0.0:
                    ordered_specials.append((sp, w))
            for sid in expired_specials:
                self._active_specials.pop(sid, None)

            for fixture in self._show.patch:
                profile = self._profiles.get(fixture.profile_id)
                if not profile:
                    continue
                ch_key = str(fixture.channel_num)
                uni = max(0, int(fixture.universe))
                buf = self._universes.setdefault(uni, bytearray(512))
                base = max(0, int(fixture.dmx_address) - 1)
                role_slots = {
                    str(c.get("role", "raw")): base + int(c.get("offset", 0))
                    for c in profile.get("channels", [])
                }

                # Step 1: HTP merge dimmer for this fixture (also feeds virtual dimmers)
                htp_dimmer: int = 0
                has_dimmer_value = False
                for cue in ordered_cues:
                    st = cue.target_states.get(ch_key)
                    if not st or st.get("dimmer") is None:
                        continue
                    has_dimmer_value = True
                    target_dim = max(0, min(255, int(st["dimmer"])))
                    progress = self._cue_progress(cue, now)
                    # Determine start dimmer
                    dim_slot = next(
                        (
                            base + int(c.get("offset", 0))
                            for c in profile.get("channels", [])
                            if c.get("role") in DIMMER_ROLES
                        ),
                        None,
                    )
                    if dim_slot is not None:
                        start_dim = cue.start_channel_values.get((uni, dim_slot), 0)
                    else:
                        has_lit_color = any(
                            cue.start_channel_values.get((uni, base + int(c.get("offset", 0))), 0) > 0
                            for c in profile.get("channels", [])
                            if c.get("role") in COLOR_ROLES
                        )
                        start_dim = 255 if has_lit_color else 0
                    val = int(round(ease_value(start_dim, target_dim, progress, cue.fade_curve)))
                    htp_dimmer = max(htp_dimmer, val)

                for ch in self._active_chases.values():
                    st_a, st_b, prog, curve = self._eval_chase_pair(ch, now, ch_key)
                    if st_a is not None or st_b is not None:
                        d_a = int((st_a or {}).get("dimmer", 0) or 0)
                        d_b = int((st_b or {}).get("dimmer", d_a) or 0)
                        has_dimmer_value = True
                        htp_dimmer = max(htp_dimmer, int(round(ease_value(d_a, d_b, prog, curve))))

                if ch_key in self._live_overrides and self._live_overrides[ch_key].get("dimmer") is not None:
                    htp_dimmer = max(htp_dimmer, max(0, min(255, int(self._live_overrides[ch_key]["dimmer"]))))
                    has_dimmer_value = True

                if ch_key in self._followspot_overrides:
                    fov = self._followspot_overrides[ch_key]
                    if fov.get("dimmer_force") is not None:
                        htp_dimmer = max(0, min(255, int(fov["dimmer_force"])))
                        has_dimmer_value = True
                    elif fov.get("dimmer") is not None:
                        htp_dimmer = max(htp_dimmer, max(0, min(255, int(fov["dimmer"]))))
                        has_dimmer_value = True

                if fixture.channel_num in self._locate_channels:
                    htp_dimmer = 255
                    has_dimmer_value = True

                # Step 2: Evaluate each DMX channel of the fixture
                for ch_def in profile.get("channels", []):
                    offset = int(ch_def.get("offset", 0))
                    idx = base + offset
                    if not (0 <= idx < 512):
                        continue
                    role = str(ch_def.get("role", "raw"))
                    default_val = int(ch_def.get("default", 0))
                    if role in ("pan_coarse", "pan_fine") and self._home_pan_16bit is not None:
                        pc, pf = split_16bit(self._home_pan_16bit)
                        default_val = pc if role == "pan_coarse" else pf
                    elif role in ("tilt_coarse", "tilt_fine") and self._home_tilt_16bit is not None:
                        tc, tf = split_16bit(self._home_tilt_16bit)
                        default_val = tc if role == "tilt_coarse" else tf

                    if role in DIMMER_ROLES:
                        cur_val = float(max(0, min(255, int(round(htp_dimmer * master_dimmer)))))
                        for sp, w in ordered_specials:
                            st = sp.target_states.get(ch_key)
                            if st and st.get("dimmer") is not None:
                                sp_dim = float(max(0, min(255, int(st["dimmer"]))))
                                cur_val = cur_val + (sp_dim - cur_val) * w
                        if fixture.channel_num in self._locate_channels:
                            cur_val = 255.0
                        buf[idx] = max(0, min(255, int(round(cur_val))))
                        continue

                    # LTP across active cues in chronological start order
                    ltp_val: int | None = None
                    for cue in ordered_cues:
                        st = cue.target_states.get(ch_key)
                        if not st:
                            continue
                        progress = self._cue_progress(cue, now)
                        if role in ("pan_coarse", "pan_fine") and "pan_16bit" in st:
                            p_target = max(0, min(65535, int(st["pan_16bit"])))
                            pc_slot = role_slots.get("pan_coarse")
                            pf_slot = role_slots.get("pan_fine")
                            def_p = self._home_pan_16bit if self._home_pan_16bit is not None else 32768
                            def_pc, def_pf = split_16bit(def_p)
                            s_pc = cue.start_channel_values.get((uni, pc_slot), def_pc) if pc_slot is not None else def_pc
                            s_pf = cue.start_channel_values.get((uni, pf_slot), def_pf) if pf_slot is not None else def_pf
                            p_start = (s_pc << 8) | s_pf
                            p_cur = max(0, min(65535, int(round(ease_value(p_start, p_target, progress, cue.fade_curve)))))
                            cur_pc, cur_pf = split_16bit(p_cur)
                            ltp_val = cur_pc if role == "pan_coarse" else cur_pf
                            continue
                        if role in ("tilt_coarse", "tilt_fine") and "tilt_16bit" in st:
                            t_target = max(0, min(65535, int(st["tilt_16bit"])))
                            tc_slot = role_slots.get("tilt_coarse")
                            tf_slot = role_slots.get("tilt_fine")
                            def_t = self._home_tilt_16bit if self._home_tilt_16bit is not None else 16384
                            def_tc, def_tf = split_16bit(def_t)
                            s_tc = cue.start_channel_values.get((uni, tc_slot), def_tc) if tc_slot is not None else def_tc
                            s_tf = cue.start_channel_values.get((uni, tf_slot), def_tf) if tf_slot is not None else def_tf
                            t_start = (s_tc << 8) | s_tf
                            t_cur = max(0, min(65535, int(round(ease_value(t_start, t_target, progress, cue.fade_curve)))))
                            cur_tc, cur_tf = split_16bit(t_cur)
                            ltp_val = cur_tc if role == "tilt_coarse" else cur_tf
                            continue
                        target_v = self._extract_target_role_value(st, role, offset)
                        if target_v is None:
                            continue
                        start_v = cue.start_channel_values.get((uni, idx), default_val)
                        ltp_val = int(round(ease_value(start_v, target_v, progress, cue.fade_curve)))

                    for ch in sorted(self._active_chases.values(), key=lambda c: c.order_seq):
                        st_a, st_b, prog, curve = self._eval_chase_pair(ch, now, ch_key)
                        if st_a is None and st_b is None:
                            continue
                        va = self._extract_target_role_value(st_a, role, offset) if st_a else None
                        vb = self._extract_target_role_value(st_b, role, offset) if st_b else None
                        if va is None and vb is None:
                            continue
                        sv = default_val if va is None else va
                        tv = sv if vb is None else vb
                        ltp_val = int(round(ease_value(sv, tv, prog, curve)))

                    if ch_key in self._live_overrides:
                        ov = self._extract_target_role_value(self._live_overrides[ch_key], role, offset)
                        if ov is not None:
                            ltp_val = ov

                    if ch_key in self._followspot_overrides:
                        fov_v = self._extract_target_role_value(self._followspot_overrides[ch_key], role, offset)
                        if fov_v is not None:
                            ltp_val = fov_v

                    if fixture.channel_num in self._locate_channels:
                        if role in COLOR_ROLES:
                            ltp_val = 255 if role in ("red", "green", "blue", "white") else 0
                        elif role in ("pan_coarse", "tilt_coarse"):
                            ltp_val = 128
                        elif role in ("pan_fine", "tilt_fine"):
                            ltp_val = 0

                    final_v = default_val if ltp_val is None else ltp_val

                    cur_val = float(max(0, min(255, final_v)))
                    for sp, w in ordered_specials:
                        st = sp.target_states.get(ch_key)
                        if not st:
                            continue
                        sp_v = self._extract_target_role_value(st, role, offset)
                        if sp_v is None:
                            continue
                        cur_val = cur_val + (float(sp_v) - cur_val) * w

                    if fixture.channel_num in self._locate_channels:
                        if role in COLOR_ROLES:
                            cur_val = 255.0 if role in ("red", "green", "blue", "white") else 0.0
                        elif role in ("pan_coarse", "tilt_coarse"):
                            cur_val = 128.0
                        elif role in ("pan_fine", "tilt_fine"):
                            cur_val = 0.0

                    buf[idx] = max(0, min(255, int(round(cur_val))))

            return self._universes

    def _eval_chase_pair(
        self, ch: _ActiveChaseCue, now_ns: int, ch_key: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, float, str]:
        n = len(ch.steps)
        if n == 0:
            return None, None, 0.0, ch.fade_curve
        elapsed_ns = ch.paused_elapsed_ns if ch.paused else max(0, now_ns - ch.started_ns)
        elapsed_ms = elapsed_ns / 1_000_000.0
        hold = max(0, ch.step_duration_ms)
        xfade = max(0, ch.crossfade_ms)
        cycle = hold + xfade
        if cycle <= 0:
            cycle = 25
        step_idx = int(elapsed_ms // cycle) % n
        in_step = elapsed_ms % cycle
        st_a = ch.steps[step_idx].get(ch_key)
        if xfade <= 0 or in_step < hold or n == 1:
            return st_a, st_a, 0.0, ch.fade_curve
        next_idx = (step_idx + 1) % n
        st_b = ch.steps[next_idx].get(ch_key)
        prog = min(1.0, (in_step - hold) / xfade)
        return st_a, st_b, prog, ch.fade_curve

    def _cue_progress(self, cue: _ActiveLightCue, now_ns: int) -> float:
        if cue.fade_time_ms <= 0:
            return 1.0
        elapsed_ns = cue.paused_elapsed_ns if cue.paused else max(0, now_ns - cue.started_ns)
        return min(1.0, (elapsed_ns / 1_000_000.0) / cue.fade_time_ms)

    def dispatch_once(self, now_ns: int | None = None) -> int:
        """Evaluate one frame and transmit changed or heartbeat ArtDmx packets."""
        now = time.monotonic_ns() if now_ns is None else now_ns
        pre_cb = self._pre_frame_callback
        if pre_cb is not None:
            pre_cb(now)
        sent_count = 0
        with self._lock:
            self.evaluate_frame(now)
            for uni, buf in self._universes.items():
                payload = bytes(buf)
                changed = self._last_sent_universes.get(uni) != payload
                last_hb = self._last_heartbeat_ns.get(uni, 0)
                heartbeat_due = (now - last_hb) >= HEARTBEAT_NS
                if not changed and not heartbeat_due:
                    continue

                seq = (self._sequences.get(uni, 0) % 255) + 1
                self._sequences[uni] = seq
                packet = build_artdmx_packet(uni, seq, payload)
                target_ip = self._targets.get(uni, self._targets.get(0, "192.168.0.123"))

                if self._packet_sink is not None:
                    self._packet_sink(uni, packet, target_ip)
                elif self._sock is not None:
                    try:
                        self._sock.sendto(packet, (target_ip, ARTNET_PORT))
                        if self._last_error is not None:
                            self._last_error = None
                            if self._on_status_change:
                                self._on_status_change(True, None)
                    except OSError as exc:
                        self._last_error = str(exc)
                        if self._on_status_change:
                            self._on_status_change(False, self._last_error)

                self._last_sent_universes[uni] = payload
                self._last_heartbeat_ns[uni] = now
                self._packets_sent += 1
                sent_count += 1
        return sent_count

    def _worker_loop(self) -> None:
        next_tick = time.monotonic_ns()
        while self._running:
            now = time.monotonic_ns()
            self.dispatch_once(now)
            next_tick += TICK_PERIOD_NS
            sleep_ns = next_tick - time.monotonic_ns()
            if sleep_ns > 0:
                time.sleep(sleep_ns / 1_000_000_000.0)
            else:
                # Resynchronize after OS scheduling stall rather than bursting
                next_tick = time.monotonic_ns()
